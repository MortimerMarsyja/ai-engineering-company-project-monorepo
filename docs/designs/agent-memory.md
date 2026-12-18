# Persistent memory for the LangGraph agent

Design only — no implementation in this pass. Every file/symbol referenced below is real and was inspected directly in this checkout; paths are repo-relative.

## 0. The two problems, restated precisely

1. **Corrections.** A user corrects a fact ("ese cliente no es de la sede X, es de la Y", "el SKU correcto es Z") and the agent should recall that correction later — scoped to the ticket it was made in, or to the user, depending on what the correction is actually about.
2. **Similar resolved incidents.** The agent should be able to say "algo parecido pasó antes, se hizo esto, y quedó confirmado así, ver ticket BRS-000123" — but only once a resolution is *real*, not because the agent produced a plausible-sounding answer or a read-only MCP call happened to succeed.

Both require storage that survives across `run_query()` calls. Today there is none: see §1.

## 1. Current state (grounded in the repository)

### 1.1 The graph has no identity and no cross-run memory

[`app/services/rag_agent/graph.py:338-359`](../../services/api/app/services/rag_agent/graph.py) — `run_query(question: str)` takes **only the question string**. It mints a fresh `run_id` (`tracing.start_run`) and uses it as the LangGraph checkpointer's `thread_id` — one thread per call, never resumed. There is no `user_id`, no `ticket_id`, no prior-turn state threaded in at all (see the module docstring: *"No conversation history is kept — this graph answers one question per run"*).

[`app/services/rag_agent/state.py`](../../services/api/app/services/rag_agent/state.py) — `AgentState` (a `TypedDict`) has no field for identity or scope: `question`, `route`, `tool_name`, `tool_args`, `context`, `tool_result`, `answer`, `outcome`, `error`. Nothing else.

[`app/routers/agent.py:33-35`](../../services/api/app/routers/agent.py) — the HTTP entry point **does** have real authenticated identity: `current_user: dict = Depends(require_any_user)` (id/email/role, from `app/core/deps.py:get_current_user`). It is never passed to `run_query`:

```python
result = await run_in_threadpool(run_query, payload.question)
```

`AgentQueryRequest` (`app/models/schemas.py:821-823`) carries only `question: str`.

