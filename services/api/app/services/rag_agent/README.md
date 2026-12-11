# RAG agent (`app/services/rag_agent/`)

A [LangGraph](https://github.com/langchain-ai/langgraph) agent built on
top of the standalone knowledge-base RAG pipeline at
[`data/pipelines/knowledge-base-rag/`](../../../../../data/pipelines/knowledge-base-rag/README.md)
**and** the two existing operational managers already in this repo: the
Incident Manager (`app/services/incidents.py`) and the Inventory Manager
(`app/routers/inventory.py`). It decides on its own, per question,
whether to use company documentation (RAG), a live ticket/stock lookup
(a tool), both, or to ask the user for missing information.

Exposed over HTTP as `POST /api/v1/agent/query` (and `GET
/api/v1/agent/traces/{run_id}` for inspecting a run afterward).

This package **reuses**, never duplicates:

- `retrieve()`/`generate_answer()` from the knowledge-base-rag pipeline
  (via `kb_rag.py` — see its module docstring for exactly how, and the
  one risk that import technique carries);
- `get_incident_by_id()`/`list_incidents()` from
  `app/services/incidents.py` (via `tools/incident_ticket.py`);
- `current_stock()`/`to_product_response()` from
  `app/routers/inventory.py` (made public there for this reason, via
  `tools/inventory.py`).

None of chunking, embedding, indexing, prompt assembly, incident
storage, or stock computation is re-implemented here.

## Graph

```
validate_question
    │
    ├─ blank/whitespace-only question ──────────────► END (outcome="validation_error")
    │
    └─ valid question
            │
            ▼
      classify_route  (question_router.py — deterministic, see "Routing")
            │
            ├─ route="clarify" ───────────────────────► END (outcome="clarification_needed")
            │
            ├─ route="rag" ──────────────────────────► retrieve
            │
            └─ route="tool" or "both" ───────────────► query_tool
                                                             │
                                   ┌─────────────────────────┤
                                   │                          │
                            route="tool"               route="both"
                                   │                          │
                                   ▼                          ▼
                       compose_tool_answer ──► END         retrieve
                                                                │
                                                 ┌──────────────┴──────────────┐
                                                 │                             │
                                          route="rag"                  route="both"
                                                 │                             │
                              ┌──────────────────┴───────┐                    ▼
                              │                           │         compose_mixed_answer ──► END
                     context above threshold      no context above threshold
                              │                           │
                              ▼                           ▼
                        generate ──► END            no_info ──► END
```

A **RAG** infrastructure failure (Qdrant unreachable, the embedding/
generation gateway down or returning garbage) is never turned into a
"no info"/partial answer — `retrieve_node`/`generate_node`/
`compose_mixed_answer_node` let `kb_rag.RetrievalServiceError`/
`GenerationServiceError` propagate out of `run_query()` as real
exceptions (unchanged from before this task), after being recorded in
the trace. `app/routers/agent.py` turns that into `502`.

A **tool** failure (timeout, service error, ticket/product not found,
access denied) is the opposite: it never raises — `query_tool_node`
always gets back an explicit, typed outcome (see "Tools" below), which
is what lets `compose_mixed_answer` answer the RAG-backed half of a
mixed question honestly even when the tool side failed.

## Routing

`question_router.classify()` (not an LLM call — see that module's
docstring for why) decides between:

| Route | When | Example |
| --- | --- | --- |
| `rag` | No ticket id, no inventory keyword | "¿Cuál es la política de alérgenos?" |
| `tool` | A ticket id (or a product id/SKU) is present, no policy language | "¿En qué estado está el ticket BRS-000123?" |
| `both` | A ticket id is present **and** the question also uses policy language | "El ticket BRS-000123, ¿cumple la política de resolución?" |
| `clarify` | Ticket/inventory language present but no id/filter to look up | "tengo un ticket abierto, ¿cuál es su estado?" → agent asks for the id |

The router extracts a ticket id in either real format this schema uses
— `BRS-XXXXXX` (CSV-seeded incidents, `seed_incidents.py`) or a plain
`uuid4` (incidents created through `POST /incidents`) — and, for
inventory, a numeric product id or a `SKU-...` token. Its "does this
also ask about policy" signal is intentionally coarse (see the module
docstring): a false negative just skips RAG when it wouldn't have found
anything anyway; a false positive just adds a RAG lookup that honestly
reports "no encontré información" — neither ever produces a wrong or
invented answer.

