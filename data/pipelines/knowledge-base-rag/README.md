# `knowledge-base-rag`

RAG (retrieval-augmented generation) pipeline over Brasaland's internal
knowledge base — `docs/company-knowledge-base/` — indexed into a Qdrant
collection (`brasaland_knowledge_base`) and served through three
independently reusable functions: `retrieve()`, `generate_answer()`, and
the thin orchestrator `query()`. Built for both a direct `query()` caller
and a later LangGraph agent that needs retrieval and generation as
separate steps.

The corpus mixes customer-facing documents (loyalty program, allergens)
and internal operations documents (waste protocol, supplier ordering),
in English and Spanish — matching Brasaland's bilingual Colombia/Florida
scope (see root `CONTEXT.md`).

## Layout

| File | Role |
| --- | --- |
| `config.py` | Reads all configuration from the repo-root `.env` (Qdrant URL/collection, LLM gateway URL/key, model names, retrieval defaults, chunking budgets). Never makes a network call at import time. |
| `chunking.py` | Parses `.md`/`.txt` documents into semantic chunks — see "Chunking strategy" below. |
| `embeddings.py` | `embed(text) -> list[float]` — the one function both indexing and retrieval call, against the 4Geeks LLM gateway. |
| `indexing.py` | `setup()` — idempotent indexing into Qdrant. See "Idempotency strategy" below. |
| `retrieval.py` | `retrieve(query, *, k, min_score) -> list[dict]` — top-k search, independent of generation. |
| `generation.py` | `generate_answer(question, context) -> str` — prompt assembly + the chat-completion call. |
| `pipeline.py` | `query(question) -> str` — thin orchestrator: `retrieve()` then `generate_answer()`, nothing else. |
| `tests/` | 44 tests — chunking boundaries, shared embedding config, idempotency/reconciliation, retrieval filtering/ordering, honest empty-context behavior, `query()` calling `retrieve()` exactly once. All mocked (no network/Qdrant dependency); `tests/fakes.py` has the in-memory fake Qdrant client. |

## Required configuration

All read from the repo-root `.env` (copy `.env.example` → `.env` at the
repo root first, same file `docker-compose.yml` and `services/api` use).

| Variable | Meaning | Default |
| --- | --- | --- |
| `QDRANT_URL` | Qdrant REST endpoint | `http://localhost:6333` |
| `RAG_QDRANT_COLLECTION` | Collection this pipeline owns exclusively | `brasaland_knowledge_base` |
| `LLM_GATEWAY_BASE_URL` | 4Geeks LLM gateway base URL (OpenAI-compatible) | **required, no default** |
| `LLM_GATEWAY_API_KEY` | 4Geeks LLM gateway API key | **required, no default** |
| `RAG_EMBEDDING_MODEL` | Embedding model ID | `madrid-spain/openrouter/perplexity/pplx-embed-v1-0.6b` |
| `RAG_EMBEDDING_DIM` | Must match the embedding model's real output size | `1024` |
| `RAG_GENERATION_MODEL` | Chat/completion model ID (never the embedding model) | `madrid-spain/openrouter/openai/gpt-6-luna` |
| `RAG_KB_DIR` | Corpus directory | `docs/company-knowledge-base/` |
| `RAG_COMPANY_NAME` | Used in the system prompt and the "no info" fallback | `Brasaland` |
| `RAG_PRIMARY_LANGUAGE` | Language `generate_answer()` writes in | `es` |
| `RAG_RETRIEVAL_TOP_K` | Default `k` for `retrieve()`/`query()` | `5` |
| `RAG_RETRIEVAL_MIN_SCORE` | Default similarity floor — see "Retrieval threshold" below | `0.45` |
| `RAG_MAX_CHUNK_CHARS` | Chunk size budget (characters, not tokens) | `700` |
| `RAG_MAX_CONTEXT_CHARS` | Assembled-context budget passed to the generation model | `6000` |

`LLM_GATEWAY_BASE_URL`/`LLM_GATEWAY_API_KEY` have no default on purpose —
`embed()`/`generate_answer()` raise `RuntimeError` naming exactly which
variable is missing rather than silently calling a guessed URL.

## How to run

From this folder, using its own `uv`-managed virtualenv (dependencies are
isolated from `services/api`'s — this pipeline only needs `qdrant-client`,
`httpx`, `python-dotenv`):

```bash
cd data/pipelines/knowledge-base-rag
uv sync                       # creates .venv/, installs dependencies
```

Qdrant must be running (`docker compose up -d qdrant` from the repo
root — see root `docker-compose.yml`).

**Index the corpus:**

```python
import _pathsetup  # sibling-import shim — folder name has hyphens
from indexing import setup

report = setup()
print(report)  # SetupReport(documents_processed=4, chunks_indexed=18, ...)
```

**Ask a question:**

```python
import _pathsetup
from pipeline import query

print(query("¿Cuántos puntos necesito para canjear Brasa Points?"))
```

**Rebuild the collection explicitly** (only path that wipes it — never
happens implicitly, and only ever touches `RAG_QDRANT_COLLECTION`, never
any other collection in the same Qdrant instance):

```python
from indexing import setup
setup(rebuild=True)
```

