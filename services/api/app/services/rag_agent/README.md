# RAG agent (`app/services/rag_agent/`)

A [LangGraph](https://github.com/langchain-ai/langgraph) agent built directly
on top of the standalone knowledge-base RAG pipeline at
[`data/pipelines/knowledge-base-rag/`](../../../../../data/pipelines/knowledge-base-rag/README.md).
Exposed over HTTP as `POST /api/v1/agent/query` (and `GET
/api/v1/agent/traces/{run_id}` for inspecting a run afterward).

This package **reuses** that pipeline's `retrieve()` and
`generate_answer()` directly (via `kb_rag.py` — see its module docstring
for exactly how, and the one risk that import technique carries). It
does not re-implement chunking, embedding, indexing, retrieval filtering,
or prompt assembly — all of that still lives, and is still tested, in
the pipeline itself.

## Graph

```
validate_question
    │
    ├─ blank/whitespace-only question ──────────────► END (outcome="validation_error")
    │
    └─ valid question
            │
            ▼
         retrieve  (kb_rag.retrieve() — exactly once)
            │
            ├─ no chunk above the score threshold ──► no_info ──► END (outcome="no_context")
            │
            └─ relevant context found
                    │
                    ▼
                 generate  (kb_rag.generate_answer()) ──► END (outcome="answered")
```

A retrieval or generation **infrastructure failure** (Qdrant unreachable,
the embedding/generation gateway down or returning garbage) is never
turned into `no_info` — it's raised out of `run_query()` as
`kb_rag.RetrievalServiceError`/`GenerationServiceError`, after being
recorded in the run's trace. `app/routers/agent.py` turns that into
`502`, never a misleading "I don't have that information."

## State

Minimal, no conversation history (`state.py`):

```python
class AgentState(TypedDict, total=False):
    question: str
    validation_error: str | None
    context: list[dict]       # retrieve()'s output
    answer: str | None
    outcome: Literal["validation_error", "no_context", "answered"]
```

## Required configuration

Nothing new is required beyond what the knowledge-base-rag pipeline
itself already needs — `kb_rag.py` calls straight into that pipeline's
own `config.py`, which reads `QDRANT_URL`, `LLM_GATEWAY_BASE_URL`,
`LLM_GATEWAY_API_KEY`, `RAG_EMBEDDING_MODEL`, `RAG_GENERATION_MODEL`,
etc. from the repo-root `.env` (see that pipeline's README for the full
table). This package has no `Settings` fields of its own.

Two optional environment variables override where this package's own
runtime state is written (sensible defaults otherwise — see "Known
limitations" below for why these are plain SQLite files, not the main
app database):

| Variable | Meaning | Default |
| --- | --- | --- |
| `AGENT_CHECKPOINT_DB_PATH` | LangGraph checkpoint SQLite file | `data/process/rag-agent/checkpoints.sqlite` |
| `AGENT_TRACE_DB_PATH` | Run-trace SQLite file | `data/process/rag-agent/traces.sqlite` |

## How to run

Qdrant must be up and the knowledge base indexed (see the pipeline's own
README: `docker compose up -d qdrant` from the repo root, then `setup()`
from `data/pipelines/knowledge-base-rag/`).

**Start the API** (from `services/api/`):

```bash
.venv/bin/uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

**Call the endpoint:**

```bash
curl -X POST http://localhost:8000/api/v1/agent/query \
  -H "Authorization: Bearer <your JWT>" \
  -H "Content-Type: application/json" \
  -d '{"question": "¿Cuántos puntos necesito para canjear Brasa Points?"}'
# {"run_id": "...", "answer": "...", "outcome": "answered"}
```

**Call it directly from Python** (e.g. from a future LangGraph project
that wants the graph itself, not the HTTP layer):

```python
from app.services.rag_agent.graph import run_query

result = run_query("¿Cuántos puntos necesito para canjear Brasa Points?")
result.run_id    # str — also the LangGraph thread_id
result.answer    # str
result.outcome   # "answered" | "no_context" | validation short-circuit has answer=None
```

## Checkpointing

Every node transition is checkpointed to `AGENT_CHECKPOINT_DB_PATH`
(`checkpointing.py`), one LangGraph `thread_id` per run (`run_id`), so
concurrent requests never share checkpoint state.

**Inspect a thread's saved state after a restart:**

```python
from app.services.rag_agent.checkpointing import get_checkpointer

tuple_ = get_checkpointer().get_tuple({"configurable": {"thread_id": "<run_id>"}})
tuple_.checkpoint["channel_values"]   # the state as of its last checkpoint
```

**Resuming** means invoking the compiled graph again with the same
`thread_id` and no new input — LangGraph continues an interrupted run
from its last checkpoint. Re-invoking a `thread_id` that already reached
`END` does **not** replay it; LangGraph returns its final state as-is.
Nothing in this graph currently interrupts a run mid-flight (no
`interrupt_before`/`interrupt_after`), so the resume path exists because
the checkpointer is configured, but isn't exercised by normal operation
today.

## Tracing

Every run — including a failed one — is persisted to
`AGENT_TRACE_DB_PATH` (`tracing.py`): the question, every node's
start/end time and (trimmed) output, every routing decision, the
retrieved sources (for grounding verification), the final answer, and
any error. No credentials are ever recorded.

**Retrieve a trace by run ID:**

```python
from app.services.rag_agent.tracing import get_trace
get_trace("<run_id>")
```

or `GET /api/v1/agent/traces/{run_id}` (staff-only — a trace exposes
retrieved knowledge-base chunks and prompt context, more internal detail
than the plain answer).

## Evaluations

- **Unit tests** (`services/api/tests/test_rag_agent_graph.py`,
  `test_agent_router.py`) — fully mocked, no network:

  ```bash
  services/api/.venv/bin/python -m pytest services/api/tests/test_rag_agent_graph.py services/api/tests/test_agent_router.py -q
  ```

- **Existing RAG pipeline regression tests** (unchanged by this agent):

  ```bash
  data/pipelines/knowledge-base-rag/.venv/bin/python -m pytest data/pipelines/knowledge-base-rag/tests/ -q
  ```

- **Capture real evaluation traces** against live Qdrant + the LLM
  gateway (refresh this whenever the corpus, prompt, or threshold
  changes):

  ```bash
  services/api/.venv/bin/python tests/pipelines/capture_rag_agent_traces.py
  ```

  Writes `tests/pipelines/fixtures/rag_agent_traces/{supported_question,unsupported_question,empty_question}.json`
  — real captured traces, committed to the repo.

- **Run the offline evaluations** against those frozen traces (no
  network, no model calls):

  ```bash
  services/api/.venv/bin/python -m pytest tests/pipelines/test_rag_agent_evaluations.py -q
  ```

  Covers: retrieval-before-generation ordering, retrieval called exactly
  once, the expected supporting source document, the answer containing
  an independently-specified real fact (not just "an answer exists"),
  the no-context path never reaching the generation node, the honest
  fallback wording, and the empty-question path running neither
  retrieval nor generation.

## Known limitations

- **Single-writer SQLite** for both the checkpoint and trace stores —
  fine for local dev and one API process; a horizontally-scaled
  multi-replica deployment would need a server-backed checkpointer (e.g.
  Postgres) instead. Not implemented here.
- **No LangSmith.** This environment has no `LANGCHAIN_API_KEY`/
  `LANGSMITH_API_KEY` configured, so tracing is this package's own
  SQLite store rather than LangSmith. If LangSmith credentials are added
  later, `LANGCHAIN_TRACING_V2=true` + `LANGCHAIN_API_KEY` would trace
  through it automatically (LangGraph/LangChain's standard behavior) —
  this module's own tracing would then be redundant, not required.
- **No resume is exercised in practice** — see "Checkpointing" above;
  the mechanism is wired and testable, but nothing here currently
  interrupts a run mid-graph.