Whatever the router extracts is always run through a real pydantic
model (`TicketQueryArgs`/`InventoryQueryArgs`) **before** a tool ever
runs — an extraction that can't produce valid arguments degrades to
`clarify`, never a guessed tool call.

## Tools (`tools/`)

Both tools are **strictly read-only** — each only imports the specific
read functions it needs (never `create_*`/`update_*`), so there is no
write path to misuse even by a future bug in this package.

### `tools/incident_ticket.py` — ticket lookup

- **Backend:** the real Incident Manager, `app/services/incidents.py`
  (same code `GET /incidents`/`GET /incidents/{id}` call).
- **Transport:** in-process function call, not HTTP. The Incident
  Manager lives in this same `services/api` process — an HTTP round
  trip to itself would add a network hop and a second auth hand-off for
  no isolation benefit. (Contrast with `kb_rag.py`'s bridge to the
  *separate* `data/pipelines/knowledge-base-rag/` package, which really
  is a different, non-importable package — and even that one doesn't
  use HTTP; it imports the functions directly.)
- **Input contract** (`TicketQueryArgs`): `ticket_id`, or any of the
  real filters `GET /incidents` supports (`status`, `category`,
  `branch`, `origin`, `search`) — at least one is required; no invented
  field.
- **Output contract** (`TicketQueryResult`): `outcome` (`found` /
  `not_found` / `timeout` / `error` / `access_denied`), plus `ticket`
  (the real fields `IncidentResponse` exposes: `id`, `title`,
  `description`, `category`, `status`, `origin`, `branch`,
  `customer_id`, `satisfaction_score`, `reporter_id`, `incident_date`,
  `created_at`, `updated_at`) or `matches` for a filter search, and an
  `error_message` safe to show a user.
- **Authorization:** no filtering of its own — it runs with exactly the
  access `GET /incidents`/`GET /incidents/{id}` already grant any
  authenticated user (`app/core/deps.py:get_current_user`). This schema
  has **no per-ticket ownership or tenant check** today (confirmed by
  reading `app/models/incident_storage.py`'s own docstring:
  `customer_id`/`reporter_id` are free-text legacy codes, not foreign
  keys to `users`) — so there is no existing rule for this tool to
  elevate past. `ToolOutcome.ACCESS_DENIED` is kept in the result
  vocabulary for forward compatibility (e.g. if per-tenant filtering is
  ever added and raises `PermissionError`), but is **unreachable
  today** — stated here rather than faked with a rule that doesn't
  exist, per this task's own instruction not to invent access rules.

### `tools/inventory.py` — stock lookup (optional extension)

This repo does have a real Inventory Manager
(`app/routers/inventory.py`, `app/models/menu_item.py`), so this
optional tool exists.

- **Backend/transport:** same reasoning as the ticket tool — in-process,
  reusing `current_stock()`/`to_product_response()` (made public in
  `app/routers/inventory.py` for this reuse, logic unchanged) rather
  than re-deriving the stock formula.
- **Input contract** (`InventoryQueryArgs`): `product_id`, or any of
  `sku`/`name`/`category`/`country`/`city`.
- **Output contract** (`InventoryQueryResult`): same `outcome`
  vocabulary as the ticket tool, plus `product` (the real
  `MenuItemResponse` fields, including the computed `current_stock`) or
  `matches`.
- **Authorization:** same reasoning — `GET /inventory/products` only
  requires `require_any_user`; no per-location restriction exists on
  reads today, and this tool never calls the staff-only write endpoints.

