# RFP Intake — Milestone 9, Part 1

Source of truth: `docs/brasaland-BRIEFING-arbitraje.es.md` ("BRIEFING —
Brasaland: Hito 9, Flujos de Trabajo Agénticos (Partes 1, 2 y 3)"). This
document covers Part 1 only — classification, metadata extraction,
per-department analysis, and the handoff to Sales. Parts 2 (draft
generation/evaluation) and 3 (approvals/arbitration) are out of scope
here and are not implemented by this pass.

## 1. Architecture

```
PDF upload (uis/backoffice/app/rfp-intake)
  -> POST /api/v1/rfp-intake/tickets (app/routers/rfp_intake.py)
       - validates, saves PDF under data/raw/rfp_intake/<ticket_id>/
       - creates the Ticket row (status=analizando) in Postgres
       - enqueues app.tasks.rfp_intake.process_rfp_intake (Celery)
       - returns 202 immediately
  -> Celery task (app/tasks/rfp_intake.py)
       -> data/pipelines/rfp_intake/pipeline.run_intake(pdf_path)
            1. converter.pdf_to_markdown()      (MarkItDown)
            2. classifier.classify()             (LLM agent #1)
            3. [if rejected: stop here]
            4. metadata.extract_metadata()       (LLM agent #2)
               metadata.compute_readability_and_size() (deterministic)
            5. orchestrator.resolve_departments() + run_departments()
               -> workers.run_department_worker() per department (LLM agent #3..N)
            6. synthesizer.synthesize()           (deterministic merge)
       -> task persists via app.services.rfp_intake (Postgres)
  -> GET /api/v1/rfp-intake/tickets/{id} polled by the UI
```

`data/pipelines/rfp_intake/` has NO database access of its own — every
function in it is pure (given Markdown/metadata in, structured data out),
so the classifier/workers/synthesizer are unit-testable with a mocked
`llm_client.call_structured` and zero database (see
`tests/pipelines/test_rfp_intake_classifier.py`). All persistence lives
in `app/services/rfp_intake.py`, called only from the Celery task — the
router never touches agent logic or the database directly beyond
creating/reading the ticket row.

## 2. Status mapping

| Briefing status (§2.3) | DB value (`rfp_tickets.status`) | API status (`GET` response) |
|---|---|---|
| analizando | `analizando` | `analyzing` |
| descartado | `descartado` | `discarded` |
| analisis_completo | `analisis_completo` | `intake_complete` |
| *(not in the briefing)* | `failed` | `failed` |

`failed` is this implementation's answer to "define cómo se detectan y
recuperan los fallos de encolado o procesamiento" (user's message, §2):
any uncaught exception in the Celery task (LLM gateway failure,
unreadable PDF, etc.) marks the ticket `failed` and records a dead-letter
row via the existing `app.services.task_tracking` module — `discarded`
is reserved EXCLUSIVELY for an actual classifier rejection, so a ticket
can never be ambiguous between "the agent rejected this RFP" and
"something crashed." A ticket can never be stuck in `analyzing` forever
without a trace: `process_rfp_intake`'s `try/except` wraps the entire
pipeline call.

## 3. Idempotency (retries never duplicate data)

- `rfp_department_sections` has a unique index on `(ticket_id,
  department_id)`; `upsert_department_section()` uses `ON CONFLICT ...
  DO UPDATE`, so a retried worker call overwrites the same row.
- `rfp_handoffs.ticket_id` is itself the primary key; `
  save_handoff_and_complete()` also uses `ON CONFLICT ... DO UPDATE`.
- `app/tasks/rfp_intake.py`'s task re-runs the WHOLE pipeline on retry
  rather than trying to resume mid-way — safe by construction because
  every persistence step downstream is an idempotent upsert, not an
  insert that could create a duplicate.

## 4. Simplifications / known limitations (stated explicitly, not hidden)

- **No per-department chunk retrieval.** Each department worker receives
  the FULL converted Markdown (plus shared metadata), not a
  department-specific extract via a retrieval step. The worker's own
  system prompt instructs it to extract only what's relevant to its
  area. This is simpler than a real extractive-retrieval pipeline and
  works well in practice for RFP-length documents (a few hundred to a
  few thousand words), but would need revisiting for much longer
  documents.
- **No `GET /rfp-intake/tickets` listing endpoint.** Part 1 only exposes
  per-ticket status (`GET /rfp-intake/tickets/{id}`), matching exactly
  what the user's brief asked for ("la UI consulta su estado"). The
  `uis/backoffice` page therefore only shows tickets uploaded in the
  current browser session (component state) — a page refresh loses the
  in-progress list. Adding a listing endpoint is a natural, additive Part
  1 follow-up, not implemented here since it wasn't requested.
- **py-readability-metrics requires ≥100 words.** `brasaland-request-3.pdf`
  (the invalid RFP, ~70 words) — and any sufficiently short real
  document — cannot be scored; `flesch_kincaid_grade`/`_score` are `NULL`
  and `readability_unavailable_reason` explains why. This is the real
  library's own documented constraint (`ReadabilityException: "100 words
  required."`), not a bug.
- **Idempotency retry — now closed, see §7's updated row 17.** A
  controlled test (not "upload the same PDF twice", which creates two
  tickets and proves nothing about retry-safety) now calls the
  persistence layer's upsert functions twice for the same `ticket_id`
  and asserts no duplicate row survives.
- **The "UI real" upload was exercised through the real HTTP endpoint**
  (`POST /api/v1/rfp-intake/tickets`), in-process via
  `httpx.ASGITransport` (`scripts/rfp_intake_smoke_test.py`) — the SAME
  distinction already documented for every other "real endpoint" check
  in this repo (see `tests/test_agent_router.py`'s module docstring):
  this is the real FastAPI route and real Postgres/Celery/LLM gateway,
  but not a separately-running `uvicorn` process reached through a
  browser. The `uis/backoffice/app/rfp-intake/` page itself was built,
  type-checked (`npx tsc --noEmit`, 0 errors) and wired to the real
  proxy routes, but clicking through it in an actual browser was not
  performed in this pass (no browser automation was available) — marked
  PENDIENTE below.

## 5. Acceptance evidence

| # | Criterion (user's message) | Status | Evidence |
|---|---|---|---|
| 1 | Nuevo branch `feature/rfp-intake` desde `main`, dependencias con `uv add` | PASS | Branch created from `main`; `markitdown[pdf]` and `py-readability-metrics` added via `uv add` in `services/api/pyproject.toml`/`uv.lock` (done in a prior turn of this session, confirmed still present). |
| 2 | Router extiende `services/`, delega en `data/pipelines/rfp_intake/` | PASS | `app/routers/rfp_intake.py` (HTTP/DB/enqueue only) → `app/tasks/rfp_intake.py` (Celery) → `data/pipelines/rfp_intake/pipeline.py` (all agent logic). No agent logic in the router — verified by reading the router: it never imports `data/pipelines/rfp_intake` directly. |
| 3 | Reutiliza worker/persistencia del repo | PASS | Same Celery app (`app.celery_app`, task added to its `include` list) and same `Session(engine)`/SQLAlchemy Core pattern as `app/services/task_tracking.py`/`app/services/rag_agent/memory.py`. Dead-letter recording reuses `app.services.task_tracking.record_dead_letter`. |
| 4 | Ticket/metadata/DepartmentSection en Postgres (SQLModel/capa existente) | PASS | `app/models/rfp_intake_storage.py` (plain SQLAlchemy Core Tables, migration-owned, same convention as `agent_memory_storage.py`); `supabase/migrations/20261222090000_create_rfp_intake_tables.sql` — **applied to the real Supabase DB** (confirmed via a direct `SELECT 1` + migration execution against `DATABASE_URL`). |
| 5 | Scripts de reproceso/smoke test en `scripts/` | PASS | `scripts/rfp_intake_reprocess.py` (re-enqueue by ticket_id), `scripts/rfp_intake_smoke_test.py` (full real-infra E2E check, see below). |
| 6 | UI de carga en `uis/backoffice`, crea ticket, guarda bajo `data/raw/` | PASS (upload+status UI), PENDIENTE (manual browser click-through) | `uis/backoffice/app/rfp-intake/page.tsx` + `loading.tsx`, proxy routes `app/api/proxy/rfp-intake/{,[id]}/route.ts`, `lib/rfp-intake-api.ts`/`rfp-intake.ts`. PDF saved at `data/raw/rfp_intake/<ticket_id>/<safe_filename>` (path traversal defended via `_safe_filename()` in the router). `npx tsc --noEmit` → 0 errors; existing jest suite still 150/150 passing. Manual browser interaction not performed (no browser automation available in this environment) — the real upload path WAS exercised through the real HTTP endpoint (see #10). |
| 7 | 202 inmediato con status analyzing, antes de ejecutar el pipeline | PASS | `upload_rfp()` creates the ticket row and calls `process_rfp_intake.apply_async(...)` (never `.apply()`/inline execution) before returning `202 RfpTicketSubmissionResponse(status="analyzing")`. Confirmed in the smoke test: `initial status=analyzing` printed immediately after the POST, before any terminal status was reached. |
| 8 | Detección de fallos de encolado/procesamiento; `discarded` solo para rechazo del clasificador | PASS | `upload_rfp()` catches an `apply_async` publish failure → 503, never silently enqueues. `process_rfp_intake`'s top-level `try/except` marks `failed` + records a dead-letter row for ANY other exception; `mark_discarded()` is only ever called from the classifier-rejection branch in the task — grep-verified: it's the only caller. |
| 9 | PDF → Markdown vía MarkItDown antes de cualquier agente | PASS | `converter.pdf_to_markdown()` (MarkItDown) is the first call in `pipeline.run_intake()`; `classifier.classify()` receives only the resulting Markdown string, never the PDF. |
| 10 | Clasificador acepta RFP formal/informal, rechaza sin alcance | PASS (real LLM + real sample PDFs) | `scripts/rfp_intake_smoke_test.py` run against the real LLM gateway + real Postgres + a real Celery worker (`--pool=solo`) + the real HTTP route (in-process via `httpx.ASGITransport`): `brasaland-request-1.pdf` → `intake_complete`, `document_style=formal`; `brasaland-request-2.pdf` → `intake_complete`, `document_style=informal`; `brasaland-request-3.pdf` → `discarded`. All three verified DIRECTLY against Postgres (not just the HTTP response) — see §6 below for the exact run output. |
| 11 | Extracción de metadata + legibilidad/tamaño para RFPs aceptadas | PASS | `metadata.extract_metadata()` (LLM) + `metadata.compute_readability_and_size()` (deterministic, `py-readability-metrics`). Real output for request 1: `client_name='Sunset Bay Resorts, LLC'`, `budget_range='$60,000–$75,000 USD...'`, `deadline='September 2, 2026'`, `flesch_kincaid_grade=12.0`; request 2: `client_name='Andes Tech Solutions'`, `missing_figures=['presupuesto']`, `flesch_kincaid_grade=14.0`. |
| 12 | Orchestrator decide departamentos aplicables, no asume los 4 | PASS | `orchestrator.resolve_departments()` — unit-tested (`test_orchestrator_always_includes_marketing_and_deduplicates`, `test_orchestrator_rejects_unknown_department_ids`) AND real: request 1 (formal, co-branding + new menu item) → all 4 departments including `training`; request 2 (informal, standard menu) → 3 departments, `training` correctly excluded. |
| 13 | Workers producen `key_aspects`, distinguen datos citados de preguntas pendientes, nunca inventan cifras | PASS | `workers.run_department_worker()`. Real output: request 1's `operaciones` worker correctly asked "¿Qué volumen de servicio... se espera atender?" as an OPEN QUESTION (the document never states a headcount) instead of inventing one. Unit test `test_missing_figure_is_reported_as_an_open_question_never_invented` asserts no fabricated figure (e.g. "220") leaks into `key_aspects` for a worker that was never given that number. |
| 14 | Synthesizer consolida resumen + preguntas por departamento/interlocutor | PASS | `synthesizer.synthesize()` — deterministic merge (no LLM call, to avoid a second model softening/dropping a department's open question — see its module docstring). Real output for both accepted tickets reproduced in §6. |
| 15 | Handoff persistido con `ticket_id` + payload estructurado; Parte 2 no debe reconvertir/releer el PDF | PASS | `rfp_handoffs` table stores `departments_involved`, `summary`, and `open_questions_by_department` as the full structured payload, keyed by `ticket_id`. Part 2 (not implemented here) would read this table + `rfp_department_sections` + `rfp_tickets`' metadata columns — never the original PDF or a re-run of MarkItDown. |
| 16 | `intake_complete` marcado solo cuando el handoff está disponible | PASS | `save_handoff_and_complete()` writes the handoff row and flips the ticket's status to `analisis_completo` in the SAME transaction (one `Session`/`begin()`-scoped set of statements) — a crash between the two is impossible by construction, not just by convention. |
| 17 | Reintento del mismo ticket no duplica secciones/handoff | PASS | Controlled test added: `services/api/tests/test_rfp_intake.py` calls `upsert_department_section()`/`save_handoff_and_complete()` TWICE for the SAME `ticket_id` (simulating a retried worker/task, not a second upload) and asserts exactly one row survives with the second call's content, and that the ticket stays `analisis_completo`. A third test explicitly confirms the counter-case the user flagged is NOT the same thing: re-uploading the same PDF creates two independent `ticket_id`s, each with its own row — `test_two_separate_uploads_of_the_same_pdf_create_two_independent_tickets`. Run: `cd services/api && uv run pytest tests/test_rfp_intake.py -v` → 3 passed. Real-infra forced-retry (killing a live Celery task mid-run against real Postgres) was still not performed — the schema constraint + this controlled test is what closes this criterion, not a substitute for a live chaos test, which remains an optional follow-up, not required by the user's brief. |
| 18 | Unit tests: clasificador + ≥1 worker; formal, informal, descarte antes del fan-out, cifras ausentes | PASS | `tests/pipelines/test_rfp_intake_classifier.py` — 8 tests, all passing, all mocked (`llm_client.call_structured` monkeypatched), zero network/DB. Run: `services/api/.venv/bin/python -m pytest tests/pipelines/test_rfp_intake_classifier.py -q` → `8 passed`. |
| 19 | Subida real de los 3 PDF; 2 válidos → `intake_complete` con secciones+handoff en Postgres; inválido → `discarded` sin workers | PASS | §6 below — full real-infra run, both outcomes independently verified via direct `SELECT` against `rfp_department_sections`/`rfp_handoffs`, not just the HTTP response. |
| 20 | Tabla final de evidencia por criterio | PASS | This table. |

## 6. Real-infra end-to-end run (`scripts/rfp_intake_smoke_test.py`)

Real Postgres (Supabase, `DATABASE_URL`), a real Celery worker subprocess
(`--pool=solo`, required on macOS), the real LLM gateway
(`LLM_GATEWAY_BASE_URL`), and the real FastAPI route driven in-process
via `httpx.ASGITransport` (not a separately-running `uvicorn` — see §4).
A temporary test user and its JWT were created for the run and deleted
afterward, along with all ticket/section/handoff rows and the uploaded
PDF copies — nothing from this run was left in the real database.

```
[upload] request 1: brasaland-request-1.pdf
  ticket_id=299e15b7-34fb-40f0-bacd-b3172a8b1cb4  initial status=analyzing
  final observed status=intake_complete (expected intake_complete)

[upload] request 2: brasaland-request-2.pdf
  ticket_id=605ae9b0-9fc2-498e-b4a9-cf7408ba238c  initial status=analyzing
  final observed status=intake_complete (expected intake_complete)

[upload] request 3: brasaland-request-3.pdf
  ticket_id=8d577c66-b060-492b-b3c8-e92c13557abe  initial status=analyzing
  final observed status=discarded (expected discarded)

[db-verify] ticket 299e15b7-...: 4 department sections + 1 handoff — confirmed in Postgres
[db-verify] ticket 605ae9b0-...: 3 department sections + 1 handoff — confirmed in Postgres
[db-verify] ticket 8d577c66-...: 0 department sections, 0 handoff — confirmed in Postgres (correctly discarded)

=== SMOKE TEST PASSED ===
```

Reproduce with: `services/api/.venv/bin/python scripts/rfp_intake_smoke_test.py`
(requires a real `DATABASE_URL`/`REDIS_URL`/`LLM_GATEWAY_*` already
configured, as this checkout has).

## 7. Test counts (independently re-run)

- `cd services/api && uv run pytest -q` → **485 passed** (482 +
  3 new controlled idempotency tests in `services/api/tests/test_rfp_intake.py`,
  added after the user asked for a real retry-vs-reupload distinction).
- `services/api/.venv/bin/python -m pytest tests/pipelines/ -q` →
  **39 passed** (31 pre-existing + 8 new RFP Intake classifier/worker/
  orchestrator unit tests).
- `uis/backoffice`: `npx tsc --noEmit` → 0 errors; `npx jest --silent` →
  **150 passed** (unchanged — no existing frontend test was touched).

No commit was made for this work — left in the working tree on
`feature/rfp-intake`, per this session's standing convention of never
committing without explicit instruction.
