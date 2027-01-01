# RFP Approval & Completion — Milestone 9, Part 3

Source of truth: `docs/brasaland-BRIEFING-arbitraje.es.md` (the same briefing
Parts 1/2 implement), especially §2.3 (entities/statuses), §6
(entregables), and §7 (arbitration triggers/fixed arbiters). This design
builds directly on Part 2's handoff (`docs/designs/rfp-response-generation.md`)
and never re-reads the original PDF or re-derives Part 1/2's own data.

## 1. Architecture

Two small LangGraph (`langgraph==1.2.25`) graphs live in
`data/pipelines/rfp_approval_completion/`:

- **`department_graph.py`** — one graph PER DEPARTMENT. `await_decision`
  calls `interrupt()` with the section's draft+evaluation; `apply_decision`
  applies the resumed decision (`approve`/`reject` → terminal; `request_changes`
  → regenerates the section via Part 2's own `generator.py`/`evaluators.py`,
  fed the reviewer's notes as feedback, up to `MAX_REQUEST_CHANGES_ITERATIONS`,
  then loops back to `await_decision`).
- **`ceo_graph.py`** — one graph for the CEO gate (§6/§7 `ceo-threshold`):
  `await_decision` → `apply_decision` (`approve`/`reject`, no retry loop —
  the briefing names no `request_changes` option for the CEO).
- **`arbitration.py`** — three pure, deterministic trigger checks (§7),
  never an LLM call, mirroring Part 2's `rules.py` philosophy.
- **`final_document.py`** — deterministic synthesis (no LLM), mirroring
  Part 1's `synthesizer.py`.
- **`checkpointer.py`** — a persistent SQLite checkpointer
  (`langgraph-checkpoint-sqlite`, already a dependency), same choice and
  the same documented single-writer/multi-replica limitation as the only
  existing LangGraph precedent in this repo,
  `services/api/app/services/rag_agent/checkpointing.py`. A server-backed
  (Postgres) checkpointer was considered and deliberately NOT used: it
  would be the only such dependency in the repo, and the default
  local/test `DATABASE_URL` is SQLite, not Postgres
  (`services/api/app/core/config.py`) — a Postgres-only checkpointer
  wouldn't work in dev/CI.

**`thread_id` derivation (criterion 10)**: `pipeline.department_thread_id(
ticket_id, department_id) = f"{ticket_id}:{department_id}"`,
`pipeline.ceo_thread_id(ticket_id) = f"{ticket_id}:ceo"` — always computed
server-side, never accepted from a caller. Each department gets its own
checkpoint thread (criterion 2: interrupting one never touches another's;
verified directly against this repo's installed langgraph version before
writing any code — see `tests/pipelines/test_rfp_approval_completion.py`).

**Service layer** (`services/api/app/services/rfp_approval_completion.py`)
owns five new tables (`rfp_section_approvals`, `rfp_ceo_approvals`,
`rfp_arbitration_events`, `rfp_final_documents`, `rfp_node_traces`) and is
the ONLY caller of the pipeline's `pipeline.py` from the API/Celery side —
same split Part 2 already has between its orchestrator and its own
service module. The LangGraph checkpointer is Part 3's own INTERNAL resume
mechanism; the API never reads it directly — the five SQL tables above are
the API-visible source of truth.

**Router** (`services/api/app/routers/rfp_intake.py`, extended, same file
as Parts 1/2 under the same `/rfp-intake` prefix):

```
POST /rfp-intake/tickets/{id}/approval/start            enqueue Part 3
GET  /rfp-intake/tickets/{id}/approval                   poll status
POST /rfp-intake/tickets/{id}/approval/{dept}/resume     criterion 4: the resume entry point
POST /rfp-intake/tickets/{id}/approval/ceo/resume
GET  /rfp-intake/tickets/{id}/final-document
```

The `resume` endpoints are the one deliberate exception to "router only
validates+enqueues": criterion 5's permission/staleness/budget checks run
SYNCHRONOUSLY in the router (cheap, DB-only —
`rfp_approval_completion.validate_decision_preconditions`), so an invalid
decision gets an immediate 4xx. The actual mutation (which may call an LLM
for `request_changes`) still goes through a Celery task
(`app/tasks/rfp_approval_completion.py`), which re-validates defensively
right before mutating.

**Backoffice** (`uis/backoffice/components/RfpApprovalPanel/`): one
self-contained component, embedded in the existing `/rfp-intake` ticket
card, that polls Part 2's drafting status and Part 3's approval status,
and renders each department's draft/evaluation, approval badge, decision
form (approve/reject/request_changes + approver name + notes), CEO gate,
open arbitration events, and the final document once `done`.

## 2. Status mapping (deliberate rename — read this before touching Part 2's contract)

| Briefing status | DB value | API status (Part 2, original) | API status (as of this Part) |
| --- | --- | --- | --- |
| `esperando_aprobación` | `esperando_aprobación` | `awaiting_approval` | **`waiting_for_approval`** |
| `terminado` | `terminado` | *(did not exist)* | **`done`** |