Never mixed: there is no single contract or call site that can return
both a ticket and a product — `query_tool_node` dispatches to exactly
one of the two per run, chosen by the router.

## Timeout and fallback

`AGENT_TOOL_TIMEOUT_SECONDS` (default **5** seconds, `tools/contracts.py`)
bounds every tool call — both tools go through the same
`run_with_timeout()` helper, since both are equally cheap, equally local
SQL reads against this process's own database.

**Honesty about what a timeout actually does** (read `tools/contracts.py`'s
module docstring for the full reasoning): the blocking SQLAlchemy call
runs on a worker thread; `future.result(timeout=...)` stops *this*
thread from waiting any longer, but **cannot cancel** the worker thread —
Python has no API to forcibly kill a running thread. A genuinely hung
(not just slow) backend leaks one worker thread per timed-out call. The
executor is a bounded pool (8 workers) specifically so repeated timeouts
degrade to "no tool calls can run" rather than unbounded growth — a real
limitation, not hidden. There are **zero retries** — a single attempt
per call, by design, so a hung backend can never make the graph wait
indefinitely.

Fallback routes, all distinct and inspectable in the trace/outcome:

| Situation | `ToolOutcome` | Final `outcome` (tool-only route) |
| --- | --- | --- |
| Timeout | `timeout` | `tool_timeout` |
| Service/infrastructure error | `error` | `tool_error` |
| Ticket/product doesn't exist | `not_found` | `tool_not_found` |
| Access denied (unreachable today — see "Tools") | `access_denied` | `tool_access_denied` |
| Missing ticket id/filters | *(never reaches the tool)* | `clarification_needed` |