`setup()` without `rebuild=True` raises `CollectionMismatchError` instead
of touching anything if an existing collection's vector size/distance
doesn't match what this pipeline expects — the message tells you to call
`setup(rebuild=True)` yourself.

**Run the tests:**

```bash
.venv/bin/python -m pytest tests/ -q   # 44 passed, no network/Qdrant required
```

## Chunking strategy

A document is split into blocks on blank lines — a block is never split
apart unless it is itself oversized, so a bullet list stays together with
its lead-in line (e.g. "Program tiers:\n- Bronze...\n- Silver..." has no
blank line between the label and the list, so it's already one block).

Each block gets a `section` label: the nearest Markdown heading, or an
informal "label:" line that's immediately followed by a list item (a line
that merely *wraps* at a colon, with no list after it, is correctly not
treated as a heading — see `tests/test_chunking.py::test_pseudo_heading_requires_a_following_list`).
Unlabeled blocks inherit the nearest preceding label, falling back to the
document's H1 title.

A block under `RAG_MAX_CHUNK_CHARS` becomes one chunk. An oversized block
is split at sentence boundaries — never truncated, and
`was_split_oversized=True` is reported, not silent (a single sentence
longer than the budget falls back to word-boundary splitting, same
flag). None of the 4 real documents currently trigger this path; it's
exercised by a synthetic fixture in `tests/test_chunking.py`.

Every chunk's stored `text` is prefixed with `"<document title> — <section>"`
so it reads as a standalone unit even outside this pipeline (e.g. handed
to a future LangGraph agent) — the heading words also become part of
what gets embedded, which helps retrieval for heading-shaped queries.

## Idempotency strategy

Deterministic point IDs (`uuid5` of `collection:source_document:chunk_index`)
**plus reconciliation**, not a clear-and-reload:

- Re-running `setup()` with an unchanged corpus re-upserts the same IDs —
  no duplicates.
- If a document shrinks (fewer chunks than before), `setup()` diffs the
  new chunk-ID set against whatever IDs already exist for that
  `source_document` in Qdrant and deletes the leftover ones.
- If a document is removed from `docs/company-knowledge-base/` entirely,
  `setup()` diffs the set of `source_document` values present in the
  collection against the current corpus filenames and deletes every
  point for a filename that's gone.
- Every query/delete is scoped to `RAG_QDRANT_COLLECTION` by construction
  — `setup()` never touches any other collection.

This was chosen over clear-and-reload because the corpus is re-read from
disk on every call anyway (no separate change-tracking state needed), and
a partial failure only affects the documents already processed in that
run, not the whole collection.

## Retrieval threshold behavior

The collection uses **COSINE** distance, so Qdrant's `score` is a
similarity — higher is better, not a distance — and "below `min_score`"
means "less similar than this value." (A distance-based metric like
Euclidean would invert this; `retrieve()`'s docstring states this
assumption explicitly rather than leaving it implicit.)

`retrieve()` asks Qdrant to filter server-side via `score_threshold`, and
then re-filters client-side as its own explicit contract (`tests/test_retrieval.py::test_retrieve_filters_out_hits_below_min_score`)
— not just trusting the server did it.

## Payload fields

Every indexed point's payload: `source_document`, `section`, `company`,
`language`, `chunk_index`, `text` (the full, standalone chunk body used
to assemble prompts).

## Real end-to-end check (already run)

With the real `docker compose up -d qdrant` and real 4Geeks gateway
credentials in `.env`, this was actually executed (not simulated):

1. `setup()` on the real 4 documents → `SetupReport(documents_processed=4, chunks_indexed=18, stale_points_removed=0)`.
2. A supported question ("¿Cuántos puntos necesito acumular en Brasa
   Points antes de poder canjearlos?") → correct answer ("al menos 15
   puntos, en incrementos de 5"), sourced from `"Brasa Points" Loyalty
   Program — Program tiers`, top retrieval score 0.646.
3. An unsupported question ("¿Cuál es la política de vacaciones para
   empleados de Brasaland?") → `retrieve()` returned 0 chunks at the
   0.45 default (top score was only 0.446, driven by shared domain
   vocabulary, not real relevance) → `generate_answer()` returned the
   honest fallback **without calling the generation model**.
4. `RAG_RETRIEVAL_MIN_SCORE` was swept (0.30/0.40/0.45/0.50) against both
   questions to pick 0.45: at 0.30-0.40 the unsupported question still
   let 1-4 off-topic chunks through; 0.45 cleanly separated them (5
   survivors vs. 0) without losing any of the supported question's 5.
5. Re-running `setup()` with no source changes: point count stayed at 18
   before and after (asserted in the same script that ran this check) —
   confirmed idempotent.

## Known limitations / nothing currently blocked

- The corpus is intentionally small (4 documents, 18 chunks) — real-world
  retrieval quality at larger scale is untested.
- `RAG_RETRIEVAL_MIN_SCORE=0.45` was tuned against exactly these 4
  documents and 2 example questions; a larger/different corpus should
  re-run the same sweep rather than assume this value still separates
  signal from noise.
- No integration check is blocked — both Qdrant and the 4Geeks gateway
  were reachable and used for real during this session.