`esperando_aprobación`'s API alias was renamed from Part 2's own, already
shipped `awaiting_approval` to `waiting_for_approval` — a breaking change
to PR #21's contract, made at the explicit, literal request of the
acceptance criteria this Part implements (criterion 12 names this exact
string). Every reference was updated in the same pass: `app/services/
rfp_intake.py`'s `API_STATUS_BY_DB_STATUS`, every `Literal[...]` in
`app/models/schemas.py`, the router's status checks, and
`services/api/tests/test_rfp_response_generation.py`'s mapping test. Not
hidden — flagged here and in the acceptance table.

## 3. Idempotency

- **Department/CEO decisions**: `_cas_update_section_approval`/the CEO
  equivalent are real compare-and-swap UPDATEs anchored to the exact
  `current_attempt_number`/`approval_status` the caller last saw,
  `rowcount`-checked. Zero rows affected → `StaleDecisionError` (criterion
  5's "una decisión obsoleta no debe afectar al borrador vigente") — same
  pattern `docs/designs/agent-memory.md` §3.7 already established, reused
  rather than reinvented.
- **Starting a department's thread twice**: `pipeline.start_department_approval`
  checks `get_state()` before ever calling `.invoke()` with a fresh seed —
  an already-started (let alone already-approved) department is returned
  as-is, never re-seeded (criterion 2).
- **Final document** (criterion 11): `rfp_final_documents.ticket_id` is a
  PRIMARY KEY; `finalize_ticket_once` is a single `INSERT ... ON CONFLICT
  DO NOTHING`, and only the caller whose insert actually affected a row
  flips the ticket to `terminado`. This guarantee is the database's, not
  any Python-level lock — true under real concurrent Postgres connections
  in production.

## 4. Simplifications / known limitations (stated explicitly)

- **No real per-person identity system.** `services/api/app/models/user.py`
  only has `admin`/`manager`/`user` roles — no department binding exists
  anywhere else in this app. Criterion 5's "permiso del revisor" is
  enforced by matching the caller-declared `approver` string against the
  fixed roster from the briefing's §2.1/§6 (`RESPONSIBLE_NAME_BY_DEPARTMENT`,
  `CEO_NAME` in `config.py`), gated behind the existing `require_any_user`
  authentication dependency — not a real identity/authorization system.