The response always **says what actually happened** — a timeout is
never reported as "ticket not found", and a service error is never
silently converted into "no relevant information" (see
`compose.py`'s `_TOOL_FAILURE_SENTENCES`).

## Mixing sources (`route="both"`)

`compose_mixed_answer()` (`compose.py`) builds the final answer from two
**explicitly labeled** parts — "Según el sistema de tickets: ..." /
"Según la base de conocimiento: ..." — never by feeding the tool's
structured result into `kb_rag.generate_answer()` disguised as
retrieved `context`. If one source fails:

- the tool failed, RAG succeeded → the policy half is answered, the
  ticket half states the real failure (not found/timeout/error);
- RAG found nothing above threshold, the tool succeeded → the ticket
  half is answered, the policy half honestly says the knowledge base
  doesn't cover it;
- a genuine **RAG infrastructure failure** (not "no results" — Qdrant/
  generation actually broken) still raises out of `run_query()`,
  exactly as it always has for the `rag`-only route — this task's
  "degrade gracefully" instruction is about a normal, non-raising tool
  outcome, not about silently absorbing an infra failure RAG has never
  silently absorbed.

The ticket's state is never inferred from generic policy text, and no
policy is ever invented from ticket data.

## State

Minimal, no conversation history (`state.py`):

```python
class AgentState(TypedDict, total=False):
    question: str
    validation_error: str | None
    route: Literal["rag", "tool", "both", "clarify"]
    tool_name: str | None          # "incident_ticket" | "inventory"
    tool_args: dict | None         # validated TicketQueryArgs/InventoryQueryArgs
    context: list[dict]            # retrieve()'s output
    tool_result: dict | None       # JSON-safe ToolOutcome + ticket/product/matches
    answer: str | None
    outcome: Outcome               # see state.py for the full Literal
    error: str | None
```

## Required configuration

Nothing new beyond what the knowledge-base-rag pipeline already needs
(`QDRANT_URL`, `LLM_GATEWAY_BASE_URL`, `LLM_GATEWAY_API_KEY`,
`RAG_EMBEDDING_MODEL`, `RAG_GENERATION_MODEL`, etc. — see that
pipeline's README) plus the Incident/Inventory Managers' own
`DATABASE_URL` (`services/api/.env` — a *separate* file from the
repo-root `.env` the RAG pipeline reads).

Optional overrides (sensible defaults otherwise):

| Variable | Meaning | Default |
| --- | --- | --- |
| `AGENT_CHECKPOINT_DB_PATH` | LangGraph checkpoint SQLite file | `data/process/rag-agent/checkpoints.sqlite` |
| `AGENT_TRACE_DB_PATH` | Run-trace SQLite file | `data/process/rag-agent/traces.sqlite` |
| `AGENT_TOOL_TIMEOUT_SECONDS` | Timeout for every tool call | `5` |

## How to run

Qdrant must be up and the knowledge base indexed (see the pipeline's own
README: `docker compose up -d qdrant` from the repo root, then `setup()`
from `data/pipelines/knowledge-base-rag/`), and the Incident/Inventory
Managers' database must be reachable for `tool`/`both` questions.

**Start the API** (from `services/api/`):

```bash
.venv/bin/uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

**Example questions:**

```bash
# RAG only
curl -X POST http://localhost:8000/api/v1/agent/query \
  -H "Authorization: Bearer <your JWT>" -H "Content-Type: application/json" \
  -d '{"question": "¿Cuántos puntos necesito para canjear Brasa Points?"}'
# {"run_id": "...", "answer": "...", "outcome": "answered"}

# Tool only
curl -X POST http://localhost:8000/api/v1/agent/query \
  -H "Authorization: Bearer <your JWT>" -H "Content-Type: application/json" \
  -d '{"question": "¿En qué estado está el ticket BRS-000123?"}'
# {"run_id": "...", "answer": "Según el sistema de tickets, ...", "outcome": "answered"}

# Mixed (tool + RAG)
curl -X POST http://localhost:8000/api/v1/agent/query \
  -H "Authorization: Bearer <your JWT>" -H "Content-Type: application/json" \
  -d '{"question": "El ticket BRS-000123, ¿cumple la política de resolución?"}'
# {"run_id": "...", "answer": "Según el sistema de tickets: ...\n\nSegún la base de conocimiento: ...", "outcome": "answered" | "answered_partial"}

# Clarification
curl -X POST http://localhost:8000/api/v1/agent/query \
  -H "Authorization: Bearer <your JWT>" -H "Content-Type: application/json" \
  -d '{"question": "tengo un ticket, ¿cuál es su estado?"}'
# {"run_id": "...", "answer": "Para consultar tu ticket necesito su identificador...", "outcome": "clarification_needed"}
```

**Call it directly from Python:**

```python
from app.services.rag_agent.graph import run_query

result = run_query("¿En qué estado está el ticket BRS-000123?")
result.run_id, result.answer, result.outcome
```

## Checkpointing

Unchanged by this task: every node transition is checkpointed to
`AGENT_CHECKPOINT_DB_PATH`, one LangGraph `thread_id` per run, so
concurrent requests never share state.

```python
from app.services.rag_agent.checkpointing import get_checkpointer
get_checkpointer().get_tuple({"configurable": {"thread_id": "<run_id>"}})
```

## Tracing

Every run — including a failed one — is persisted to
`AGENT_TRACE_DB_PATH` (`tracing.py`): the question, every node's
start/end time and output (now including, for `query_tool`, the tool
name, its validated arguments, and its outcome — see `graph.py`'s
`query_tool_node`), every routing decision, retrieved sources, the final
answer, and any error.

```python
from app.services.rag_agent.tracing import get_trace
get_trace("<run_id>")
```

or `GET /api/v1/agent/traces/{run_id}` (staff-only).

## Evaluations

- **Unit tests** — fully mocked/real-SQLite-round-trip, no network:

  ```bash
  services/api/.venv/bin/python -m pytest \
    services/api/tests/test_rag_agent_graph.py \
    services/api/tests/test_agent_router.py \
    services/api/tests/test_inventory_tool.py -q
  ```

  Covers (among the original RAG-only cases, all still passing): tool-only
  routing with no RAG call, ticket-not-found, the mixed route, mixed-route
  graceful degradation when the tool fails, clarification when no id is
  given, tool timeout without hanging, tool service error without leaking
  internal detail, invalid tool arguments never reaching the tool, and the
  ticket/inventory tools never writing a row.

- **Existing RAG pipeline regression tests** (unchanged):

  ```bash
  data/pipelines/knowledge-base-rag/.venv/bin/python -m pytest data/pipelines/knowledge-base-rag/tests/ -q
  ```

- **Capture real evaluation traces:**

  ```bash
  services/api/.venv/bin/python tests/pipelines/capture_rag_agent_traces.py
  ```

  Writes `tests/pipelines/fixtures/rag_agent_traces/{supported_question,unsupported_question,empty_question,tool_question,mixed_question}.json`.
  The RAG-only scenarios always hit live Qdrant + the LLM gateway. The
  two ticket scenarios try the real app database first and only fall
  back to a local SQLite file (seeded through the real `create_incident()`)
  if it's unreachable — every fixture records which happened as
  `integration_mode: "production"` or `"local_sqlite_fallback"`. See
  that script's own module docstring, and "Known limitations" below.

- **Run the offline evaluations** against those frozen traces (no
  network, no model, no database calls):

  ```bash
  services/api/.venv/bin/python -m pytest tests/pipelines/test_rag_agent_evaluations.py -q
  ```

## Known limitations

- **Single-writer SQLite** for the checkpoint and trace stores — not for
  multiple API replicas writing concurrently.
- **No LangSmith configured** — tracing is this package's own SQLite
  store.
- **No resume exercised in practice** — the checkpointer is wired, but
  nothing here interrupts a run mid-graph today.
- **A tool timeout leaks its worker thread** — see "Timeout and
  fallback" above; the bounded pool is the mitigation, not a fix.
- **Production Supabase was briefly unreachable while this extension was
  being built** (the project was paused; `tenant/user ... not found`
  from the pooler). It has since been restored, and
  `tool_question`/`mixed_question` were re-captured against it —
  `integration_mode: "production"` in both fixtures confirms this. The
  local-SQLite-fallback path in `capture_rag_agent_traces.py` is kept
  (and still covered by its own test) for the next time the production
  database is genuinely unreachable, so a capture attempt never just
  fails outright.
- **Import-order environment hazard, found and fixed while wiring this
  up:** `graph.py` imports `kb_rag` (which `load_dotenv()`s the
  repo-root `.env`) before it imports the ticket/inventory tools (which
  pull in `app.core.config`, which `load_dotenv()`s `services/api/.env`).
  `python-dotenv` never overrides an already-set environment variable,
  so whichever of those two files happens to load first "wins" for any
  key both define — here, `DATABASE_URL` (the repo-root `.env` carries
  an unrelated docker-test placeholder value for it). The real API
  process never hits this (`app.main` imports `app.core.config` long
  before anything touches `kb_rag`), but a standalone script entering
  through `graph.py` first — exactly what
  `capture_rag_agent_traces.py` does — could. Fixed there by explicitly
  importing `app.core.config` before `app.services.rag_agent.graph`;
  see that script's own comment for the full reasoning. Worth knowing
  about if a future standalone entry point hits the same symptom
  (`OperationalError: could not translate host name "test-postgres"`).
- **No resolution-deadline/SLA policy document exists** in
  `docs/company-knowledge-base/` today, and `IncidentFields` has no due-
  date field — so a question like "does this ticket breach our SLA?"
  (this task's own illustrative example) cannot be answered from real
  data in this repo. The `mixed_question` fixture instead asks a
  question the schema can actually attempt (ticket status + a general
  "resolution policy" lookup), and honestly reports `answered_partial`
  with "no encontré información" for the policy half, since that
  document genuinely doesn't exist yet.