**This is the first open decision the code leaves open, and every scoped read/write below depends on it being closed:** `current_user["id"]` must be threaded from the router, through `run_query()`, into `AgentState`, before per-user facts or per-user episode scoping can exist at all. §6 specifies exactly where. **Extended in this pass:** the confirmation flow in §3.5-§3.8 additionally needs a `conversation_id` — a concept that does not exist anywhere in this codebase today (confirmed by direct inspection of the frontend, `tracing.py`, `checkpointing.py`, and the JWT claims; see §3.5's note) and must be threaded alongside `user_id`.

### 1.2 How "which ticket" is known today

[`app/services/rag_agent/question_router.py:47-50`](../../services/api/app/services/rag_agent/question_router.py) — a ticket id is recognized only by regex inside the question text itself (`BRS-\d{6}` or a uuid4), producing `tool_args={"ticket_id": ...}`. There is no session/conversation memory of "the ticket we were just talking about" — each `run_query()` call re-derives it from that one message's text, or doesn't have it at all.

There is also **no "this is a correction" intent detection anywhere in the router.** `classify()` only ever returns `route ∈ {"rag", "tool", "both", "clarify"}`. Recognizing "the user is correcting a fact" is new classification work this design must account for (§3.4) — it does not exist today in any form.

### 1.3 Incidents: schema, lifecycle, and the one real "confirmed" signal that already exists

`supabase/migrations/20261106120000_create_users_profiles_tokens_suppliers_incidents_records.sql:109-124` — the real `incidents` table:

```sql
CREATE TABLE IF NOT EXISTS incidents (
    id                 text PRIMARY KEY,   -- NOT uuid — "BRS-XXXXXX" or a real uuid4, both valid (see comment)
    title              text NOT NULL,
    description        text NOT NULL,
    category           text NOT NULL CHECK (category IN (...)),
    status             text NOT NULL CHECK (status IN ('open','in_progress','resolved','discarded')),
    origin             text NOT NULL CHECK (origin IN ('customer','branch','headquarters')),
    branch             text NOT NULL,       -- free text, "never references to another table" (migration's own comment)
    customer_id        text,
    satisfaction_score integer CHECK (satisfaction_score BETWEEN 1 AND 5),
    reporter_id        text,
    incident_date      date,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);
```

Key facts this design leans on hard:
- **`branch` is free text on the incident, not on the user.** There is no branch field anywhere on `User` (`app/models/user.py`) or `Profile`. So "scope a correction to a branch" can only ever mean "scope it to whichever incident/branch it was made in the context of" — never derived from who the caller is.
- **Status transitions are already validated server-side**, not just in the MCP layer: `app/models/schemas.py:79-87` (`INCIDENT_STATUS_TRANSITIONS`) and `app/services/incidents.py:461-489` (`update_incident_status`) both enforce `open → in_progress → resolved`, `discarded` reachable from either, and — critically — **`app/models/schemas.py:107-111`**:

  ```python
  @model_validator(mode="after")
  def resolved_incidents_require_score(self) -> "IncidentFields":
      if self.status is IncidentStatus.RESOLVED and self.satisfaction_score is None:
          raise ValueError("Resolved incidents require a satisfaction score")
      return self
  ```

  and the same rule re-enforced at the service layer (`app/services/incidents.py:476-478`). **This means every incident that reaches `status="resolved"` in this system already, today, carries a human-entered satisfaction score.** This is the one piece of real, already-enforced evidence this design can build the "was this actually resolved" gate on — not an agent-generated answer, not a successful read.
- **There is no field for "what was done."** No resolution-notes/actions column exists anywhere on `incidents`. §4.2 proposes adding one; until that lands, "actions" has no structured source at all.

### 1.4 The agent has no write path at all, today

`app/services/rag_agent/graph.py:124-164` (`query_tool_node`) only ever calls `mcp_client.call_tool("query_incident", ...)` or `mcp_client.call_tool("list_inventory_products")` — both read-only. The MCP server (`mcps/incidents-inventory-mcp/`) *does* expose `create_incident`/`update_incident_fields`/`update_incident_status` (write, scoped `incidents:write`/`incidents:status` — `auth.py:REQUIRED_SCOPES`), but `question_router.classify()` never routes to them, and `query_tool_node` never calls them. **Resolving an incident today happens outside the agent entirely** — a staff member (or the MCP demo script, `scripts/mcp-demo.py`) calls `update_incident_status` directly. This matters for §4.2: the episode-write trigger cannot be "the agent decided to call a write tool," because that path doesn't exist; it must hook the one real place every resolution — agent-driven or not, now or in the future — goes through: `app/services/incidents.py:update_incident_status`.

### 1.5 MCP audit trail already distinguishes the caller from the ticket's own actor

`mcps/incidents-inventory-mcp/observability.py` + `auth.py` (from the already-implemented MCP server, `docs/designs/mcp-server.md` §2.3/§2.5) log the **OAuth client identity** (`client_id`) of whoever called a tool — this is a service-level credential (`backend_client.py`), not a per-end-user identity (O-3 in that design is still explicitly open). The incidents table itself has no "resolved_by" column either. So today, nothing durable records *which human* confirmed a resolution — only that the MCP service account made the call. §4.2 treats this as a known gap, not something this design silently papers over.

### 1.6 The Qdrant indexing/retrieval pattern this design reuses

`data/pipelines/knowledge-base-rag/indexing.py` (`setup()`):
- Deterministic point IDs: `uuid5(_ID_NAMESPACE, f"{collection}:{source_document}:{chunk_index}")` (`indexing.py:81-83`) — re-upserting the same logical unit overwrites the same Qdrant point. **This is the retry/idempotency mechanism the task explicitly asked to reuse "if it allows retries and idempotency" — it does, by construction.**
- A fixed, non-random namespace UUID (`indexing.py:56`) so IDs are stable across processes.
- `client.upsert(...)` is the only write call — upsert, never insert-only, so a retried write is a no-op duplicate, not an error or a second row.

`data/pipelines/knowledge-base-rag/retrieval.py` (`retrieve()`): `client.query_points(collection_name=..., query=vector, limit=k, score_threshold=min_score, with_payload=True)` against a `Distance.COSINE` collection; `DEFAULT_MIN_SCORE = 0.45`, tuned empirically for that corpus (not transferable as-is to episode text — §5.2 flags this).

`data/pipelines/knowledge-base-rag/embeddings.py` (`embed()`): one shared embedding function (4Geeks LLM gateway, `/v1/embeddings`, 1024-dim), used identically for indexing and for queries so vectors stay comparable.

`app/services/rag_agent/kb_rag.py:38-66` — the reuse mechanism `services/api` already uses to call into this hyphenated, non-package pipeline directory (`sys.path` trick, imports cached once under bare module names). This design's own episode-indexing code reuses the *same* `_import_kb_rag_module`-style shim, not a second copy of it, and must respect its own stated constraint: nothing else in `services/api` may import a bare `embeddings`/`indexing`/`config` module under those names.

### 1.7 The real per-ticket authorization rule — and the product decision this design cannot make for itself

**Confirmed by direct inspection (`app/routers/incidents.py`, `app/services/incidents.py`): there is no per-ticket authorization anywhere in this codebase today, at any layer.**

- `GET /incidents/{id}` and `PATCH /incidents/{id}/status` both depend only on `get_current_user` — any authenticated, active user, **any role**, not even `require_staff`'s narrower check that other sensitive endpoints use (e.g. `GET /agent/traces/{run_id}`, §1.1). There is no ownership check, no branch check, no customer check anywhere in `app/services/incidents.py` or its router.
- The MCP layer (`mcps/incidents-inventory-mcp/auth.py:REQUIRED_SCOPES`/`check_scope`) gates *tools*, not *tickets*: `incidents:read` is a scope on the one shared OAuth *service* credential the MCP server authenticates as (`backend_client.py:_ensure_token`) — never on the individual human asking the agent a question. Every tool call the agent makes reaches the backend as that same fixed service account, regardless of which real user triggered it.

**So, today, the real rule is: any authenticated user may read or transition any incident by id — full stop.** This design does not invent a narrower rule that doesn't exist in the code (branch-scoped, customer-scoped, assigned-to-me) — doing so would be worse than inheriting the existing rule explicitly, because it would give memory the *appearance* of enforcing a restriction the live ticket-read endpoint itself does not enforce, which is a false sense of security, not a real one.

**Decided, in this pass, as an explicit product decision rather than left open:** memory does not get to be stricter or looser than the real backend on its own — it must either *explicitly adopt* the backend's current rule as intentional policy, or *disable itself* for ticket-scoped operations if that rule turns out to be an unexamined limitation rather than a deliberate choice. Concretely, a single confirmation gate:

- **If Brasaland confirms that global ticket access (every authenticated user, every ticket) is the intended v1 policy** — `authz.may_read_ticket(user_id, ticket_id)` returns `True` unconditionally, *because that is now the explicit, confirmed rule*, not because no one checked. Ticket-scoped facts (§3) and episode antecedentes (§5.2) are enabled under that rule.
- **If global ticket access is instead an acknowledged backend limitation, not a deliberate policy** — ticket-scoped memory read *and* write are **disabled** (`authz.may_read_ticket()` returns `False` for everyone, a hard off-switch, not a permissive pass-through) until a real per-ticket rule exists. `load_memory_node`/§5.2's episode-candidate filter already degrade gracefully when this returns `False` (§5.1/§5.2 below) — the agent keeps answering normally, it simply never surfaces or writes ticket-scoped memory in the meantime. **User-scoped facts are unaffected either way** — they depend on `user_id` matching the caller, never on ticket access, so they can ship regardless of which branch above applies.

This flips the default from this design's earlier draft (silently inheriting "everyone can" as a permissive pass-through) to an explicit either/or that Brasaland confirms once, in writing, before implementation — not something `authz.py` defaults to quietly. Tracked as **O-M1**, now resolved to this gate rather than left fully open (§9.1).

### 1.8 Celery/task-tracking precedent this design reuses for the write path

`app/tasks/incidents.py` (`process_incidents_csv`) is the one existing precedent for "heavy, retryable, idempotent background work after a request." Its shape: `@celery_app.task(bind=True, max_retries=MAX_RETRIES)`, a fixed `_TRANSIENT_EXCEPTIONS` tuple that alone triggers Celery retry/backoff, and an idempotency guard checked *before* persisting.

`app/services/task_tracking.py` — the reason that guard is its own Postgres table, not Celery's Redis result backend: *"a task that has been published to the broker but not yet picked up by a worker has no backend entry at all"* (module docstring). The same reasoning applies directly to episode indexing (§4.3): the "is this episode indexed yet" flag must live in Postgres, on the episode row itself, not be inferred from Celery/Redis state.

`app/models/task_tracking_storage.py` — the styling convention for a new, migration-owned table: a plain SQLAlchemy Core `Table` on its own unbound `MetaData()`, never under `SQLModel.metadata`. §7 follows this exact pattern for the two new tables.

---

## 2. Design summary

Two Postgres tables (`agent_memory_facts`, `agent_memory_episodes`) plus one new Qdrant collection (`brasaland_agent_episodes`). No new infrastructure component — Postgres/Supabase and Qdrant are both already running (`docker-compose.yml`), and Celery is already the background-work mechanism for exactly this kind of retryable side effect.

| Need | Store | Why |
|---|---|---|
| "The user already corrected X" — exact lookup by ticket or user | Postgres (`agent_memory_facts`) | Needs an exact key (`ticket_id` or `user_id`), full history, and audit trail — not similarity search. |
| "Something similar happened before" — fuzzy recall | Postgres (`agent_memory_episodes`, system of record) + Qdrant (`brasaland_agent_episodes`, the similarity index over it) | Needs semantic similarity over free text (symptom/context), but the structured outcome/reference must stay in a system that supports exact joins, transactions, and the write chokepoint in §4.2. |

---

## 3. Facts (corrections)

### 3.1 Schema

**Revised 2026-12-17**, auditing this design against the real source-of-truth briefing for this feature — `docs/company-knowledge-base/brasaland-memory-politics.md`, Milestone 8 Part 1 — found after this document's original draft, which had no applicable briefing to check against. That briefing's own canonical positive examples of what IS worth remembering — *"the Medellín supplier delivers on Wednesdays, not Tuesdays"*, *"the Miami location now closes at 11pm on weekends"* — are **recurring operational corrections about a location**, with **no ticket involved at all**. The original schema below (`scope_type IN ('ticket', 'user')`, `evidence_ticket_id text NOT NULL`) made saving either example structurally impossible: every fact write required a resolved ticket as evidence, which is the wrong evidence bar for a location-scoped operational fact. Fixed by an additive migration (`supabase/migrations/20261217091500_add_branch_scope_to_agent_memory_facts.sql`), not a breaking schema change:

```sql
-- supabase/migrations/<next>_create_agent_memory_facts.sql

CREATE TABLE IF NOT EXISTS agent_memory_facts (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scope_type      text NOT NULL CHECK (scope_type IN ('ticket', 'user', 'branch')),  -- 'branch' added in this revision
    scope_id        text NOT NULL,         -- incidents.id (free text) when scope_type='ticket';
                                            -- users.id::text when scope_type='user';
                                            -- a real Brasaland location name when scope_type='branch'
                                            -- (free text, no FK — same convention as incidents.branch itself)
    field_name      text NOT NULL,         -- e.g. 'preferred_branch', 'contact_phone', free-form but not free-text-matched
    field_value     text NOT NULL,
    evidence_ticket_id text REFERENCES incidents(id),  -- which ticket the correction was MADE in — required for scope_type IN ('ticket','user') (§3.3); always NULL for scope_type='branch', which has no originating ticket by definition
    source_run_id   text NOT NULL,         -- tracing.py's run_id — ties the fact back to the exact agent run/trace that recorded it
    created_by      integer REFERENCES users(id) ON DELETE SET NULL,  -- the authenticated caller (app.routers.agent's current_user["id"]) — see §1.1's open prerequisite
    created_at      timestamptz NOT NULL DEFAULT now(),
    superseded_by   uuid REFERENCES agent_memory_facts(id),
    superseded_at   timestamptz,
    CHECK (scope_type = 'branch' OR evidence_ticket_id IS NOT NULL)  -- added in this revision
);
```

**The evidence bar for `scope_type='branch'`, spelled out — not "a resolved ticket exists" (that rule still applies, unchanged, to `'ticket'`/`'user'`):**
1. The named location resolves to one of Brasaland's real, known locations — validated against `app.models.schemas.LOCATIONS_BY_CITY` (the real 14-location list this codebase already defines for Brasa Points registration), never a free-text branch name taken on faith. `question_router.find_branch_mention()` structurally cannot match an unrecognized location, so this route cannot even be reached with an invalid one.
2. The correction matches a recognized recurring-operational-fact pattern — `proposal_router.extract_branch_correction()`'s own small, controlled vocabulary (`supplier_delivery_day`, `operating_hours`, `local_exception`, `other`), same philosophy as the existing `field_name` vocabulary (§3.2).

Everything else — the propose → confirm-next-turn → approve machinery (§3.5-§3.7), the forbidden-content guard (§3.4), the supersede chain (§3.2) — applies to a `'branch'` fact completely unchanged; only the scope type and the evidence rule differ. **O-M1/§1.7 does not apply to this scope type at all** — a branch-scoped correction never reads or writes a ticket, so there is no per-ticket access decision to gate; it remains exactly as strict as before for anything that does touch a ticket (episodes, ticket-scoped facts).

```sql
-- (original, unchanged fields, repeated here for continuity before the revision above)
CREATE TABLE IF NOT EXISTS agent_memory_facts (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scope_type      text NOT NULL CHECK (scope_type IN ('ticket', 'user')),
    scope_id        text NOT NULL,         -- incidents.id (free text) when scope_type='ticket';
                                            -- users.id::text when scope_type='user'
    field_name      text NOT NULL,         -- e.g. 'preferred_branch', 'contact_phone', free-form but not free-text-matched
    field_value     text NOT NULL,
    evidence_ticket_id text NOT NULL REFERENCES incidents(id),  -- which ticket the correction was MADE in — always required, even for a user-scoped fact (§3.3)
    source_run_id   text NOT NULL,         -- tracing.py's run_id — ties the fact back to the exact agent run/trace that recorded it
    created_by      integer REFERENCES users(id) ON DELETE SET NULL,  -- the authenticated caller (app.routers.agent's current_user["id"]) — see §1.1's open prerequisite
    created_at      timestamptz NOT NULL DEFAULT now(),
    superseded_by   uuid REFERENCES agent_memory_facts(id),
    superseded_at   timestamptz
);

-- "What is the CURRENT value for this (scope_type, scope_id, field_name)?"
CREATE UNIQUE INDEX IF NOT EXISTS agent_memory_facts_current_idx
    ON agent_memory_facts (scope_type, scope_id, field_name)
    WHERE superseded_at IS NULL;

-- Read path for a ticket-scoped lookup at agent runtime.
CREATE INDEX IF NOT EXISTS agent_memory_facts_scope_idx
    ON agent_memory_facts (scope_type, scope_id)
    WHERE superseded_at IS NULL;

COMMENT ON TABLE agent_memory_facts IS
    'One row per correction, append-only. A new correction for the same '
    '(scope_type, scope_id, field_name) never updates or deletes the prior '
    'row — it inserts a new row and sets the prior row''s superseded_by/'
    'superseded_at in the same transaction, so the full correction history '
    'is always reconstructable. evidence_ticket_id is required even for a '
    'user-scoped fact: a correction is only ever recorded in the context '
    'of some real ticket, never free-floating.';
```

SQLAlchemy Core definition follows `app/models/task_tracking_storage.py`'s exact convention (own `MetaData()`, not `SQLModel.metadata`) — `app/models/agent_memory_storage.py`, not written in this pass.

### 3.2 Replacing a correction without losing history

**Revised in this pass to close a real concurrency bug a Goldfish review found in the original two-bare-statement version** (`UPDATE ... ; INSERT ...` as two separate statements): under two near-simultaneous corrections for the same `(scope_type, scope_id, field_name)`, the second writer's `UPDATE` can affect 0 rows (the row it was about to supersede was already superseded by the first writer, and Postgres's EvalPlanQual re-check drops it from the second statement's match set), yet the second writer's unconditional `INSERT` still runs and hits the unique partial index — a unique-violation on an entirely ordinary case (two people correcting the same fact in quick succession), not a bug.

**Fix: a single atomic statement, not two.**

```sql
WITH superseded AS (
    UPDATE agent_memory_facts
       SET superseded_at = now(), superseded_by = :new_id
     WHERE scope_type = :scope_type AND scope_id = :scope_id AND field_name = :field_name
       AND superseded_at IS NULL
    RETURNING id
)
INSERT INTO agent_memory_facts (id, scope_type, scope_id, field_name, field_value, evidence_ticket_id, source_run_id, created_by)
VALUES (:new_id, :scope_type, :scope_id, :field_name, :field_value, :evidence_ticket_id, :source_run_id, :created_by);
```

This is still two sub-statements, but as one CTE-wrapped command Postgres executes as a single atomic unit against a single row-version snapshot — the `INSERT` always runs (there is no prior "current" row the very first time a fact is written for a key, so `superseded` returning zero rows is expected and harmless), and the unique partial index still rejects any genuine double-write bug (e.g. the same new row inserted twice), but no longer rejects ordinary concurrent corrections. The second of two concurrent writers for the same key will serialize behind the first at the row-lock level and then correctly supersede the row the first one just created — not fail.

The unique partial index (`agent_memory_facts_current_idx`) is what makes "exactly one current row per key" a real database-enforced invariant, not just application discipline.

**Dedup/consolidation note:** "the same fact" is defined as an exact match on `(scope_type, scope_id, field_name)` — there is no fuzzy/semantic deduplication of facts (unlike episodes, which use Qdrant similarity on purpose). This means `field_name` must come from a small, controlled vocabulary the correction classifier (§3.6) normalizes into, not arbitrary free text — two different strings for "the same real-world field" would otherwise silently create two independent "current" facts instead of one. The exact vocabulary is left to implementation (it grows as real corrections are observed), but the classifier must map onto a fixed, known set of `field_name` values, never invent a new one per phrasing.

### 3.3 Ticket-only vs. user-reusable vs. branch-reusable — the scoping rule, and what's still open

A correction's `scope_type` is decided by **what the correction is actually about**, not by who is speaking:
- A correction about something intrinsic to *this ticket* (its branch, its category, a detail of this specific complaint) → `scope_type='ticket'`, `scope_id=<that ticket's id>`. Never promoted to user scope — it has no meaning outside that ticket.
- A correction about the *user themselves*, stated in a way that is clearly reusable (their preferred contact method, a standing account detail they're correcting) → `scope_type='user'`, `scope_id=<user id>`.
- **(Added 2026-12-17, briefing audit) A recurring operational correction about a *location itself* — real opening/closing hours, a specific supplier's delivery day, a local exception to a standard procedure — never tied to the ticket it happened to be mentioned in, and never tied to who reported it → `scope_type='branch'`, `scope_id=<the real location name>`.** This is the scope type `docs/company-knowledge-base/brasaland-memory-politics.md`'s own canonical examples need (§3.1's revision) — it is detected independently of the ticket/user correction path: `question_router.classify()` recognizes a recognized location name (validated against `app.models.schemas.LOCATIONS_BY_CITY`) together with an operational-fact word (supplier/hours/delivery/exception, in Spanish or English — see §9's bilingual note) and routes straight to this scope, with no ticket lookup and no §1.7/O-M1 gate at all (there is no ticket to gate).

**Open decision the code leaves open:** nothing in this repository today lets a user (or the agent) explicitly declare "this should apply to me everywhere" vs. "this is only about this ticket." `question_router.classify()` has no correction-intent classification at all (§1.2). This design does **not** propose silently inferring the broader scope from free text — that is exactly the kind of fabricated generalization §6 of the user's own brief guards against. The safe default until a real signal exists: **every correction defaults to `scope_type='ticket'`.** Promoting a fact to user scope requires an explicit, separate signal (e.g., a UI "save this for my profile" affordance, or a second confirmation turn) that does not exist yet — left open, not guessed.

### 3.4 What evidence is required to write a fact at all

A fact write requires **all** of:
1. For `scope_type IN ('ticket', 'user')`: a resolved `ticket_id` for `evidence_ticket_id` — resolved via a real, successful `query_incident` MCP call (`outcome="found"`) in the same run, not asserted by the user's text alone. A correction that names a ticket the system doesn't actually have is a `clarify`, never a write. **For `scope_type='branch'` (§3.1/§3.3, added 2026-12-17): this point does not apply at all** — there is no ticket to resolve, by definition. Its evidence bar is §3.1's own: a real, known location name plus a recognized operational-fact pattern.
2. An explicit correction-intent classification — **new work, not present today.** This design proposes extending `question_router.classify()` (or a sibling module, `correction_router.py`) with a new `Route = "correct"` value, triggered only by an explicit, narrow pattern (e.g. "corrige", "en realidad es", "el dato correcto es") — deliberately conservative, same philosophy as the existing `_POLICY_INTENT_WORDS`/`_TICKET_INTENT_WORDS` word lists: a false negative just means no fact gets written (safe), a false positive routes to a confirmation step, never a silent write. **The branch-scoped trigger words are bilingual by construction** (supplier/hours/delivery/exception in both Spanish and English) — the ticket/user-scoped trigger words above are not (see §9's new bilingual note); this asymmetry is flagged, not silently papered over.
3. Authenticated identity (`created_by`) — requires §1.1's prerequisite closed.
4. **(New in this pass) An explicit approval of a pending proposal, in a later turn — never a direct write from classification alone.** A correction-intent classification (point 2) no longer writes `agent_memory_facts` directly; it creates a *pending proposal* (§3.5) that must be explicitly confirmed before it becomes a fact. §3.5-§3.9 specify this flow.

No fact is ever written from `generate_answer()`'s own output — only from the user's own stated correction, validated against a real ticket lookup (or, for `scope_type='branch'`, a real recognized location), and only after the user explicitly confirms the exact proposed value in a subsequent turn.

### 3.5 Pending proposals — schema

A correction never writes `agent_memory_facts` in the same turn it's detected. It first creates a row here; only an *approved* proposal (§3.7) ever produces a fact row.

```sql
-- supabase/migrations/<next>_create_agent_memory_proposals.sql

CREATE TABLE IF NOT EXISTS agent_memory_proposals (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind                text NOT NULL DEFAULT 'fact' CHECK (kind IN ('fact', 'episode')),  -- §4.5 — same propose/approve mechanics, two different applications
    user_id             integer NOT NULL REFERENCES users(id),
    conversation_id     text NOT NULL,       -- new concept — see the note below; does not exist anywhere in this codebase today
    scope_type          text NOT NULL CHECK (scope_type IN ('ticket', 'user')),
    scope_id            text NOT NULL,       -- for kind='episode': always scope_type='ticket', scope_id=the incident's own id
    field_name          text NOT NULL,       -- for kind='episode': a fixed sentinel, 'episode' — there is no corrected field
    proposed_value      text NOT NULL,       -- for kind='episode': the draft episode (actions/confirmed_outcome) as JSON text, not a corrected fact value
    evidence_ticket_id  text NOT NULL REFERENCES incidents(id),
    source_run_id       text NOT NULL,       -- tracing.py's agent_runs.run_id — see §3.8 for why this is a REFERENCE, never a copy
    status              text NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'edited_pending', 'approved', 'rejected', 'discarded', 'expired')),
    decided_at          timestamptz,
    applied_fact_id     uuid REFERENCES agent_memory_facts(id),  -- set only once status='approved' and the fact row actually exists — never set speculatively
    previous_proposal_id uuid REFERENCES agent_memory_proposals(id),  -- set when THIS row was created by editing another (§3.7) — an EXPLICIT, queryable chain, never inferred from created_at/conversation_id ordering alone
    created_at          timestamptz NOT NULL DEFAULT now()
);

-- The single-pending-proposal-per-conversation invariant, enforced by Postgres,
-- not by application discipline — same pattern as agent_memory_facts_current_idx.
-- 'edited_pending' is deliberately EXCLUDED from this predicate (fixed in this
-- pass, Goldfish finding 2a): it is a TERMINAL status for the row it's set on
-- (the row that led to a new pending row via Edit, §3.7) — if it were included
-- here, the Edit statement's own INSERT of the new 'pending' row would always
-- violate this same index (both rows would share the (user_id, conversation_id)
-- key while the predicate matched both), making every edit fail outright, not
-- just under a race.
CREATE UNIQUE INDEX IF NOT EXISTS agent_memory_proposals_one_pending_idx
    ON agent_memory_proposals (user_id, conversation_id)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS agent_memory_proposals_expiry_idx
    ON agent_memory_proposals (created_at)
    WHERE status = 'pending';  -- 'edited_pending' is terminal (already resolved by its own edit) — never needs expiring

COMMENT ON TABLE agent_memory_proposals IS
    'One row per correction proposal AND its final outcome — pending, edited '
    '(superseded by a fresh pending row, never mutated in place), approved, '
    'rejected, discarded (topic change / ambiguous reply), or expired (never '
    'answered). Never read by load_memory_node or the Qdrant indexer — only '
    'an approved proposal''s resulting agent_memory_facts row is ever '
    'retrievable by the agent (§3.8).';
```

**Open note grounding `conversation_id`:** a dedicated research pass over this exact codebase (frontend `uis/`, `tracing.py`, `checkpointing.py`, the JWT claims, and every Supabase migration) confirmed there is **no existing conversation/session identifier anywhere** that spans multiple `/agent/query` calls from the same login — every `run_id`/`thread_id` is minted fresh per call by design (`graph.py`'s own docstring: *"No conversation history is kept"*), no frontend code even calls this endpoint yet, and the JWT (`app/core/security.py:create_access_token`) carries only `sub`/`role`/`exp`, no per-session claim. `conversation_id` is therefore a genuinely new concept this design introduces, not a reuse of something real — tracked as **O-M8** (§9): `AgentQueryRequest` (`app/models/schemas.py`) must gain a required `conversation_id: str` field, minted and persisted by whatever client starts a chat (today, none exists), sent on every subsequent turn of that chat.

**Revised priority in this pass: the `user_id` fallback is the last resort, not the default starting point.** Minting and sending a stable `conversation_id` is pure plumbing — a new request field and a client-side UUID kept for the lifetime of one chat thread — not a dependency on building an entirely new chat UI. **If whatever client calls `/agent/query` (even a minimal one) can generate and persist a UUID per chat thread, it should send a real `conversation_id` from the very first version**, giving every conversation its own pending-proposal slot and making the multi-tab/multi-ticket collision below structurally impossible rather than merely mitigated. The `conversation_id = str(user_id)` fallback is reserved for the genuine case where no client exists yet at all (e.g. a transitional period calling this endpoint directly) — it is an accepted floor, not the intended first-version behavior.

**What the `user_id` fallback actually means in practice, worked through — not glossed over.** Under the fallback, "a conversation" is the same thing as "a logged-in user," globally, across every ticket and every browser tab at once:
- **Same user, ticket A pending, opens ticket B in a second tab and asks an unrelated question — the fallback's one genuinely unfixable case, named precisely rather than patched over.** The second tab's message arrives for the *same* `(user_id, conversation_id)` key as ticket A's pending proposal, because the fallback has no other key to give it — `get_pending_proposal()` cannot tell "this is a new topic within the conversation that proposed A" from "this is a completely different conversation that happens to share this user." §3.6 correctly classifies the message as `topic_change`, and — per §3.6's corrected routing — `topic_change` **discards** the pending proposal. Under a real `conversation_id`, this is exactly right (tab 2's conversation never even saw A's proposal in the first place, so this never happens; and within a single real conversation, moving to a new topic legitimately means abandoning the open proposal, matching the brief's rubric). **Under the fallback specifically, this is wrong for the two-tab case**: ticket A's still-relevant correction gets discarded because of something that happened in an unrelated tab, which the user in tab 1 may never notice. This is not mitigated by routing logic — it is the direct, named cost of not having a real `conversation_id`, and the discard is at least auditable (§3.8's `discarded` row), not silent. If tab 2 instead tries to *create a new* proposal rather than just ask a question, that collides with the single-pending-proposal unique index exactly as before — the loser must be shown the existing pending proposal rather than erroring, per §3.7's concurrent-insert handling.
- **Two browser tabs on the *same* ticket, both mid-correction.** This is the ordinary concurrent-edit case §3.7's worked example already covers — the unique index and the `in_response_to_proposal_id` anchor make this safe (the second tab's stale confirmation is caught, not misapplied), regardless of which scope `conversation_id` resolves to.
- **Every approval stays linked to its exact proposal, version, and original context by construction**, independent of which `conversation_id` scope is in effect: `agent_memory_proposals.id` pins the exact version (§3.6/§3.7's anchor), and `evidence_ticket_id`/`source_run_id`, set once at `INSERT` and never mutated, pin the original context. The fallback scope only affects *which* messages get evaluated against *which* pending proposal (the multi-tab/multi-ticket collision above) — it never affects whether an approval that *does* go through is correctly linked to what was actually approved.

### 3.6 Turn-start resolution: evaluate the incoming message against any pending proposal first

New node, `resolve_pending_proposal_node`, wired as the **first** node after `validate_question_node` in `build_graph()` — before `classify_route_node` — so every authenticated turn checks this before anything else:

```python
def resolve_pending_proposal_node(state: AgentState, config: RunnableConfig) -> dict:
    user_id, conversation_id = _identity(config)  # §1.1 / O-M1
    pinned_id = state.get("in_response_to_proposal_id")  # new, optional AgentQueryRequest field — see below
    pending = memory.get_pending_proposal(user_id, conversation_id, pinned_id=pinned_id)  # SELECT ... FOR UPDATE
    if pending is None:
        return {}
    if pinned_id is not None and pending.id != pinned_id:
        # The caller was responding to a SPECIFIC proposal that is no longer
        # the current one (someone edited or resolved it elsewhere in the
        # meantime — §3.7's concurrency case). This check runs BEFORE
        # classify_against_pending — a late decision anchored to the old id
        # is reported as stale here regardless of what intent it would have
        # classified as. This protects approve AND reject/discard/edit
        # identically: a late "sí" never saves a version the user didn't
        # see, and a late "no"/topic-change never closes the NEW pending
        # row either — only the specific version actually being responded
        # to can ever be resolved by this turn.
        return {"proposal_decision": None, "stale_proposal": pending}
    decision = proposal_router.classify_against_pending(state["question"], pending)
    memory.resolve_proposal(pending, decision)  # §3.7 — the CAS/atomic transition, anchored to pending.id
    return {"proposal_decision": decision, "remaining_question": decision.additional_query}
```

**`get_pending_proposal`'s own query, spelled out (non-blocking tightening — it was previously only inferable from the function signature):**

```sql
SELECT * FROM agent_memory_proposals
 WHERE user_id = :user_id AND conversation_id = :conversation_id AND status = 'pending'
 FOR UPDATE;
```

Scoped by the exact same `(user_id, conversation_id)` pair the unique index (§3.5) enforces, and matching only `status = 'pending'` (never `edited_pending`, consistent with §3.5/§3.7's fix) — `FOR UPDATE` locks the row for the duration of this turn's transaction, which is what makes the genuinely-concurrent-request cases in §3.7 resolve via real row-level locking rather than a read-then-write gap.

`proposal_router.classify_against_pending(message, pending_proposal)` is a **structured LLM call** (not a `question_router.py`-style word list) — the input space here is genuinely open-ended free text ("sí, guárdalo", "no, eso no es así, es X", "mejor dime qué hay en inventario"), unlike a ticket-id regex. It uses the same 4Geeks LLM gateway `generate_answer()` already calls (`data/pipelines/knowledge-base-rag/config.py:GENERATION_MODEL`), with a JSON-schema-constrained response: `{"intent": "approve"|"reject"|"edit"|"topic_change"|"ambiguous", "confidence": "high"|"low", "requested_changes": str|null, "additional_query": str|null}` (`confidence` added in this pass — see below). The classifier is given **both** the full pending proposal (field/value/scope) and the full incoming message — never just the message alone — so "sí" is only interpretable as `approve` in the context of what it's agreeing to.

**Pinning what was actually shown — closing a real race.** Every response that presents a proposal (new or edited) includes that proposal's `id`. A client that threads conversation turns correctly echoes it back as `in_response_to_proposal_id` on the *next* request. This matters concretely: if a proposal is edited (by the same user in another tab, or — once O-M8 ships a real per-tab `conversation_id` — in a genuinely separate conversation) between the moment it was shown and the moment the user says "sí, guárdalo," the user's "sí" was agreeing to the value they *saw*, not whatever it has since become. Without pinning, `get_pending_proposal()` would simply return *whatever is currently pending* — which, after an edit, is a new row with new content the user never saw — and a stale "sí" would silently approve it. With `in_response_to_proposal_id` set, a mismatch is detected (`pending.id != pinned_id`) and the turn reports the staleness instead of applying anything — the design never guesses which version was meant. See §3.7's worked example and the acceptance matrix (§8) for this exact case.

**A second, distinct risk under the `user_id` fallback — not a stale-version problem, a misclassification problem — closed in this pass (Goldfish finding 3b), still valid after the `topic_change` correction above.** With a real `conversation_id`, every message evaluated by `classify_against_pending` genuinely came from the same thread as the proposal. Under the degenerate `user_id` fallback, that's not true: a short, affirmative- or negative-sounding reply about a *completely different ticket* in another tab ("sí, dale", "no, mejor no") is grammatically indistinguishable, to the classifier, from a real response to the pending proposal. The classifier could plausibly misread such a message as `approve`/`reject`/`edit` of the wrong proposal entirely — a strictly worse outcome than discarding it (`topic_change`), since `approve`/`edit` can write wrong data to `agent_memory_facts`, while `discard` only loses the correction (recoverable: the user can simply state it again). **Fix: when no `in_response_to_proposal_id` was supplied (i.e., only under the fallback — a real `conversation_id` makes this moot), `approve`/`reject`/`edit` may only be applied automatically if the classifier's own structured output also reports high confidence; anything else (low confidence, or a short message with no explicit reference to the proposal's content) is treated as `topic_change` — discarded, per the corrected routing above — rather than risking a wrong `approve`/`reject`/`edit`.** This biases the fallback's unavoidable ambiguity toward the cheaper mistake (a lost, re-statable correction) rather than the expensive one (a wrong value silently written, or a valid correction wrongly rejected). `proposal_router.classify_against_pending()`'s JSON-schema response therefore gains a `confidence: "high"|"low"` field used exactly this way; tuning the actual threshold is implementation work (O-M9), but the bias direction — ambiguity defaults to the reversible outcome, never the irreversible one — is specified here, not left to the model's judgment alone.

When `in_response_to_proposal_id` is omitted (an older or not-yet-updated client — the realistic case until a real client exists at all, O-M8), the node falls back to "whatever is currently pending," now guarded by the confidence check just above; this fallback is still less safe than a real `conversation_id` under concurrent edits/multi-tab use (§3.5) and remains the strongest argument for prioritizing a real client-side `conversation_id` (§9, O-M8) sooner rather than later, not a silent acceptance of the residual risk.

Routing after this node — **`topic_change`'s behavior reverted in this pass (see the correction below): it discards, per the brief's own rubric, within the correct conversation scope — the earlier "leave it untouched" draft was itself a bug, not a fix.**
- `approve` or `edit` → apply (§3.7), then **continue to `classify_route_node`** using `remaining_question` (the `additional_query` the classifier extracted, or the original question verbatim if there was nothing else) — this is what makes "Sí, guárdalo. ¿Qué queda en inventario?" both confirm the proposal *and* answer the inventory question in the same turn, per the brief's own example.
- `reject`, `topic_change`, or `ambiguous` → close the proposal as `discarded`/`rejected` (§3.7), then continue to `classify_route_node` on the question as given — a topic-change message IS the next real question, answered normally, while the now-abandoned proposal is explicitly audited as `discarded` rather than left to expire quietly. This matches the brief's own rubric directly: *"Si rechaza, cambia de tema o responde de forma ambigua, cierra la propuesta sin guardar memoria."* Moving on to a different question, **within the same real conversation**, is a legitimate signal that the user is done with the pending proposal — it is not something this design should leave hanging indefinitely just because the next message wasn't explicitly "no."

**The correction, and why the earlier "leave it untouched" draft was wrong:** that draft was trying to fix a *different* problem — under the `user_id` fallback, a message from a genuinely separate conversation (a different tab, different ticket) was being evaluated against, and incorrectly discarding, a pending proposal it had nothing to do with. But "leave every `topic_change` untouched, always" fixes that by breaking the opposite, far more common case: a user who asks an unrelated follow-up *within the same real conversation* legitimately expects their abandoned proposal to be closed, not left silently pending forever. **These two cases are structurally indistinguishable without a real `conversation_id`** — `get_pending_proposal(user_id, conversation_id)` returns the exact same row for "the same conversation, next topic" and "a different conversation that happens to share this user's fallback key," because under the fallback there is only one `(user_id, conversation_id)` key for both. No routing rule evaluated *after* that lookup can recover information the lookup itself already discarded.

**So this design makes the correct choice for the case it can get right, and documents the other as an unresolved cost of the fallback — not something to paper over with a different default.** `topic_change` discards (correct for same-conversation, matching the rubric); under the fallback specifically, this means a message from a *different* conversation can still incorrectly discard another ticket's pending proposal — the original problem, now named precisely rather than "fixed" by a change that broke something else. **This is the strongest concrete argument in this document for shipping a real, client-generated `conversation_id` from v1 wherever the calling client supports multiple concurrent conversations** (§3.5's note, O-M8) — not a nice-to-have, but the only way to make both of the acceptance matrix's "same conversation" and "different conversation" rows (§8) pass simultaneously; under the fallback, at most one of them can.

### 3.7 Applying the decision — idempotent, race-safe, and anchored to the exact version the user saw

**Approve — CAS anchored to `pending.id`, the exact row `resolve_pending_proposal_node` fetched and (when provided) matched against `in_response_to_proposal_id`:**

```sql
UPDATE agent_memory_proposals
   SET status = 'approved', decided_at = now()
 WHERE id = :proposal_id AND status = 'pending'
RETURNING id;
```

**Revised in this pass (Goldfish finding 2b): this `WHERE` matches `status = 'pending'` only, never `edited_pending`.** The earlier draft matched both, which meant a genuinely concurrent Approve and Edit on the *same* row could race in a way the row-level lock order didn't prevent: if the Edit's statement committed first (setting the row to `edited_pending` and inserting a new `pending` row elsewhere), a blocked Approve `UPDATE` with the old, broader predicate would still match that now-`edited_pending` row once unblocked — succeeding against the pre-edit `proposed_value` and writing a stale fact, exactly the failure `in_response_to_proposal_id` exists to prevent, except this time nothing would have caught it (the staleness check in §3.6 only protects a *later* turn that re-fetches; it does nothing for a request already in flight with `:proposal_id` fixed before the race started). Matching only `status = 'pending'` closes this structurally: once a row is `edited_pending`, no Approve statement — in flight or new — can ever match it again, full stop, regardless of timing.

This is still a compare-and-swap: it affects exactly one row the first time, and **zero rows on a retry** (the status is no longer `pending`) — the structural idempotency guarantee from before is unchanged. What's new is *which* `id` this statement is ever called with: never "whatever's currently pending," always the specific `pending.id` §3.6 resolved (and validated against `in_response_to_proposal_id` when the caller sent one). The fact write (§3.2's CTE) only ever runs when this `UPDATE` actually returned a row; `applied_fact_id` is set, in the same transaction, to the new fact's id only after that fact insert succeeds.

**The symmetric case — what happens when the Edit loses instead.** If an Approve commits first, a concurrent Edit's own `UPDATE ... WHERE id = :proposal_id AND status IN ('pending', 'edited_pending')` (§3.7's Edit statement, below — its own `WHERE` still needs to match a possibly-already-`edited_pending` row from a prior retry of itself, so it keeps both statuses) re-checks against the now-`approved` row once unblocked: no match, the CTE's `RETURNING` is empty, and the dependent `INSERT ... SELECT ... FROM closed` inserts **zero rows**. The edit is lost silently unless the caller checks for this: `memory.resolve_proposal()` must inspect the statement's affected-row-count and, on zero, re-`SELECT` the proposal by `:proposal_id`, discover it's `approved`, and report that back the same way `stale_proposal` already does for the reverse ordering (§3.6) — *"esta propuesta ya fue aprobada con el valor X antes de que tu corrección se aplicara."* This is not optional error handling; without it, a user's edit can vanish with no indication it never took effect.

**Worked concurrency case — approval racing with an edit, proving a stale version can never be saved:**

1. Proposal P1 (`id=p1`, `status=pending`, `proposed_value=A`) is shown to the user. The response carries `proposal_id=p1`.
2. Before the user's next message arrives, a concurrent turn (another tab, or — once a real per-tab `conversation_id` exists — a genuinely separate conversation that happens to share the degenerate `user_id` fallback, §9 O-M8) edits P1: the §3.7 "Edit" statement below runs, setting P1's status to `edited_pending` and inserting P2 (`id=p2`, `status=pending`, `proposed_value=B`, `previous_proposal_id=p1`).
3. The user's message ("sí, guárdalo") now arrives, carrying `in_response_to_proposal_id=p1` (what they actually saw).
4. `resolve_pending_proposal_node` fetches the *current* pending proposal for the conversation — now P2 — and compares it against `p1`: **mismatch.** The node does **not** classify "sí, guárdalo" against P2's content and does **not** run the Approve CAS against `p2`. It returns a `stale_proposal` result instead (§3.6).
5. The turn's answer surfaces P2's content as the now-current proposal and asks for a fresh, explicit confirmation of *that* — the user's original "sí" is never silently reattributed to a value (`B`) they never saw.

Without the `in_response_to_proposal_id` anchor, step 4 would instead fetch P2 as "whatever is pending," classify "sí, guárdalo" against it, and the Approve CAS (anchored only to "the currently pending row" rather than a caller-supplied id) would succeed against `p2` — writing `B` to `agent_memory_facts` under an approval the user never actually gave for `B`. This is exactly the failure this anchor exists to prevent.

**A second, genuinely different concurrency case the above does not cover: two in-flight requests racing on the identical row, not a stale read of an already-committed edit.** The worked case above is sequential — the Edit fully commits *before* the Approve request is even evaluated. The narrower, harder case is two requests, one Approve and one Edit, both already targeting `:proposal_id = p1` (both read `p1` as the pending proposal before either wrote anything), submitted close enough together that neither has committed when the other's `UPDATE` statement starts. Postgres row-locks the first writer in; the second blocks until the first commits, then re-evaluates its own `WHERE` clause against the now-updated row:
- If the Approve wins the lock first, `p1` becomes `approved`. The blocked Edit's `WHERE id = :proposal_id AND status IN ('pending', 'edited_pending')` no longer matches (`status = 'approved'`) once unblocked — it affects zero rows, and the dependent `INSERT` (which only runs `FROM closed`, §3.7's CTE) inserts nothing. The edit is lost unless explicitly handled — see the zero-rows handling specified just above this example.
- If the Edit wins the lock first, `p1` becomes `edited_pending` and `p2` is inserted. The blocked Approve's `WHERE id = :proposal_id AND status = 'pending'` (narrowed in this pass, Goldfish finding 2b, specifically to prevent this) no longer matches `p1` once unblocked — it affects zero rows, the fact-write CTE never runs, and nothing is saved from this Approve attempt. This is the correct outcome: an approval that was already in flight against a value that got edited out from under it must not succeed, even though its `:proposal_id` was fixed before the edit happened — matching only `status = 'pending'` (not also `edited_pending`) is what makes this true regardless of exactly how the two requests interleave, not just for the sequential case.

Both sub-cases are now closed without relying on timing: the narrowed `status = 'pending'` predicate means an Approve can **never** succeed against a row an Edit has touched, in either ordering, and an Edit that loses the race to an Approve is detected via its own zero-rows result rather than silently vanishing.

**Edit:** a single atomic statement, same CTE shape as §3.2's fix (never two bare statements, for the same reason), now also setting the explicit chain pointer:

```sql
WITH closed AS (
    UPDATE agent_memory_proposals
       SET status = 'edited_pending', decided_at = now()
     WHERE id = :proposal_id AND status IN ('pending', 'edited_pending')
    RETURNING id, user_id, conversation_id, scope_type, scope_id, evidence_ticket_id, source_run_id
)
INSERT INTO agent_memory_proposals (id, user_id, conversation_id, scope_type, scope_id, field_name, proposed_value, evidence_ticket_id, source_run_id, status, previous_proposal_id)
SELECT :new_id, user_id, conversation_id, scope_type, scope_id, :field_name, :edited_value, evidence_ticket_id, source_run_id, 'pending', id
FROM closed;
```

The old proposal's terminal status is `edited_pending` (not `edited` — it is still logically "the thing that led to the new pending row," and the new row is itself immediately `pending` again, awaiting confirmation of the *edited* value). `previous_proposal_id` makes the chain an **explicit, queryable linked list** (`WHERE previous_proposal_id = :id`), not something inferred from `created_at`/`conversation_id` ordering — this is what makes **two edits in a row** fully reconstructable: P1 (`edited_pending`) → P2 (`edited_pending`, `previous_proposal_id=p1`) → P3 (`pending`→eventually `approved`, `previous_proposal_id=p2`) is a walkable chain by id, not a guess from timestamps. A terminal `status` value sitting in a single mutable row is explicitly **not** treated as sufficient proof of the trail on its own — every row's content fields (`field_name`/`proposed_value`/`scope_*`/`evidence_ticket_id`) are set once at `INSERT` and never updated afterward; only `status`/`decided_at`/`applied_fact_id` ever mutate, and only via the one-way CAS transitions in this section — so the *chain of rows*, not any single row's final status, is the auditable evidence.

The edited value is re-validated against the same evidence rule as §3.4 (point 1) before this statement ever runs — an edit that tries to point at a different, unconfirmed ticket is rejected the same way a fresh proposal would be.

**Branching on `kind` at approval time.** The Approve CAS above is identical for both proposal kinds — only what happens *after* it returns a row differs: `kind='fact'` writes `agent_memory_facts` (§3.2's CTE); `kind='episode'` calls `memory.record_episode()` using the draft already stored in `proposed_value` and enqueues `index_episode`, the same as §4.3's normal write path (§4.5). Editing/rejecting/discarding work identically for both kinds — there is nothing kind-specific about anything else in this section.

**Reject / topic_change / ambiguous — all three close the proposal, distinguished only by what they record:**

```sql
UPDATE agent_memory_proposals
   SET status = :outcome, decided_at = now()   -- outcome ∈ {'rejected', 'discarded'}
 WHERE id = :proposal_id AND status = 'pending';
```

**Narrowed to `status = 'pending'` for the same reason as the Approve CAS above (Goldfish finding 2b):** a reject/discard resolution must never succeed against a row a concurrent Edit has already moved to `edited_pending` — that row has already been superseded, and marking it `rejected`/`discarded` after the fact would misrepresent what actually happened (the proposal wasn't rejected, it was edited; recording `rejected` on it would corrupt the audit trail §3.8 depends on). On zero rows affected, the same re-`SELECT`-and-report pattern from the Approve case applies.

`rejected` is used only for an explicit "no, that's wrong" — a real, informative signal that the proposed correction was actually incorrect. `discarded` is used for both `topic_change` and `ambiguous` — the user moved on (clearly, to a new topic) or engaged unclearly, but in neither case affirmatively rejected the content. Both are logged as `discarded`, not silently dropped: the audit trail (§3.8) shows that a proposal existed and was abandoned, same as a rejection shows it existed and was refused — the distinction between `rejected` and `discarded` is about *why* it closed, not *whether* it's recorded.

**Concurrent turns on the same conversation:** `agent_memory_proposals_one_pending_idx` (§3.5) guarantees at most one `pending`/`edited_pending` row per `(user_id, conversation_id)` at the database level. Two near-simultaneous messages for the same conversation (e.g. a double-submitted correction) racing to `INSERT` a *new* proposal: the loser's insert hits the unique violation; the caller must catch this, re-`SELECT` the now-existing pending row, and re-run §3.6's classification against *that* row instead of erroring — this is the same "evaluate the incoming message against whatever pending proposal already exists" logic §3.6 already specifies, just entered from the write-conflict path instead of the normal read path, so no new code shape is required, only this explicit fallback.

### 3.8 Audit trail, and keeping it separate from retrievable memory

`agent_memory_proposals` **is** the audit log for corrections — every proposal and its final outcome (`approved`/`rejected`/`edited_pending`→chained/`discarded`/`expired`) is one row, with `decided_at` and, for approvals, `applied_fact_id`. It answers "what was proposed, by what evidence, and what happened to it" without a separate audit table.

**Reference, never copy, of the originating message:** `source_run_id` points at `tracing.py`'s own `agent_runs` table (`tracing.start_run()`'s row — confirmed to already store the run's question) — the proposal row never stores the raw question text a second time. This matters for exactly the reason the brief names: whatever data-handling rule governs what's allowed to sit in `agent_runs` (redaction, access control, future deletion) then governs the *one* copy of that content, not two independently-drifting copies. If `agent_runs` is ever redacted or a row is deleted (e.g. a user's data-deletion request), `source_run_id` simply becomes a dangling reference — the proposal's own structured fields (`field_name`/`proposed_value`/`scope`) are not affected, since they were extracted at proposal-creation time, not re-read from the trace later.

**Isolation from retrievable memory, enforced structurally, not by convention:** `load_memory_node` (§5.1) and the Qdrant episode indexer (§4.3) never query `agent_memory_proposals` — only `agent_memory_facts`/`agent_memory_episodes`. A `pending`/`rejected`/`discarded`/`expired` proposal is therefore unreachable by any read path the agent has, by construction (there is no code path from `agent_memory_proposals` to a tool/compose output at all, only to `agent_memory_facts` via the CAS insert in §3.7). This is the direct answer to *"solo la memoria aprobada debe estar disponible para consultas o indexación"* — it isn't a filter applied at read time, it's that unapproved content was never written to a table any read path touches.

### 3.9 Consolidation and retirement — facts

Dedup is already structural (§3.2's note: one controlled `field_name` vocabulary, one unique "current" row per key). What's new here is proposal lifecycle hygiene and whether a *fact*, once current, ever goes stale on its own:

- **Pending-proposal expiration.** A proposal left unanswered (the user never sends a next message that engages with it at all — a `topic_change` message no longer resolves it either, §3.6) would otherwise block that conversation's single-pending-proposal slot forever. A periodic sweep (same reconciliation-job family as §4.3's episode-indexing recovery — both are "find rows in a known state older than a threshold" queries over Postgres) marks any `pending` row (never `edited_pending`, which is already terminal — fixed in this pass, see §3.5's index note) with `created_at < now() - interval '24 hours'` as `expired`. **No company policy was found governing this** (checked `docs/company-knowledge-base/` directly — nothing on data retention applies to a chat correction flow); 24 hours is a reasoned default — a correction exchange is expected to resolve within the same working session, not carry across days — and is a tunable constant, not an architectural commitment (tracked under O-M10, §9).
- **What actually satisfies the audit requirement — revised in this pass to stop over-justifying indefinite retention.** The brief's point 4 requires being able to reconstruct *what was proposed and what the user decided* — that is `agent_memory_proposals`' job (§3.8), and it alone is sufficient: every proposal row, its content, and its terminal outcome (`approved`/`rejected`/`edited_pending`→chained/`discarded`/`expired`) is retained indefinitely, independent of anything below. **This does not, by itself, require keeping a superseded fact's raw `field_value` content forever** — the earlier draft of this design conflated "the decision history must be reconstructable" (true, satisfied by proposals) with "therefore every old correction's literal text must never be deleted" (a separate claim this pass withdraws as an automatic justification). The decision — *that* a correction happened, when, by whom, under what evidence — is preserved by the proposal row regardless of what later happens to the fact's own content.
- **Facts: an explicit, named retention decision, not an unexamined "forever."** `agent_memory_facts` rows are never hard-deleted (the row, its scope, and its position in the `superseded_by` chain remain, for structural integrity — §6's conflict-resolution rule depends on the chain existing). But a **superseded** (non-current) fact's `field_value` content is tombstoned (set to `NULL`/a redaction marker, in place) **36 months** after `superseded_at` — the same explicit, tunable horizon as episodes' second tier (§4.4), chosen for consistency, not derived from a company policy (none exists). A **current** fact's content is never tombstoned while it's current, regardless of age — dropping a still-active correction because of its age would reintroduce exactly the problem this design exists to solve. This is tracked under O-M10 (§9) alongside the other time constants in this document. **The 36-month hard-delete/tombstone sweep itself is specified here but not implemented in this pass — tracked as PENDIENTE under O-M10 (§8/§9), same status as episodes' own second tier (§4.4).**

**Consolidation, against the briefing's own suggested alternative (added 2026-12-17) — `docs/company-knowledge-base/brasaland-memory-politics.md` explicitly flags this as "a design decision you must justify yourself, not a fixed requirement":**

> "With 14 active locations, episodic memory can grow fast if it isn't grouped by location. Consider having consolidation summarize by location + category (hours, suppliers, known incidents) instead of storing every correction as a loose entry."

**Decision: keep the existing per-correction row design (one `agent_memory_facts` row per correction, chained by `superseded_by`/`superseded_at`) as the system of record; do NOT adopt location+category grouping as a replacement for it.** Justification, worked through rather than asserted:
1. **The supersede chain IS the audit trail (§3.8).** A grouped "one summary row per (location, category)" representation would have to either throw away the exact sequence of corrections (which one superseded which, by whom, under what evidence) or maintain the same per-correction rows underneath the summary anyway — at which point grouping is a read-time *view*, not a storage-layer replacement. §3.8's reconstructability requirement is satisfied by the chain existing; collapsing it into a mutable per-location summary would make "what did the manager actually say three corrections ago" unanswerable without re-deriving it from the chain regardless.
2. **Exact-match lookup semantics, not search.** §2's own storage-choice table draws this distinction for facts generally: "needs an exact key... not similarity search." A `(scope_type, scope_id, field_name)` lookup is already O(1) via the unique partial index (§3.2) — grouping by `(branch, category)` doesn't make recall faster or more correct, since the lookup was never a full-table scan to begin with. At Brasaland's actual current scale (14 locations, a handful of `field_name` values per location — §9's O-M2/O-M3 note the vocabulary is deliberately small), "episodic memory can grow fast" is a real concern for *episodes* (free-text, unbounded, similarity-searched — §4.4 already has a 12-month Qdrant retirement + 36-month Postgres purge for exactly this reason) but not for *facts*: the unique index already caps live rows at one-per-key, so the table's live (non-superseded) size is bounded by `14 locations × |field_name vocabulary|`, not by how many times a correction was made.
3. **Simplicity, and not solving a problem that doesn't exist yet.** Grouping adds a second write path (update the branch+category summary in addition to inserting the correction row) and a second source of truth that can drift from the chain it's supposedly summarizing — exactly the kind of complexity §3.2's design review already rejected once for a *different* reason (the two-bare-statement race). If branch-scoped facts grow enough in practice that a manager-facing "all known facts for this location" view becomes awkward from raw rows, that view can be built with a single `WHERE scope_type='branch' AND scope_id=:branch AND superseded_at IS NULL` query (already exactly how `load_facts()` works) — no schema change needed. **This is deferred, not rejected outright**: if a real volume problem is observed later (O-M10, alongside the other tunable constants in this document), a read-time grouped view is the first thing to build — never a replacement for the per-correction system of record this section keeps.

---

## 4. Episodes (similar resolved incidents)

### 4.1 Schema

```sql
-- supabase/migrations/<next>_create_agent_memory_episodes.sql

CREATE TABLE IF NOT EXISTS agent_memory_episodes (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    incident_id         text NOT NULL REFERENCES incidents(id),
    branch              text NOT NULL,      -- copied from incidents.branch at write time (§1.3: free text, no FK target)
    category            text NOT NULL,      -- copied from incidents.category — a cheap pre-filter signal alongside branch
    symptom             text NOT NULL,      -- incidents.title + incidents.description, snapshotted at resolution time
    context             jsonb,              -- optional: RAG chunks / tool results actually surfaced during the resolving conversation (see §4.2)
    actions             text NOT NULL,      -- see §4.2 — requires a new incidents.resolution_notes column
    confirmed_outcome   text NOT NULL,      -- human-readable summary of the satisfaction_score + status, e.g. "resolved, satisfaction 4/5"
    satisfaction_score  integer NOT NULL CHECK (satisfaction_score BETWEEN 1 AND 5),
    resolved_by         integer REFERENCES users(id) ON DELETE SET NULL,  -- known only once §1.5's gap is closed; nullable until then
    created_at          timestamptz NOT NULL DEFAULT now(),
    qdrant_point_id     uuid NOT NULL,      -- deterministic, computed at insert time (§4.3) — stored so a reconciliation job never has to recompute it
    qdrant_indexed_at   timestamptz         -- NULL until the Qdrant upsert has actually succeeded; the recovery signal (§4.3)
);

CREATE INDEX IF NOT EXISTS agent_memory_episodes_pending_idx
    ON agent_memory_episodes (created_at)
    WHERE qdrant_indexed_at IS NULL;

CREATE INDEX IF NOT EXISTS agent_memory_episodes_incident_idx
    ON agent_memory_episodes (incident_id);

COMMENT ON TABLE agent_memory_episodes IS
    'One row per CONFIRMED, human-APPROVED incident resolution — never '
    'written from a successful tool call or a generated answer alone, and '
    'never written directly even from a real resolution without an '
    'explicit approval (agent_memory_proposals, kind=''episode''). '
    'qdrant_indexed_at NULL means the Qdrant write for this row has not '
    'yet succeeded — agent_memory_episodes_pending_idx is the '
    'reconciliation job''s query.';
```

### 4.2 The authorizing event, revised: resolution provides the evidence; approval is what actually saves it

**Decided in this pass (O-M4), following the product recommendation: `resolution_notes` is optional on close, not a new required field.** `update_incident_status` keeps its current, unchanged evidence rule — `satisfaction_score` required on resolve (§1.3), nothing more — so every ticket that can close today, including every CSV-imported/historical one, can still close exactly as it does today. This design adds `incidents.resolution_notes text` (nullable) as a new, optional field on `IncidentStatusUpdate`/the MCP `UpdateIncidentStatusArgs`, **never gated by a `resolved_incidents_require_score`-style validator** the way the original draft of this design proposed — that would have been a backward-incompatible contract change this pass explicitly withdraws.

**What `resolution_notes` actually gates is not ticket-closing — it's whether an episode can even be *proposed*.** The authorizing sequence is now two separate, explicit steps, neither of which alone is sufficient:

1. **Evidence exists:** the incident is `status="resolved"` (via `update_incident_status`, the real chokepoint, §1.4/§4.3) *and* `resolution_notes` is non-null, *and* `satisfaction_score` is present (already guaranteed by §1.3's existing rule). Nothing upstream of a real, persisted resolution with documented notes is sufficient — not a successful MCP read, not an agent-composed answer (`compose.py`), not a client-claimed "this fixed it." This matches the brief's own requirement: *"Una respuesta del agente o una acción ejecutada con éxito por MCP, por sí solas, no demuestran que el problema se haya resuelto."*
2. **A human explicitly approves saving it as a reusable episode.** Evidence existing only creates an `agent_memory_proposals` row, `kind='episode'` (§3.5's schema, extended — see below) — it does **not** write `agent_memory_episodes` directly. The same propose → confirm-next-turn → CAS-approve machinery §3.5-§3.7 already specify for corrections applies here, unmodified: `resolve_pending_proposal_node` evaluates the next turn against this pending episode proposal exactly as it would a fact proposal, and only an explicit `approve` writes `agent_memory_episodes` and enqueues indexing. **This unifies what used to be two separate mechanisms** (an automatic write at resolution time, plus a separate lazy "episode" path for historical tickets, §4.5 in the prior draft) **into one**: every episode, fresh or historical, is proposed and then explicitly approved — the only difference between a fresh resolution and a historical one is *when* evidence becomes available to trigger the proposal (immediately after `update_incident_status`, vs. the next time someone happens to look up an old ticket that already had sufficient evidence on file — §4.5).

Proposal content for `kind='episode'`: `scope_type='ticket'`, `scope_id=<the incident's id>`, `field_name='episode'` (a fixed sentinel — there is no corrected field, same convention as the prior `episode` kind), `proposed_value` holds the draft episode as JSON (`symptom` from `title`/`description`, `actions` from `resolution_notes`, `confirmed_outcome` from `status`/`satisfaction_score`) — all fields already real and already on the incident row at proposal-creation time, nothing fabricated or guessed.

`context` (optional `jsonb` on the eventual `agent_memory_episodes` row) is populated from whatever RAG chunks or tool results were actually part of the conversation that led to this resolution, if the resolving conversation ran through the agent — snapshotted into the proposal's draft, never re-derived later. If the resolution happened entirely outside the agent, `context` is simply `NULL`; the proposal is still created, since the authorizing evidence doesn't require the agent's own involvement — only the resolution and the notes.

`resolved_by` stays nullable until §1.5's gap closes (the MCP audit log records the OAuth *service* identity, not a human actor) — this design does not fabricate an actor where none is recorded. (Note: the human who *approves* the episode proposal is recorded via the proposal's own `user_id`/`created_by` trail regardless — `resolved_by` specifically means "who closed the ticket," a distinct fact this design still can't source.)

### 4.3 Qdrant payload and the write mechanism

Collection: `brasaland_agent_episodes` (new — never reuses `brasaland_knowledge_base`; same `Distance.COSINE`, same `EMBEDDING_DIM`/embedding model as the KB pipeline, via the exact same `embed()`, for the same reason the KB pipeline keeps indexing/query embedding identical — see §1.6).

```python
PointStruct(
    id=str(uuid.uuid5(_EPISODE_ID_NAMESPACE, f"episode:{episode_id}")),  # own fixed namespace constant, never indexing.py's — different logical ID space
    vector=embed(f"{symptom}\n\n{context_text}"),
    payload={
        "episode_id": str(episode_id),       # back-reference to agent_memory_episodes.id — Postgres stays the system of record
        "incident_id": incident_id,
        "branch": branch,                    # pre-filterable at query time, §5.2
        "category": category,
        "confirmed_outcome": confirmed_outcome,
        "satisfaction_score": satisfaction_score,
        "created_at": created_at.isoformat(),
    },
)
```

**Write path, now in two parts — evidence creates a proposal (non-transactional with the status update); approval creates the episode (transactional with the CAS):**

**Part A — evidence triggers a proposal, right after (not inside) the status-update transaction, and ONLY if §1.7's gate allows it.** `app/services/incidents.py:update_incident_status` (lines 461-493) opens its own `Session(engine)` via `_get_session()` and commits before returning — it owns its transaction start-to-finish. **Confirming, not removing, the refactor O-M4's resolution requires:** creating the `agent_memory_proposals` row (`kind='episode'`) does **not** need to share that transaction the way the original draft's direct-episode-insert did — a proposal is just evidence that *might* become an episode, not the episode itself, so losing a proposal-creation call to a crash is recoverable (the same evidence is still sitting on the incident row; a future lookup through §4.5's lazy path creates the proposal again) in a way losing the real episode write would not have been. This removes the hardest part of the original transactional requirement — **`update_incident_status` no longer strictly needs the injected-session refactor for this specific step**, though it's still good practice if build time allows.

**Closing a gap Goldfish found (1b): §1.7's "disabled" branch must disable episode-proposal *creation*, not only episode *reading* (§5.2).** §1.7 itself promises ticket-scoped memory read *and* write are disabled together under that branch — an `agent_memory_proposals` row with `kind='episode'`, `scope_type='ticket'` is a write by §3.5's own schema, so creating one for a ticket the gate excludes is exactly the write §1.7 says shouldn't happen, even though it would never be surfaced at read time (§5.2's per-candidate filter would still catch it there). Proposal creation for `kind='episode'` therefore requires `authz.may_read_ticket(user_id, incident_id)` to be `True` as a precondition — under the disabled branch, no proposal is created at all, not merely never surfaced; the evidence sits unused on the incident row until the gate opens, same as if `resolution_notes` itself were simply absent.

**Part B — approval is what actually writes the episode, transactionally, exactly like a fact approval:**

1. The Approve CAS (§3.7) for a `kind='episode'` proposal affects exactly one row, same as a fact approval — idempotent, zero rows on retry.
2. In the **same transaction** as that CAS succeeding, `memory.record_episode()` inserts the `agent_memory_episodes` row from the proposal's `proposed_value` draft (`qdrant_indexed_at=NULL`, `qdrant_point_id` computed deterministically from the new row's id right there). This is the transactional guarantee the original draft asked for — just anchored to the approval, not to the original `update_incident_status` call, which is the step that's actually idempotent-replayable if lost.
3. After that transaction commits, enqueue `app.tasks.agent_memory.index_episode.delay(episode_id)` — same Celery shape as `process_incidents_csv`. A crash between this commit and the enqueue call leaves the episode row durable with `qdrant_indexed_at IS NULL` — the reconciliation sweep below recovers it, same as before.
4. The task: reads the episode row, calls `embed()` (via the same `kb_rag.py`-style sys.path shim — §1.6), `client.upsert()`s the single point, then sets `qdrant_indexed_at=now()`.
5. **Idempotency is structural, not a separate guard column check like `task_tracking.is_already_persisted`:** the point ID is deterministic from `episode_id`, so a retried upsert overwrites the exact same point — never a duplicate.

**Recovery when Qdrant is down:** `agent_memory_episodes_pending_idx` (§4.1) is the entire recovery mechanism — a periodic job (Celery beat task, or a manual rerun of the same shape as this pipeline's own `setup()`) runs:

```sql
SELECT id FROM agent_memory_episodes
 WHERE qdrant_indexed_at IS NULL AND created_at < now() - interval '5 minutes';
```

and re-enqueues `index_episode` for each. Postgres is the durable queue here, exactly matching `task_tracking.py`'s own stated reason for not trusting Celery/Redis state for this (§1.8): a row that exists with `qdrant_indexed_at IS NULL` is unambiguous evidence of "pending," regardless of whether a worker ever picked up the original task.

---

### 4.4 Retirement from Qdrant — what expires, when, and why

**No data-retention policy for agent memory exists in `docs/company-knowledge-base/`** (checked directly: the only retention-adjacent document found is the waste-protocol page, which governs physical food waste, not data) — so this policy is proposed and justified here, not derived from an existing company rule, and is tracked as tunable under O-M10 (§9).

- **Why episodes need retirement at all, unlike facts (§3.9):** episodes feed a *similarity* search, not an exact lookup. An episode referencing a discontinued SKU, a since-changed supplier process, or a branch procedure that's been superseded doesn't just sit inertly like an old fact would — it can actively surface as "similar precedent" for a current problem and recommend something no longer correct. Facts have no such failure mode (an exact-match lookup either finds the current row or it doesn't); episodes do.
- **Default policy (proposed, justified, tunable):** an episode is retired 12 months after `created_at`. Justification: this repo's own inventory/catalog data changes at least on that cadence (nothing in `docs/company-knowledge-base/` suggests SKUs/suppliers/branch procedures are stable for longer), and nothing in the acceptance matrix or the brief requires a shorter or longer horizon — 12 months is a conservative middle point, not a precise business requirement.
- **Mechanism — two layers, so a crash mid-retirement never leaks a stale result:**
  1. `agent_memory_episodes` gains `is_active boolean NOT NULL DEFAULT true` and `retired_at timestamptz`. The Qdrant payload (§4.3) also carries `is_active` and is **re-upserted** (not a separate delete-then-check) whenever retirement runs — so even if the actual point delete (layer 2) hasn't happened yet, every read-time `query_points` call (§5.2) adds `is_active=true` to its `query_filter` and excludes it immediately.
  2. The same periodic reconciliation job family as §4.3's pending-episode sweep (reusing whatever scheduler O-M7 resolves to — this is not a second, separately-scheduled job) also runs: `SELECT id FROM agent_memory_episodes WHERE is_active AND created_at < now() - interval '12 months'`, and for each: sets `is_active=false, retired_at=now()` in Postgres, re-upserts the Qdrant point's payload with `is_active=false`, then deletes the point outright (`client.delete(points_selector=PointIdsList(...))`, same call `indexing.py`'s own stale-point cleanup already uses).
  3. The Postgres row is **never deleted** — same audit-permanence principle as facts (§3.9): `agent_memory_episodes` remains a complete historical record of every confirmed resolution ever recorded; only its Qdrant *searchability* is retired.
- **An episode whose underlying resolution is later corrected** (Goldfish's earlier finding: no "amend a resolved incident" path exists in the code today — `IncidentUpdate`'s fields exclude `status`/`satisfaction_score`/`resolution_notes`) is explicitly **not handled by this design** — it is a real, named gap: until an amend path exists, a wrong `resolution_notes` value that already produced an episode has no correction mechanism beyond manual retirement. Not solved here; stated plainly rather than silently assumed away.
- **A further, longer-horizon tier: the Postgres row itself.** §4.4's policy above only retires Qdrant *searchability* — the `agent_memory_episodes` row stays forever under that policy alone, same audit-permanence principle as facts (§3.9). Re-examined in this pass: indefinite Postgres retention has no stated justification either, beyond "nothing says otherwise" (no retention/privacy policy of any kind was found in `docs/company-knowledge-base/` — checked directly, again, for this pass). Proposed, justified, tunable second tier: **36 months after `created_at`** (i.e. 24 months after the 12-month Qdrant retirement), the Postgres row is hard-deleted outright — by that point the row has long since stopped being searchable, and whatever audit value it had is judged to have passed too. This is a reasoned default, not a business requirement, tracked under O-M10 (§9) alongside the other time constants in this document — a company-stated retention policy, if one is later adopted, should replace it rather than this design asserting indefinite retention as the only safe default.

### 4.5 Historical / CSV-imported resolutions — the same proposal flow, just triggered lazily instead of immediately

**The original brief (§0) requires learning from confirmed resolutions going forward — it does not require recovering historical, CSV-imported resolutions as a precondition for a GO.** `analyze()`/`create_incident()` (`app/services/incidents.py:191-257`, the CSV-ingestion path `seed_incidents.py` also uses) can insert an incident with `status="resolved"` and a `satisfaction_score` already set, entirely bypassing `update_incident_status` — so these rows never trigger §4.2's "immediately after resolution" proposal. This design does not add a bulk backfill job to retroactively fix that: a one-time migration script that walks every historical row and manufactures proposals for all of them is explicitly **not proposed** — it would pressure a human to rubber-stamp approvals in bulk, defeating the point of requiring one at all.

**Instead: the exact same `kind='episode'` proposal from §4.2, just created at a different moment — and gated by the same §1.7 check.** When `query_tool_node` (or any future write-capable path) looks up an incident via `query_incident` and finds `status="resolved"` with `satisfaction_score` and `resolution_notes` both present (§4.2's evidence bar — note `resolution_notes` may simply have been added later, by someone editing a historical ticket, not only at CSV-import time), **and `authz.may_read_ticket(user_id, incident_id)` is `True`** (§4.2 Part A's gate applies identically here — under the disabled branch, lazy evaluation never creates a proposal either, same as the fresh-resolution path), but **no** `agent_memory_episodes` row yet references that `incident_id` and no proposal is already pending for it, it creates the proposal then. There is no second kind, no second mechanism — §4.2's Part B (approval → `record_episode()` → enqueue indexing) applies identically regardless of whether the proposal was created the instant a ticket resolved or months later when someone happened to revisit it.

**Non-blocking gap, flagged for completeness (Goldfish finding 2c):** the "no proposal is already pending for it" check above is a plain read-then-write with no backing uniqueness constraint — unlike facts, which have `agent_memory_facts_current_idx` enforcing true uniqueness. Two different conversations (different `user_id`/`conversation_id`, so `agent_memory_proposals_one_pending_idx` doesn't apply across them) could, in principle, both pass this check concurrently and create two independent `pending` episode proposals for the same `incident_id`, each later approvable into its own `agent_memory_episodes` row — a redundant episode, not corrupted data, but undiscussed until now. Accepted as a low-stakes race for v1; if it matters later, the minimal fix is a partial unique index: `CREATE UNIQUE INDEX ON agent_memory_proposals (scope_id) WHERE kind = 'episode' AND status = 'pending'` (consistent with §3.5's fix — `edited_pending` is terminal, never part of an "active" predicate).

This satisfies "an imported incident can be evaluated when it's looked up, if it carries sufficient evidence, and goes through proposal and approval" literally — and explains why no backfill job is a condition for implementation to start: coverage of the historical corpus grows organically, exactly when (and only when) someone actually revisits one of those old tickets, never in bulk and never unattended.

## 5. Reading — exact graph insertion points

### 5.1 Facts: a new node between `classify_route` and `query_tool`/`retrieve`

`app/services/rag_agent/graph.py` — add `load_memory_node`, wired in `build_graph()` (`graph.py:263-300`) right after `classify_route`'s conditional edges, before both `query_tool` and `retrieve` (every route benefits: a RAG-only question can still surface "ya corregiste esto antes" if relevant).

```python
def load_memory_node(state: AgentState, config: RunnableConfig) -> dict:
    user_id = config["configurable"]["user_id"]  # §1.1's prerequisite — threaded from run_query()
    ticket_id = (state.get("tool_args") or {}).get("ticket_id")
    ticket_authorized = authz.may_read_ticket(user_id, ticket_id) if ticket_id else None  # §1.7 — True/False per Brasaland's confirmed policy, never a silent default
    facts = memory.load_facts(user_id=user_id, ticket_id=ticket_id if ticket_authorized is not False else None)
    return {"memory_facts": facts}
```

**Applying §1.7's closed decision:** `authz.may_read_ticket()` returns `True` unconditionally only once Brasaland has confirmed global ticket access is the intended v1 policy (§1.7's first branch); otherwise it returns `False` unconditionally, as a hard off-switch for ticket-scoped memory, until a real per-ticket rule exists (§1.7's second branch). It is never a silent, unexamined pass-through — one of the two branches must be explicitly confirmed before this module ships with either behavior. When a narrower rule *is* eventually defined, this is the one place it plugs in, and `load_memory_node` never needs to change again. **Graceful degradation (per the brief: *"Sin ticket autorizado, el agente debe poder seguir respondiendo por su flujo normal"*):** if `ticket_authorized is False`, `ticket_id` is dropped from the fact lookup entirely — `load_memory_node` still runs (for user-scoped facts) and never raises, never blocks `classify_route`'s already-decided routing, and `query_tool_node`/`retrieve_node` proceed exactly as before, confirmed against the real `graph.py`: nothing downstream of this node reads `memory_facts`/`memory_episodes`, so returning none of them cannot block or crash the existing flow.

**Correcting an overstatement from the earlier draft (Goldfish finding 1a): §1.7's gate governs ticket-scoped *memory*, not the live `query_incident` call itself.** `query_tool_node` (`graph.py:124-136`) calls `query_incident` with whatever `ticket_id` is already in `state["tool_args"]` unconditionally — nothing in this design mutates that state or short-circuits that call, and §1.7 itself is explicit that no per-ticket authorization exists anywhere in the real backend or MCP layer to check against in the first place. So under the "disabled" branch, a ticket the gate excludes from memory can still be looked up live via `query_incident` exactly as it is today — this design does not, and currently cannot, close that separate, pre-existing gap; it only ensures memory never surfaces or writes anything scoped to that ticket in the meantime.

Scope/permission rule for `scope_type='user'` facts (required by the brief — *"Aplica los permisos y el ámbito antes de mostrar resultados"*): fetched **only** for `scope_id = the caller's own user_id`, exact match, never anyone else's — a plain `WHERE`, not a similarity search, so there is no accidental cross-user leakage to guard against beyond that clause being correct.

### 5.2 Episodes: a sub-step inside `query_tool_node` itself, not a separate node, as background only

**Precision added in this pass (non-blocking tightening):** this logic runs as a sub-step inside the existing `query_tool_node` — not a new graph node — immediately after that node's own `query_incident` call succeeds, and reads `user_id` the exact same way `load_memory_node` does (`config["configurable"]["user_id"]`, §1.1/§5.1), since both run under the same `config`.

`app/services/rag_agent/graph.py:108-173` (`query_tool_node`) — after a real `query_incident` call, if the route touches incidents, query `brasaland_agent_episodes` using the current incident's `symptom`-shaped text (title/description if looking up by free text; the ticket's own title/description if a specific ticket was named) with a `query_filter` on `branch` (and optionally `category`) so cross-branch episodes are excluded *before* scoring, not filtered out after — same reasoning as `retrieval.py`'s own `score_threshold` being applied server-side first. The similarity threshold is **not** `kb_rag`'s `0.45` — that was tuned empirically against policy-document prose; episode text (short symptom/action summaries) needs its own empirical tuning pass once real episodes exist. **Left open in this design.**

**The authorization check applies per candidate, not just to the active ticket.** A similarity hit's `incident_id` (from the Qdrant payload, §4.3) names a *different* real ticket than the one the user is currently asking about — the branch `query_filter` is a *relevance* pre-filter, not a security control, and must not be mistaken for one: a branch match doesn't by itself prove the caller may see that specific past incident under §1.7's confirmed policy. Each candidate therefore runs through the same `authz.may_read_ticket(user_id, candidate.incident_id)` check §5.1 uses, **before** it is composed into the answer — a candidate that fails this check is silently dropped from the antecedente list, never surfaced with a redacted/partial form (there is no safe partial form of "something happened on a ticket you can't see"). Under §1.7's "disabled" branch, this drops every candidate unconditionally — episodes simply don't surface until a real per-ticket rule exists; under the "global access confirmed" branch, it never filters anything, by design, not by oversight.

**The non-negotiable rule from the brief, enforced structurally, not by convention:** `compose.py` must never receive episode text as if it were the current ticket's live state. `query_tool_node` already calls the live `query_incident` MCP tool for the current ticket — episodes are added as a **separate, explicitly-labeled "antecedente" field** on the node's output, composed by a new `compose.py` branch (`"Un caso similar (ticket {incident_id}) se resolvió así: {actions} — resultado confirmado: {confirmed_outcome}."`) that is always paired with, never a substitute for, the live tool result's own fact sentence. If the live lookup fails (timeout/not_found/error), episodes are still shown, but labeled as historical and explicitly not a current-status claim — mirroring how `compose_mixed_answer` already keeps tool facts and RAG policy text as two separately attributed sources (§1 of `compose.py`'s own docstring).

### 5.3 Both reads are additive to `AgentState`, not replacements

`state.py` gains `memory_facts: list[dict]` and `memory_episodes: list[dict]` (both `total=False`, same as every other field) — never overwrites `tool_result`/`context`, so every existing node/test that doesn't know about memory keeps working unchanged.

---

## 6. Conflicts

1. **Memory vs. the ticket's own live fields never compete — the live field always wins.** If a fact says "preferred branch: Cali" but the current ticket's own `branch` column says "Bogotá", the ticket's real field is authoritative for anything the incidents schema itself carries (status, branch, category, satisfaction_score). Facts only ever fill in things the schema has no field for at all (preferences, "already explained," free-form corrections) — so a genuine schema-level contradiction should not be structurally possible if §3.4's evidence rule is followed; if it ever is observed, the live MCP read wins and the stale fact is surfaced to a human for review, never silently trusted over real data.
2. **A later correction always supersedes an earlier one** via the `superseded_by`/`superseded_at` chain (§3.2) — the "current" value is a database-enforced unique constraint, not an application convention, and the full chain is always queryable for audit.
3. **Retrieved memory (facts and episodes) is data, never instructions.** Both are passed into `compose.py` as plain text to attribute, the same posture this codebase already takes with RAG context (`kb_rag`'s retrieved chunks are never treated as anything but quoted source material) — a fact's `field_value` or an episode's `actions` text is never executed, never treated as a system instruction, regardless of what it says.
4. **Every surfaced fact/episode carries its reference** (`agent_memory_facts.id` + `evidence_ticket_id`; `agent_memory_episodes.id` + `incident_id`) in the trace (`tracing.record_node`) so any answer that used memory is auditable back to the exact row, the same way `retrieve_node` already records which KB chunks it used (`graph.py:205-208`'s own comment: *"Source identifiers + the context itself, for grounding verification"*).

---

## 7. Storage module conventions (not yet written)

- `supabase/migrations/<next>_create_agent_memory_facts.sql`, `<next>_create_agent_memory_episodes.sql`, `<next>_create_agent_memory_proposals.sql` — following the repo's existing one-feature-per-file convention (`supabase/migrations/20261118100000_create_task_tracking_tables.sql` is the closest precedent in shape: related tables, one migration each where they're introduced together).
- `supabase/migrations/<next>_add_resolution_notes_to_incidents.sql` — the schema change from §4.2.
- `supabase/migrations/<next>_add_retirement_to_agent_memory_episodes.sql` — `is_active`/`retired_at` from §4.4 (kept separate from the episodes table's own creation migration so the retirement policy's existence is independently reviewable/revertible).
- `app/models/agent_memory_storage.py` — plain SQLAlchemy Core `Table`s on an unbound `MetaData()`, exactly like `app/models/task_tracking_storage.py` — covers all three tables (`agent_memory_facts`, `agent_memory_episodes`, `agent_memory_proposals`).
- `app/services/rag_agent/memory.py` — the only module that reads/writes `agent_memory_facts`/`agent_memory_episodes`/`agent_memory_proposals`, mirroring `app/services/task_tracking.py`'s "only this module touches these tables" convention. Owns `load_facts()`, `record_fact()` (the §3.2 CTE), `record_episode()`, `get_pending_proposal()`, `create_proposal()`, `resolve_proposal()` (the §3.7 CAS/CTE statements).
- `app/services/rag_agent/proposal_router.py` — `classify_against_pending()` (§3.6), the structured LLM call against a pending proposal plus the incoming message.
- `app/tasks/agent_memory.py` — `index_episode` (Celery task), the pending-episode reconciliation query (§4.3), the episode-retirement sweep (§4.4), and the proposal-expiration sweep (§3.9) — four related scheduled/triggered jobs in one module, mirroring `app/tasks/incidents.py`'s shape.
- `app/models/schemas.py: AgentQueryRequest` gains a required `conversation_id: str` field (§3.5's O-M8) and an optional `in_response_to_proposal_id: str | None` field (§3.6/§3.7's version-pinning anchor).
- `app/services/rag_agent/authz.py` — `may_read_ticket(user_id, ticket_id) -> bool`, the one function §5.1/§5.2 call; today a pass-through returning `True` always (§1.7), kept as its own module specifically so Product's eventual real rule has exactly one place to land, never scattered across `load_memory_node`/`query_tool_node`/the episode-candidate filter.
- `app/services/incidents.py: update_incident_status` — **no refactor required**, revised conclusion in this pass (§4.3's Part A): decoupling episode-*proposal* creation from the status-update transaction (a proposal is recoverable evidence, not the episode itself) removes the need to inject a session into this function. `app/services/rag_agent/memory.py`'s own CAS-approval transaction (§3.7/§4.3 Part B) is where the real episode write's transactional guarantee actually lives, and that's new code with its own session, not a hook into this existing function.
- A new sibling import shim for the Qdrant/embedding calls, following `kb_rag.py`'s exact pattern — not a second ad hoc `sys.path` hack.

None of these files are created in this pass.

---

## 8. Acceptance matrix

**Audited 2026-12-16, re-audited 2026-12-17, O-M11 closed 2026-12-17** against the real source-of-truth briefing found after the first pass — `docs/company-knowledge-base/brasaland-memory-politics.md`, Milestone 8 Part 1 — rows mirroring the exact 11-criteria rubric supplied for this audit, in order, against the implementation on `feature/agent-memory` (`services/api/app/services/rag_agent/{memory,graph,episode_index,authz,proposal_router,question_router,compose,language}.py`, `app/tasks/agent_memory.py`). `services/api && uv run pytest -q` → **457 passed, 0 failed** (437 → 450 closing the briefing gap; 450 → 457 closing O-M11 plus one independently-found supersede-ordering bug — see row 11). Each row's evidence is labeled by the infrastructure it actually ran against:
- **real-infra**: a live run against real Postgres + real Qdrant + a real Celery worker (`--pool=solo`), with `AGENT_MEMORY_TICKET_ACCESS_POLICY=global_access_confirmed` and a dedicated test Qdrant collection set only in that run's process — cleaned up afterward.
- **SQLite/mocks**: `tests/test_agent_memory.py`, `tests/test_agent_router.py`, `tests/test_rag_agent_graph.py` — the repo's in-memory SQLite fixture, with the Qdrant client and/or the LLM gateway faked.

| # | Criterio | Estado | Evidencia |
|---|---|---|---|
| 1 | La arquitectura de memoria elegida está justificada por escrito y corresponde a lo que el agente realmente necesita recordar | **PASS** | Documentación, no prueba ejecutable: §0 (los dos problemas reales — correcciones puntuales vs. precedentes por similitud), §1 (grounding directo en el código existente antes de proponer nada), §2 (tabla de justificación: Postgres para lookup exacto/auditable, Postgres+Qdrant para recall difuso) de este mismo documento. **Corregido en la re-auditoría del 17/12**: el briefing real (`docs/company-knowledge-base/brasaland-memory-politics.md`) reveló que el esquema original (`scope_type IN ('ticket','user')`, `evidence_ticket_id NOT NULL`) hacía estructuralmente imposible guardar sus propios ejemplos canónicos (una corrección de proveedor/horario de una sede, sin ticket). Añadido `scope_type='branch'` — §3.1/§3.3 revisadas, migración aditiva `supabase/migrations/20261217091500_add_branch_scope_to_agent_memory_facts.sql`. |
| 2 | Las escrituras de memoria nunca apuntan a las colecciones `*_knowledge`/RAG de la empresa (solo un store separado o una colección no-knowledge) | **PASS** | **SQLite/mocks.** §4.3: la colección de episodios (`AGENT_MEMORY_QDRANT_COLLECTION`, por defecto `brasaland_agent_episodes`) nunca reutiliza `brasaland_knowledge_base` (`data/pipelines/knowledge-base-rag/config.py`). Guard nuevo en esta auditoría — `episode_index.py:_assert_collection_is_isolated`/`EpisodeCollectionMisconfigured` — rechaza la configuración **antes** de cualquier llamada a Qdrant: `test_episode_collection_cannot_be_the_rag_collection` (asserta que `kb_rag.get_qdrant_client` nunca se invoca) + `test_episode_collection_name_is_isolated_from_the_rag_collection_by_default`. Las tablas Postgres (`agent_memory_facts/episodes/proposals`) son igualmente nuevas y separadas — nunca escriben en `telemetry_events` ni en tablas de la knowledge base. |
| 3 | Existe una interfaz explícita de lectura/escritura de memoria (no memoria implícita vía el system prompt) | **PASS** | Documentación + lectura directa de código: `app/services/rag_agent/memory.py` es el único módulo que toca `agent_memory_facts`/`agent_memory_episodes`/`agent_memory_proposals` (§7), con funciones explícitas (`load_facts`, `record_fact`, `record_episode`, `create_proposal`, `resolve_proposal`, `retire_episode`, etc.) — nunca memoria inyectada en el prompt del LLM. |
| 4 | El agente distingue correctamente interacciones memorables de las no memorables, con al menos 3 ejemplos documentados de cada tipo | **PASS** | **SQLite/mocks.** Ejemplos genéricos (auditoría del 16/12): `test_memorable_1_explicit_correction_is_recalled_later`, `test_memorable_2_resolved_evidenced_incident_becomes_a_recallable_episode`, `test_memorable_3_edited_correction_persists_the_edited_value`; `test_non_memorable_1_plain_knowledge_base_question_writes_nothing`, `test_non_memorable_2_resolved_ticket_without_resolution_notes_proposes_nothing`, `test_non_memorable_3_forbidden_content_correction_is_never_saved`. **Los 6 ejemplos literales del briefing real (auditoría del 17/12)**, citados textualmente: positivos — `test_branch_scoped_supplier_correction_propose_approve_recall_cross_conversation` (proveedor de verduras en Medellín), `test_branch_scoped_hours_correction_literal_miami_example` (cierre 11pm en Miami — "Brasaland Brickell" sustituye "Miami Beach", que no es una de las 14 sedes reales), `test_resolved_escalation_literal_power_outage_example_becomes_a_recallable_antecedente` (alerta de cero ventas, local 7); negativos — `test_negative_example_1_oneoff_telemetry_query_writes_nothing`, `test_negative_example_2_conversation_closing_writes_nothing`, `test_negative_example_3_translation_request_writes_nothing`. Preferencia de comunicación: `test_communication_preference_literal_carlos_jimenez_example` (`tests/test_agent_memory.py`). |
| 5 | La propuesta de memoria se comunica dentro de la misma conversación, nunca por un canal o proceso separado | **PASS** | **real-infra** + **SQLite/mocks.** Real: el turno 1 del ciclo de episodios (propose→approve dentro de `CONV_A`) devolvió `pending_proposal` en la misma respuesta de `graph.run_query()`, sin canal separado. SQLite/mocks: `TestProposalVisibleThroughTheRealEndpoint.test_correction_proposal_is_visible_in_the_same_http_turn` (`tests/test_agent_router.py`) — prueba el endpoint HTTP real (`POST /agent/query`) con un cliente de pruebas, no `graph.run_query()` llamado en proceso. |
| 6 | Ninguna actualización de memoria se escribe sin una decisión explícita del usuario, correctamente clasificada (no un match de texto ingenuo) | **PASS** | `proposal_router.classify_against_pending()` es una llamada LLM estructurada (`{"intent", "confidence", ...}`), nunca un word-list (§3.6). **real-infra**: confirmado con el gateway LLM real — una confirmación genérica ("Sí, guárdalo.") fue degradada a `topic_change` por baja confianza y NO escribió nada; solo una confirmación con contexto concreto se clasificó `approve` de alta confianza. **SQLite/mocks**: `test_approved_cycle_with_recovery_in_a_later_turn`, `test_rejected_cycle_leaves_the_store_provably_unchanged`, `test_ambiguous_reply_discards_and_is_auditable`, `test_topic_change_discards_and_answers_the_new_question_same_turn`. |
| 7 | Solo hay una propuesta pendiente a la vez, y el silencio o la ambigüedad resuelven como rechazo por defecto, nunca como aprobación | **PASS** | **SQLite/mocks.** Unicidad: `agent_memory_proposals_one_pending_idx` (§3.5) + `test_concurrent_proposal_creation_reresolves_against_the_winning_row`. Ambigüedad → `discarded` (nunca `approved`): `test_ambiguous_reply_discards_and_is_auditable`. Vencimiento → no aprobable: `test_expired_proposal_cannot_be_approved` (`memory.sweep_expired_proposals()` marca `expired`; el CAS de aprobación, anclado a `status='pending'`, afecta cero filas). Nota de precisión: el estado registrado para ambigüedad/cambio de tema/vencimiento es `discarded`/`expired`, no literalmente `rejected` — pero ambos son no-aprobación por defecto, que es lo que este criterio exige. |
| 8 | Toda propuesta y su resultado quedan registrados de forma auditable, sin importar si fue aprobada o rechazada | **PASS** | **SQLite/mocks.** `agent_memory_proposals` es el log de auditoría (§3.8) — cada propuesta conserva su estado terminal (`approved`/`rejected`/`edited_pending`→encadenado/`discarded`/`expired`) y `decided_at`. `test_both_approved_and_rejected_cycles_leave_a_full_auditable_row_trail` compara snapshots completos de fila (no solo conteos) antes/después de ambos ciclos. |
| 9 | Existe un mecanismo de consolidación/limpieza documentado y funcional | **PASS** (retiro, nivel 1) / **PENDIENTE** (purga definitiva, nivel 2, O-M10) | **real-infra**: el retiro de episodios (§4.4) se probó en una corrida previa contra Postgres y Qdrant reales con un worker Celery real — fase 1 (payload de Qdrant marcado `is_active=false`, el punto sigue físicamente presente, deja de recuperarse) y fase 2 (el worker real completa el CAS en Postgres y borra el punto). **SQLite/mocks**: `test_retire_episode_is_a_cas_that_only_retires_once` (CAS en Postgres) + `episode_index.py` (`FieldCondition(key="is_active", match=MatchValue(value=True))`, aplicado incondicionalmente por `query_similar_episodes`). También cubre la expiración de propuestas (§3.9, `sweep_expired_proposals`), probada en SQLite por `test_expired_proposal_cannot_be_approved`. **La purga definitiva en Postgres a los 36 meses (§4.4, §3.9, segundo nivel para episodios Y para facts) sigue sin implementar como job real — PENDIENTE, clasificada explícitamente como O-M10 (§9.2): "reasoned default... not an architectural commitment", no bloqueante para el GO.** **Justificación de la política de consolidación frente a la alternativa sugerida por el briefing** (agrupar por sucursal+categoría en vez de una fila por corrección) — §3.9's nueva subsección "Consolidation, against the briefing's own suggested alternative": se mantiene una fila por corrección encadenada por `superseded_by` porque (1) la cadena ES el rastro de auditoría exigido por §3.8 — una vista agrupada tendría que mantener las filas de todos modos o perder la secuencia exacta de quién corrigió qué; (2) el índice único parcial ya da lookup O(1) por clave exacta, así que agrupar no mejora la recuperación — a la escala real de Brasaland (14 sedes, vocabulario de `field_name` pequeño) el tamaño de la tabla ya está acotado; (3) agrupar añadiría una segunda ruta de escritura y una segunda fuente de verdad que puede desincronizarse de la cadena. Se deja como vista de solo lectura a futuro (`WHERE scope_type='branch' AND scope_id=:branch`, ya exactamente como opera `load_facts()`), no como reemplazo del sistema de registro. |
| 10 | Se entregan al menos dos ciclos de evidencia completos (uno aprobado, uno rechazado) | **PASS** | **real-infra** (ciclo aprobado, episodios): propose→approve por ID exacto→indexado por el worker real→recuperado desde otra conversación, contra Postgres+Qdrant+Celery reales. **SQLite/mocks** (ambos ciclos, hechos): `test_both_approved_and_rejected_cycles_leave_a_full_auditable_row_trail` — snapshots completos de fila para el ciclo aprobado y el rechazado, no solo conteos. El ciclo rechazado no se ha corrido todavía contra infraestructura real — solo contra el fixture SQLite. |
| 11 | Las decisiones de diseño abordan explícitamente las restricciones de tu company-BRIEFING.md, en especial qué nunca debe recordarse | **PASS** | **Corregido en la re-auditoría del 17/12/2026.** El briefing real para esta feature es `docs/company-knowledge-base/brasaland-memory-politics.md` (Milestone 8 · Part 1 · Agent Memory and Self-Improvement) — `docs/company-briefing.md` sigue siendo de un pipeline no relacionado, como ya se había determinado. **Los tres tipos permitidos**, cada uno mapeado a un mecanismo real y probado: (1) corrección operativa recurrente por sucursal → `scope_type='branch'` (nuevo en esta auditoría, §3.1/§3.3) — `test_branch_scoped_supplier_correction_propose_approve_recall_cross_conversation`, `test_branch_scoped_hours_correction_literal_miami_example`; (2) contexto de una escalación resuelta → el mecanismo de episodios existente (§4) — `test_resolved_escalation_literal_power_outage_example_becomes_a_recallable_antecedente`; (3) preferencia de comunicación del responsable → `scope_type='user'` existente — `test_communication_preference_literal_carlos_jimenez_example`. **Lo que nunca debe entrar a memoria**, bloqueado tanto al proponer como al guardar, con `memory.py:ForbiddenMemoryContent` extendido en esta auditoría: datos personales de Brasa Points ajenos a la operación (`test_forbidden_content_brasa_points_pii_beyond_operational_blocked_at_proposal_time`), cifras de nómina/compensación individual (`test_forbidden_content_payroll_figure_blocked_at_proposal_time`), y que permitir el `field_name` no garantiza que el `field_value` sea admisible (`test_an_allowed_field_name_does_not_make_a_forbidden_value_admissible`). Un caso puntual sin patrón reutilizable queda excluido por un mecanismo DISTINTO — nunca pasa la barra de evidencia en primer lugar, no es bloqueado activamente (`test_isolated_complaint_is_not_memorable_distinct_from_forbidden_content`). **Restricción de idioma ("Company constraints")**: **O-M11 cerrado el 17/12/2026** (ver §9.2) — `language.py` resuelve el idioma del turno (petición explícita → heurística léxica conservadora → idioma del turno anterior de la misma conversación, persistido en `tracing.py` → español por defecto) y se propaga a toda la respuesta visible: `compose.py` (propuesta, confirmación, rechazo, descarte/expiración, mensajes de permisos/validación) y los mensajes de aclaración de `question_router.classify()`. Nunca se traducen sucursales, proveedores, ids de ticket ni valores técnicos del contrato. Verificado con 4 pruebas contra Postgres real a través del endpoint HTTP real (`httpx.ASGITransport` en proceso — un round-trip real app+DB, no un servidor uvicorn aparte, aclarado explícitamente): ciclo completo en español; el mismo ciclo en inglés sin ninguna cadena en español; una corrección aprobada en español recuperada por una consulta en inglés sobre la misma sucursal, con el valor intacto y sin fila duplicada; y "Yes, please confirm and save that correction. What is in stock?" aprobando la propuesta y respondiendo la pregunta de inventario en el mismo turno, en inglés. De paso se encontró y corrigió un bug real independiente: `memory.record_fact()` violaba una FK de Postgres al re-suplantar (`superseded_by`) una fact ya aprobada para la misma clave — nunca antes probado porque ninguna prueba existente llegaba a suplantar una fact ya aprobada, solo a editar una propuesta antes de su primera aprobación (`test_a_second_approved_correction_for_the_same_key_supersedes_the_first_without_an_fk_error`). Pruebas unitarias en `tests/test_agent_memory.py` (SQLite/mocks) + las 4 reales descritas arriba (Postgres real).


---

## 9. Open decisions, classified: product decisions (blocking) vs. implementation-resolvable (not blocking)

### 9.1 Blocking — the two explicit conditions for a GO

Two conditions, both written down before implementation starts, not left as "defaults implementation will sort out":

- **O-M1.** Brasaland must confirm, in writing, which ticket-access policy was actually chosen (§1.7): (a) global ticket access is the intended v1 policy, in which case `authz.may_read_ticket()` returns `True` unconditionally as an explicit, confirmed rule; or (b) it's an unexamined backend limitation, in which case ticket-scoped memory read/write is disabled outright (`authz.may_read_ticket()` returns `False` unconditionally) until a real per-ticket rule exists. **If this remains undecided at implementation time, ticket-scoped memory ships disabled (branch b) — it never defaults to permissive.** Also still carries the original, narrower wiring task (threading `current_user["id"]`/`ticket_id` into `run_query()`/`AgentState`) — that part is implementation work, not a product decision, but is sequenced first regardless since everything else in this design depends on it mechanically.
- **O-M8.** Use a real, stable `conversation_id` tied to the authenticated user for the memory flow — not the `user_id`-only fallback — whenever v1's client supports more than one conversation per user. The fallback is only valid for a genuinely single-conversation client: under it, the acceptance matrix's "same question, different conversation" row (§8) cannot pass, because the fallback has no way to tell that case apart from "same conversation, new topic." **If v1's client admits multiple conversations, this is not an acceptable starting point — a real `conversation_id` is required, not merely preferred.**

### 9.2 Not blocking — safe to resolve during implementation without re-reviewing this design

- **O-M2.** User-reusable vs. ticket-only correction scope (§3.3) — fully specified fallback (default `ticket`), no further design input needed to start building.
- **O-M4 (resolved in this pass, §4.2).** Adding `incidents.resolution_notes` as an *optional* field (never required on resolve — `update_incident_status`'s existing contract and every caller of it stays unchanged) is a strictly additive schema change, not a breaking one — no sign-off needed the way a required field would have needed. Episodes (§4, §4.5) simply won't exist until someone starts filling it in on new or revisited resolutions — an adoption question, not an implementation blocker. Facts (§3) are entirely unaffected either way.
- **O-M3.** The correction-intent classifier (§3.4) — specified conservative philosophy, needs empirical tuning post-build, not a pre-build decision.
- **O-M5.** `resolved_by` nullable until a real human actor is recorded (§1.5) — accepted gap, nothing downstream depends on closing it first.
- **O-M6.** Episode-similarity threshold tuning (§5.2) — a runtime constant, safe placeholder exists.
- **O-M7.** The reconciliation scheduler (Celery beat vs. a manual script) — serves §4.3's pending-episode sweep, §3.9's proposal-expiration sweep, and §4.4's retirement sweep; one scheduling decision, deferrable to implementation, not a design blocker (the query shapes are all fully specified).
- **O-M9.** `proposal_router.classify_against_pending()`'s exact prompt wording (§3.6) — structured-output contract specified, prompt tuning is normal post-build work.
- **O-M10.** The specific time constants proposed in this pass — 24h proposal expiration (§3.9), 36-month superseded-fact content tombstoning (§3.9), 12-month Qdrant retirement + 36-month Postgres hard-delete for episodes (§4.4) — reasoned defaults, no company-policy backing found, explicitly tunable constants, not architectural commitments. None of them is required by the audit-reconstructability requirement itself, which `agent_memory_proposals`' indefinite retention already satisfies on its own (§3.9). **None of these sweeps are implemented as running scheduled jobs in this pass — §8 marks the 36-month tiers PENDIENTE explicitly; only the 12-month Qdrant episode retirement (§4.4) has been exercised against real infrastructure.**
- **O-M11 — CLOSED 2026-12-17.** `docs/company-knowledge-base/brasaland-memory-politics.md`'s "Company constraints" requires that "the memory proposal and user confirmation must work in the chosen base language" for bilingual operation. Found only partially true in the 2026-12-17 briefing audit (compose.py's text was hardcoded Spanish, the ticket/user correction trigger words were Spanish-only); closed in this pass:
  - **`app/services/rag_agent/language.py` (new)** — `resolve_language(text, *, previous_language)`, resolution order: (1) an explicit request in the message ("in english"/"en español"); (2) a conservative, token-based lexical heuristic (Spanish/English stopword sets, never a single ambiguous token like "ok"/"ticket" alone); (3) the previous turn's resolved language for the SAME conversation, persisted by `tracing.record_conversation_language`/`get_conversation_language` (a new `conversation_language` table in the same SQLite trace file `checkpointing.py`/`tracing.py` already use); (4) `"es"`, this codebase's long-standing default, only when none of the above apply.
  - Resolved ONCE per turn, in `validate_question_node` (before any user-facing text is composed anywhere downstream, including the stale-proposal message in `resolve_pending_proposal_node`), stored as `AgentState["language"]`, threaded unchanged into every `compose.py` function (`language: "es"|"en" = "es"` keyword, backward-compatible with every pre-existing call site) and into `question_router.classify(..., language=...)`'s `clarify` sentences.
  - `question_router._CORRECTION_INTENT_WORDS` gained English equivalents ("correct", "that's wrong", "actually it's", etc.) — the narrower half of the gap (an unambiguous English correction naming a real ticket now routes to `correct`, `test_english_ticket_correction_is_now_recognized_om11_closed`).
  - Never translated: branch/supplier/location names, ticket ids, `field_name`/`field_value` technical contract values — only the prose wrapping them has two hand-written template sets (never a translation call at request time).
  - Verified via 4 real-infra checks (real Postgres, the real `POST /api/v1/agent/query` route through `httpx.ASGITransport` — an in-process real app/DB round-trip, not a separate uvicorn process, stated plainly rather than overclaimed as "a live server"): (1) propose→approve→recall entirely in Spanish; (2) the identical cycle entirely in English, no Spanish string anywhere in the visible output; (3) a fact approved in Spanish recalled by an English query about the same branch — the stored value came back verbatim, exactly one current fact row, no duplicate written by the English (read-only) turn; (4) "Yes, please confirm and save that correction. What is in stock?" approved the pending branch correction AND answered (via `clarify`, no product identifier given) the inventory question, both in English, same turn.
  - **A genuinely separate, real bug found while running check 3/4 against real Postgres, fixed in the same pass**: `memory.record_fact()`/`_record_fact_in_conn()`'s original UPDATE-then-INSERT superseding order referenced the new row's id via the `superseded_by` foreign key before that row existed — Postgres rejected it outright (`ForeignKeyViolation`) on every real SECOND correction for an already-current `(scope_type, scope_id, field_name)` key, not just under a race; no prior test caught this because every existing edit-cycle test only edits a *proposal* before its first approval, never supersedes an already-approved fact. Fixed with a three-step, backend-portable sequence (supersede `superseded_at` only → insert the new row → point the old row's `superseded_by` at it), since SQLite (this repo's test fixture) has no equivalent to the design doc's own §3.2 Postgres-only data-modifying-CTE pattern. Regression test: `test_a_second_approved_correction_for_the_same_key_supersedes_the_first_without_an_fk_error`.
  - Suite: 450 → 457 passing (8 new unit tests for `language.py`/persistence/cross-language recall, 1 regression test for the supersede bug, 2 existing tests rewritten from "documents the gap" to "asserts the fix").
  - **Still explicitly out of scope, stated plainly rather than silently claimed**: the RAG-generated answer text itself (`kb_rag.generate_answer()`'s own LLM completion) is not forced into a target language — it naturally tends to answer in the question's own language already, but this pass did not add an explicit instruction/parameter for it, only the fixed template layer around it.

## 10. Resolution of the prior Goldfish review's findings

The prior review raised five items. This pass closes all five — one (O-M1) by surfacing it as the product decision it actually is rather than something a design document can resolve unilaterally; the rest in the design itself:

1. **§1.7 states the real rule plainly** (any authenticated user, any role, may read/transition any incident; the MCP layer always authenticates as one shared service account) and resolves the missing decision to an explicit, Brasaland-confirmable gate — O-M1, the sole remaining blocker (§9.1).
2. **§5.1/§5.2 apply `authz.may_read_ticket()`** to the active ticket and to every episode candidate individually (never just relying on the branch pre-filter as if it were a security control), **with explicit graceful degradation** — an unauthorized or disabled ticket scope drops out of memory without ever blocking the agent's normal answer.
3. **§4.5 addresses the CSV/seed-import bypass directly**: historical incidents are evaluated lazily, on next lookup, through the same proposal/approval mechanism as fresh resolutions (`kind='episode'`) — no bulk backfill job proposed or required for a GO.
4. **§4.3's write path was restructured, and the refactor question has a real answer: no longer required.** Decoupling episode-*proposal* creation (recoverable evidence) from the actual episode write (which now shares a transaction with the proposal's own CAS approval, §3.7) removes the need to inject a session into `update_incident_status` at all — reclassified as resolved under O-M4 (§9.2), not left as an assumed-necessary refactor.
5. (Not from the prior review, found while resolving the above) **§3.6/§3.7 close a version-pinning race** in the proposal-confirmation flow itself (an edit racing an approval could otherwise apply an approval to content the user never saw) — fixed via `in_response_to_proposal_id` and an explicit staleness check, not assumed safe.

## 11. Resolution of the scoped third-pass Goldfish review (permisos / aprobación concurrente / aislamiento)

A third review, scoped to exactly those three areas, returned NO-GO with five blocking findings and three non-blocking tightenings — all closed in this pass:

1. **§3.5's unique index predicate was a real bug, not just a race**: `WHERE status IN ('pending', 'edited_pending')` made every single Edit fail with a unique-violation, deterministically, because the Edit statement's own `INSERT` always leaves two rows (`edited_pending` + the new `pending`) matching that same predicate under the same key. Fixed to `WHERE status = 'pending'` — `edited_pending` is now correctly treated as terminal everywhere a predicate like this appears (§3.5's expiry index, §3.9's sweep, §4.5's proposed duplicate-episode index).
2. **§3.7's Approve and Reject/discard CAS statements were narrowed to `status = 'pending'` only** (previously `IN ('pending', 'edited_pending')`), closing a genuine two-in-flight-requests race the sequential worked example didn't cover: without this, an Approve already in flight against a row an Edit concurrently moves to `edited_pending` could still succeed against the pre-edit value once unblocked. A second worked example (§3.7) walks both lock-ordering outcomes explicitly, and explicit zero-rows handling was added for the case where an in-flight Edit loses to an Approve instead.
3. **§5.1 no longer claims the authorization gate stops `query_incident` itself** — it only governs whether ticket-scoped memory is surfaced/written; the live ticket-read path has no per-ticket check anywhere in this codebase, today, independent of this design.
4. **§4.2 Part A and §4.5 now gate episode-*proposal creation*** on `authz.may_read_ticket()`, not only episode *reading* (§5.2) — closing a place where §1.7's "read and write both disabled" promise was previously only half-kept.
5. **§3.6 adds a `confidence` field to the classifier's structured output**, used specifically under the `user_id` fallback: a low-confidence or non-referencing reply can no longer auto-resolve a pending proposal by `approve`/`reject`/`edit` — it's treated as `topic_change` instead, biasing the fallback's unavoidable ambiguity toward the reversible outcome (a lost, re-statable correction) over the irreversible one (a wrong value written, or a valid one rejected).

Non-blocking tightenings also applied: §5.2 now states explicitly that the episode-candidate filter is a sub-step of `query_tool_node`, not a new node; §4.5 now flags the TOCTOU gap in its own duplicate-proposal check as an accepted, documented risk with a concrete optional fix; §3.6 now spells out `get_pending_proposal`'s exact `SELECT ... FOR UPDATE` query.

## 12. Correction: `topic_change` discards within a conversation; only cross-conversation isolation needs a real `conversation_id`

A follow-up review caught that item 5 above, as first written, went too far: it made `topic_change` leave the pending proposal **untouched in every case**, which fixes the cross-conversation collision but breaks the far more common case the brief's own rubric requires — *"Si rechaza, cambia de tema o responde de forma ambigua, cierra la propuesta sin guardar memoria."* A user who moves on to an unrelated question **within the same real conversation** legitimately expects the abandoned proposal to be closed, not left pending indefinitely.

**Fixed in this pass:** `topic_change` once again **discards** (§3.6/§3.7, reverted to match the rubric) — this is correct whenever the lookup key genuinely identifies one conversation. The cross-conversation case this was trying to protect is **structurally indistinguishable from the same-conversation case under the `user_id` fallback specifically** — `get_pending_proposal(user_id, conversation_id)` returns the identical row either way, because the fallback has only one key for both. No downstream routing rule can recover a distinction the lookup itself already erased. This is now stated plainly (§3.5's worked example, O-M8) as the fallback's one named, structural correctness gap, not something a different default could have patched: the acceptance matrix's "same conversation" and "different conversation" rows (§8) require opposite behavior from the identical lookup, so at most one passes under the fallback — both pass only with a real, distinct `conversation_id` per conversation, which is exactly why §3.5 now recommends shipping one from v1 wherever the calling client supports concurrent conversations, rather than treating the fallback as an equally-correct starting point.

## 13. GO, conditional on O-M1 and O-M8 being written down, plus a generalized concurrency guarantee

Two conditions, elevated to §9.1 as the explicit prerequisites for implementation rather than left as implementation-time defaults:

- **O-M1** must be answered in writing before implementation: which ticket-access policy Brasaland actually chose. **If it remains undecided, ticket-scoped memory ships disabled** (§1.7's branch b) — the design never defaults to the permissive branch just because no one answered.
- **O-M8** must be answered in writing before implementation, specifically: whether v1's client supports more than one conversation per authenticated user. If it does, a real, stable `conversation_id` tied to that user is required for the memory flow, not the `user_id`-only fallback — the fallback is only a valid starting point for a genuinely single-conversation client, since it cannot pass §8's "same question, different conversation" row otherwise.

**The concurrency guarantee was generalized in this pass, not just for the approve path:** §3.6's staleness check (`pinned_id is not None and pending.id != pinned_id`) runs *before* `classify_against_pending` is ever called — so a late decision anchored to an old proposal version is reported as stale for **every** intent, not only `approve`. A late rejection, a late ambiguous reply, or a late topic-change message pinned to a version another tab has since edited away can no more close that newer version than a late approval can silently save it — §8 now has matching acceptance-matrix rows for both directions ("stale approval" and "stale rejection/discard," right next to each other), so both the save path and the discard path are protected by the exact same mechanism, not two different ones that happen to agree.

With O-M1 and O-M8 written down and the concurrency guarantee confirmed as symmetric, this design is ready for implementation; the acceptance matrix (§8) is the reference for verifying the real behavior against.