- **`cost-vs-feasibility`'s numeric extraction is best-effort.**
  `arbitration._extract_amount_per_unit` reads a "$X por evento/cubierto"
  figure from LLM-authored free text via regex — it does not reconcile
  COP vs. USD, multiple figures, or words-as-numbers. See its docstring
  (same honesty convention as Part 2's `rules.py` competitor-name
  placeholder). `setup-sla-breach` and `ceo-threshold` have no such
  limitation — they read structured facts (Part 2's own compliance
  violations; Part 1's own `budget_range` metadata) directly.
- **An arbitration trigger cannot retroactively reopen an already-`aprobado`
  department thread.** `Command(resume=...)` only targets a thread still
  paused at an interrupt. If a conflict is detected only AFTER the
  implicated department's human already approved, the event is still
  recorded (`status=open`) and blocks finalization, but resolving it
  requires a human to act via `resume_department_decision` (reject),
  not an automatic re-open. Documented in
  `run_arbitration_and_maybe_finalize`'s own docstring.
- **No real end-to-end infra run for this Part** (unlike Parts 1/2, which
  had a live Postgres/Celery/LLM-gateway smoke test available in that
  session) — see §6 below for exactly what was and wasn't exercised.

## 5. Acceptance evidence

See the 12-row table returned alongside this document for the full
criterion-by-criterion evidence, commands, and PASS/FAIL/PENDIENTE
verdicts.

## 6. What was verified, and how

- **LangGraph mechanics** (interrupt isolation, checkpoint restart
  recovery, resume, thread_id derivation): directly exercised against the
  real installed `langgraph` package (no mocks) — real SQLite files on
  disk, real separate Python-process-style checkpointer resets between
  calls to simulate a restart. See `tests/pipelines/test_rfp_approval_completion.py`.
- **Persistence/CAS/concurrency-safety** (permission, staleness, budget,
  arbitration forcing, once-only final document under racing threads):
  real DDL/CRUD against SQLite via the `sql_engine` fixture (same
  convention as every other `services/api` test), LLM calls mocked at the
  `generator`/`evaluators` boundary exactly like Part 2's own tests. See
  `services/api/tests/test_rfp_approval_completion.py`.
- **Backoffice UI**: `tsc --noEmit` (clean) and a full `next build` (clean,
  every new route registered: `/approval`, `/approval/{department}/resume`,
  `/approval/ceo/resume`, `/final-document`). This is a STATIC/compile-time
  check, NOT a live browser click-through — no Postgres/Redis/Celery
  instance was available in this pass to run the real backend and submit
  an actual approve/reject/request_changes decision through the rendered
  page. Flagged honestly, not claimed as observed.
- **Router/HTTP layer**: not unit-tested directly, by the SAME convention
  Parts 1/2 already established (no FastAPI `TestClient` tests exist for
  `rfp_intake.py` at all — only service-layer tests). Verified by code
  reading, not execution.

## 7bis. Full-lifecycle E2E (criteria 13/14/15)

`services/api/tests/test_rfp_e2e_full_lifecycle.py` — the SAME
`ticket_id` through Part 1 → Part 2 → Part 3, using every part's real
pipeline/service entry points (never a shortcut fixture), LLM calls
mocked only at the `llm_client.call_structured` boundary. Two scenarios:

1. `test_full_lifecycle_same_ticket_id_through_all_three_parts` — the
   straightforward path (both sections pass Part 2's own evaluator,
   `operaciones` needing one internal retry there).
2. `test_full_lifecycle_needs_human_review_then_part3_request_changes_then_approve`
   — the adversarial path: `operaciones` exhausts Part 2's OWN retry
   budget (genuinely reaches `needs_human_review`), then Part 3's
   arbitration node auto-corrects it per §7's `setup-sla-breach`
   resolution rule, and a human approves the corrected section.

**Reproduce:**

```bash
cd services/api
uv run --extra test pytest tests/test_rfp_e2e_full_lifecycle.py -v
```

**Bug found and fixed by this E2E (criterion 15):** the second scenario's
first run FAILED an assertion that exposed a real inconsistency in
`run_arbitration_and_maybe_finalize` — an arbitration event recorded and
auto-resolved (regeneration forced, violation fixed) WITHIN THE SAME
call stayed `status=open` for one extra call, because the "is this
trigger still firing" check was computed from the pre-forcing snapshot
and the newly-created event, instead of being re-read fresh after the
forcing loop ran. This could have blocked `finalize_ticket_once` from
ever running in a ticket where arbitration's own fix was the last thing
needed. Fixed by re-fetching department snapshots and re-running
`detect_triggers` AFTER the forcing loop, and re-fetching
`get_open_arbitration_events` immediately before resolving (see the
`services/api/app/services/rfp_approval_completion.py` comment at the
fix site). Both E2E scenarios pass after the fix; the full regression
suite (see §7) was re-run afterward with no other change needed.

## 7ter. Approvers, arbitration triggers, and FinalDocument format — source citations

Per the user's instruction, every one of these traces to
`docs/brasaland-BRIEFING-arbitraje.es.md` specifically (NOT
`docs/company-briefing.md`, which is an unrelated weekly
cost/waste-reporting pipeline briefing with no RFP content at all —
checked directly, zero hits for "rfp"/"aprobad"/"arbitra"/"final" in that
file):

- **Department approvers**: §2.1's table (`RESPONSIBLE_NAME_BY_DEPARTMENT`
  in `config.py`) — Camila Ospina (marketing), Felipe Guerrero
  (operaciones), Lucía Fernández (procurement), Jake Morrison (training).
- **CEO approver + threshold**: §6 ("si el valor anual estimado supera
  50.000 USD/año, Mariana Restrepo (CEO) también debe aprobar") and §5's
  restriction list (same 50,000 USD figure).
- **Arbitration triggers + fixed arbiters**: §7's table, verbatim —
  `cost-vs-feasibility` (Camila Ospina), `setup-sla-breach` (Felipe
  Guerrero), `ceo-threshold` (Mariana Restrepo).
- **FinalDocument format**: §2.3 ("`FinalDocument`: `ticket_id`,
  `sections`, `total_estimated_value`, `generated_at`") — matched exactly
  by `final_document.py`'s `FinalDocument` dataclass and
  `rfp_final_documents`'s columns.

None of these are missing from the briefing — no PENDIENTE flag applies
to "a definition is missing" for criteria 8/13-15. The only genuinely
open limitations remain the ones already in §4 (best-effort
`cost-vs-feasibility` numeric extraction; no real per-person identity
system).

## 7quater. Test counts after the E2E pass (independently re-run)

- `services/api` (full suite): 498 passed + 8 pre-existing, unrelated
  Qdrant failures (unchanged baseline) — +2 from the new E2E file.
- `tests/pipelines/` (full directory): unchanged at 74 passed (the E2E
  work added no new pipeline-level tests, only `services/api`-level
  ones, since `rfp_approval_completion`'s own pipeline package needed no
  further changes — the fix was in the SERVICE layer).

## 7. Test counts (independently re-run)

- `tests/pipelines/` (full directory): 74 passed (53 before this pass +
  21 new — `tests/pipelines/test_rfp_approval_completion.py`).
- `services/api` (full suite): 496 passed + 8 pre-existing, unrelated
  Qdrant-connectivity failures (same 8 as Parts 1/2's own baseline,
  confirmed present before this Part's changes too — not a regression).
  +13 new tests in `services/api/tests/test_rfp_approval_completion.py`.
- Backoffice: `tsc --noEmit` clean; `next build` clean (54 routes, 0
  errors).
