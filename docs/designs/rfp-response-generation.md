# RFP Response Generation — Milestone 9, Part 2

Source of truth: `docs/brasaland-BRIEFING-arbitraje.es.md` (the same
Hito 9 briefing Part 1 used — §2.1 departments, §2.2 RFP format, §2.3
entities/states, §5 business restrictions, §6 Part 2 deliverables) and
`docs/designs/rfp-intake.md` (Part 1's real, verified contract: schema,
status mapping, router/task/pipeline layering). Part 1's tables/router/
task were read directly in code (not just the design doc) before writing
anything here — see §1 below for what was verified and where.

## 1. Input and the Part 1 contract (verified in code)

- `rfp_handoffs` (`ticket_id` PK, `departments_involved`, `summary`,
  `open_questions_by_department`) and `rfp_department_sections`
  (`(ticket_id, department_id)` unique, `key_aspects`, `open_questions`)
  — confirmed by reading `app/models/rfp_intake_storage.py` and
  `app/services/rfp_intake.py` directly, not assumed from the doc.
- Status mapping: DB `analizando/descartado/analisis_completo/failed` ↔
  API `analyzing/discarded/intake_complete/failed` — confirmed in
  `app/services/rfp_intake.py`'s `API_STATUS_BY_DB_STATUS`. The
  "discrepancia previa con `analisis_completo`" the user refers to was
  already resolved in Part 1 (documented in `docs/designs/rfp-intake.md`
  §2) — this pass does not reopen it, only extends the SAME mapping dict
  with four more entries (see §2 below).
- The router (`app/routers/rfp_intake.py`) delegates all agent logic to
  `data/pipelines/rfp_intake/` via the Celery task, never containing it
  itself — the new Part 2 endpoints follow the identical shape.
- **Part 2 works without the original PDF**, verified two ways: (a) at
  the import-graph level —
  `data/pipelines/rfp_response_generation/` never imports anything
  PDF/converter-related (`tests/pipelines/test_rfp_response_generation.py
  ::test_response_generation_runs_without_any_pdf_or_converter_access`);
  (b) at the real-infra level — the Part 2 Celery task
  (`app/tasks/rfp_response_generation.py`) reads ONLY
  `rfp_intake.get_department_sections()` (i.e. Part 1's persisted
  `key_aspects`/`open_questions`), never `rfp_tickets.raw_pdf_path`.

## 2. Schema (additive migration)

`supabase/migrations/20261223090000_add_rfp_response_generation_tables.sql`
— **applied to the real Supabase DB** (confirmed via a direct
`pg_constraint`/`information_schema.tables` query after applying it):

- Widens `rfp_tickets.status`'s CHECK constraint to also allow
  `generando_borrador`, `en_evaluación`, `needs_human_review`,
  `esperando_aprobación` — the briefing's own §2.3 names, not invented
  ones. The DB↔API mapping (`app/services/rfp_intake.py`) gained the
  matching four entries: `drafting`, `under_evaluation`,
  `needs_human_review` (same spelling at both layers), `awaiting_approval`.
- `rfp_section_drafts`: one row per `(ticket_id, department_id,
  attempt_number)` — the FULL generator↔evaluator history for a
  section, not just the latest attempt, so the fail→feedback→corrected
  cycle is itself auditable. Unique index on that triple makes a retried
  write for the same attempt an overwrite, never a duplicate.
- `rfp_response_handoffs`: one row per ticket — the Part 2 → Part 3
  handoff (`sections`: department_id, status, final draft, final
  evaluation, attempts_used).

**Design decision**: a NEW table (`rfp_section_drafts`) rather than
widening `rfp_department_sections` with `draft_content`/
`evaluation_results` columns as the briefing's §2.3 literally suggests.
Reason: `rfp_department_sections` is a 1-row-per-department table (no
attempt/version axis); Part 2 needs the attempt history, which does not
fit a single row without either overwriting history (losing the
feedback-cycle evidence) or using an array/jsonb column (losing the
unique-index-based idempotency guarantee Part 1 already relies on for
its own row). A dedicated table keeps both properties.

## 3. Generation (one generator per active department)

`data/pipelines/rfp_response_generation/generator.py` — one LLM call per
attempt. Receives ONLY that department's `key_aspects`/`open_questions`
(never another department's data, never the PDF). System prompt hard
rules: never invent a price/volume/date/commitment not in `key_aspects`;
any price must be in both COP and USD; must literally include the three
brand-pillar phrases; no setup/delivery promise under 10 business days;
no competitor name; must state the 30-day validity period; a revision
must fix EXACTLY what the feedback named.

Output: `{body, confirmed_items[], pending_validation[]}` — `body` is
what gets evaluated; `confirmed_items` restates which `key_aspects` were
used; `pending_validation` restates which `open_questions` the section
could not resolve (never invented beyond what Part 1 already flagged).

**Knowledge-base (RAG) access: NOT used.** The user's message marks this
optional; this generator drafts from the handoff alone. Grounding a
section in e.g. the allergen/menu docs would need an extra retrieval
call this pipeline does not make — a documented simplification, not a
silent omission.

## 4. Parallel evaluation

`data/pipelines/rfp_response_generation/evaluators.py`. Three evaluators,
one `asyncio.gather` per section version, each receiving only what it
needs:

| Evaluator | Receives | Method | Approval criterion |
|---|---|---|---|
| Readability | the section text alone | `py-readability-metrics` (same library Part 1 uses), Flesch-Kincaid grade | grade ≤ 16.0 (documented design decision for a B2B audience — the briefing states no threshold). A section under the library's 100-word minimum PASSES by default with an explanatory `details` string — not fabricated, not penalized for being short. |
| Relevance | the text + THIS department's `key_aspects` | one LLM call: "which key aspects does this text NOT address?" | passes iff `missing_aspects` is empty — never a bare boolean |
| Compliance | the text + the real §5 rules | deterministic regex rules (`rules.py`) — same "a real-effect decision belongs in code, not model judgment" rationale Milestone 8's guardrails already established in this repo | passes iff no rule is violated; `violations[]` names the exact rule, reason, and excerpt |

**Real concurrency**: readability and compliance (pure/fast) and
relevance (the one LLM call) all run via `asyncio.to_thread` under one
`asyncio.gather` — not a sequential call dressed up as parallel. This is
concurrency WITHIN one department's section version; see §5bis for the
separate, outer layer of concurrency ACROSS departments.

**Aggregation without a race**: the three results exist only as local
return values inside `_evaluate_section_async` until `asyncio.gather`
returns all three together; `evaluate_section` then merges them into a
SINGLE `EvaluationResult` (readability/relevance/compliance +
`overall_pass` + `feedback_for_generator`) before the caller ever
persists anything — there is no window where two evaluators could write
to the same section/version row independently, because neither evaluator
writes anywhere at all.

**Compliance rule IDs** (§5 of the briefing, `rules.py`):

| `rule_id` | Checks |
|---|---|
| `price-dual-currency` | any price mentioned must appear with both COP and USD; no price at all passes trivially |
| `brand-pillars-mentioned` | "calidad consistente", "experiencia cálida", "velocidad de servicio" must each appear verbatim |
| `min-setup-sla-10-days` | no promised setup/delivery/installation time under 10 business days |
| `no-competitor-names` | no mention of a competitor name — **PENDIENTE DE VERIFICACIÓN**: the briefing never names Brasaland's actual competitors anywhere available to this pipeline; the two names checked (`QuickServe Catering Co.`, `Fiesta Catering Group`) are explicitly illustrative placeholders proving the mechanism, not a verified real roster |
| `offer-validity-30-days` | the 30-day offer validity period must be stated |

Rules apply **per section**, not to a merged final document — the more
literal reading of "toda propuesta" would be Part 3/synthesis' concern
once sections are merged, which is out of scope here (documented
simplification, not a hidden gap).

**Technical failure vs. a real negative evaluation**: if the relevance
evaluator's LLM call raises (gateway error), `evaluate_section` retries
the WHOLE evaluation up to `EVALUATOR_TECHNICAL_RETRY_LIMIT` (2) times
with the same draft — this never consumes a content-attempt. If still
failing, `EvaluatorTechnicalError` propagates uncaught through the
orchestrator to the Celery task's top-level `try/except`, which marks
the ticket `failed` (same mechanism Part 1 already uses for any
technical failure) — never reported as `needs_human_review`, which is
reserved for a section that genuinely exhausted its ATTEMPT budget with
real (if failing) evaluations.
`tests/pipelines/test_rfp_response_generation.py::
test_evaluator_technical_failure_is_distinct_from_a_content_rejection`
verifies the retry count and the distinct exception type.

## 5. Review cycle, states, and the Part 3 handoff

`data/pipelines/rfp_response_generation/orchestrator.py`:
`run_department_response_cycle` loops attempt 1..`MAX_ATTEMPTS_PER_SECTION`
(3 — 1 first draft + 2 feedback-corrected revisions; the briefing gives
no number, this is a documented design decision). On `overall_pass`:
stop, mark `approved`. On exhaustion: keep the LAST draft + evaluation
(never discarded), mark `needs_human_review`. Other departments that
already approved are never touched/regenerated — each department's loop
is fully independent.

**Observable `drafting`/`under_evaluation` states**: the orchestrator
takes an optional `on_phase_change(department_id, phase)` callback,
invoked right before each generation call (`drafting`) and right before
each evaluation call (`under_evaluation`) — the pure pipeline package
still has no database access of its own (same property Part 1
established); the Celery task supplies the callback, which calls
`app/services/rfp_response_generation.py::set_phase_status()`.
`tests/pipelines/test_rfp_response_generation.py::
test_phase_callback_fires_drafting_then_under_evaluation_each_attempt`
verifies the exact call sequence.

**Ticket-level status aggregation** (§4 of the user's message, resolved
against the briefing's own §2.3 table, not invented):

- `needs_human_review` propagates to the TICKET as soon as **any** active
  section has exhausted its attempts — Sales should know at least one
  section is provisional the moment that becomes true, not only once
  every department has finished.
- Once **every** active section has approved, the ticket transitions to
  `esperando_aprobación` (API: `awaiting_approval`) — the EXISTING Part 3
  state from the briefing's table ("Pausa humana por departamento"), not
  an invented one. This pipeline performs that transition and persists
  the handoff Part 3 needs; it does **not** implement Part 3's actual
  approval/arbitration workflow (out of scope, same as Part 1's design
  doc already states for Parts 2/3).

**The Part 2 → Part 3 handoff** (`rfp_response_handoffs`, one row per
ticket): `sections[]`, each with `department_id`, `status`
(`approved`/`needs_human_review`), `attempts_used`, `final_draft`,
`final_evaluation` — Sales/Part 3 can tell a provisional section from an
approved one by its `status` field alone, no re-derivation needed. The
ticket remains queryable (`GET /rfp-intake/tickets/{id}/response`) after
a section exhausts its attempts — it is never "lost."

## 5bis. Cross-department concurrency (fixed in the acceptance-review pass)

A later acceptance review found that `run_response_generation`
(`orchestrator.py`) processed departments with a plain sequential list
comprehension: a slow evaluator in one department's `asyncio.gather`
blocked every other department from even starting its own generation
step. This violated the explicit requirement that "un evaluador lento
en un departamento no impide que otro departamento siga generando y
evaluando su sección." Fixed by running each department's full
`run_department_response_cycle` in its own OS thread via
`concurrent.futures.ThreadPoolExecutor` — threads rather than asyncio
because each department's cycle already spins up its own event loop
(`evaluators.evaluate_section`'s `asyncio.run`), so nesting an outer
asyncio layer around that would raise. Proven with
`tests/pipelines/test_rfp_response_generation.py::
test_a_slow_evaluator_in_one_department_does_not_block_another_department`,
which blocks one department's relevance evaluator on a `threading.Event`
that only the OTHER department's completed cycle can set — confirmed to
deadlock/time out against the old sequential code and pass against the
fix.

## 6. Real bug found and fixed during this pass

**Race condition in `POST /rfp-intake/tickets/{id}/response`**: the
endpoint enqueued the Celery task without first setting the ticket to
`drafting` synchronously (unlike Part 1's `create_ticket`, which creates
the row as `analizando` BEFORE returning 202). A client polling
`GET .../response` immediately after the 202 could still see the
ticket's PREVIOUS status (e.g. `intake_complete`), which the polling
endpoint correctly rejects with 409 ("Part 2 has not been started") —
found by the real end-to-end smoke test below, not by a mocked test.
Fixed by calling `rfp_response_generation.set_phase_status(ticket_id,
"drafting")` synchronously before `apply_async`, mirroring Part 1's
exact pattern.

## 7. Acceptance evidence

| # | Criterion (user's message) | Status | Evidence |
|---|---|---|---|
| 1 | Verifica en código los departamentos/formato/cumplimiento/routing de Parte 1; indica huecos | PASS | §1 above — read directly from `app/models/rfp_intake_storage.py`, `app/services/rfp_intake.py`, `app/routers/rfp_intake.py`. No gap found in Part 1's own contract. |
| 2 | Consume el handoff persistido; funciona sin el PDF original | PASS | §1 — both a structural test (no converter import) and the real end-to-end run (task reads only `rfp_department_sections`). |
| 3 | Verifica `intake_complete`/correspondencia previa; integra con backend existente; lógica en `data/pipelines/` | PASS | §1, §2 — mapping dict extended in place in `app/services/rfp_intake.py`; new pipeline package mirrors Part 1's exact layering; Celery reused (`app/tasks/rfp_response_generation.py`, registered in `celery_app.py`). |
| 4 | Un generador por departamento; recibe su parte del handoff | PASS | `generator.py` — one call per department, only its own `key_aspects`/`open_questions`. |
| 5 | Distingue confirmado de pendiente; nunca inventa | PASS (mocked-contract test; see caveat) | `confirmed_items`/`pending_validation` fields; `test_generator_never_invents_a_figure_it_was_not_given`. Caveat: this is a mocked-LLM contract test (verifies the pipeline correctly wires/trusts the instructed output), not a live-model behavioral guarantee — consistent with how Part 1's own worker tests are framed. |
| 6 | KB opcional | PASS (documented as NOT used) | §3 — explicit statement, no retrieval call made. |
| 7 | 3 evaluadores en paralelo, cada uno con lo que necesita | PASS | §4 — `asyncio.gather` with `asyncio.to_thread`; readability=text only, relevance=text+key_aspects, compliance=text+rules. |
| 8 | Legibilidad: texto; relevancia: key_aspects; cumplimiento: reglas reales; documenta métrica/criterio | PASS | §4's table — Flesch-Kincaid grade ≤16.0 documented as a design decision (briefing gives no threshold). |
| 9 | Agrega 3 resultados antes de persistir, sin pisar estado compartido | PASS | §4 — aggregation happens on local return values before any write; `record_section_attempt`'s unique-index upsert is the only write per (ticket, department, attempt). |
| 10 | Persiste borrador + EvaluationResult con los campos exactos pedidos | PASS | `rfp_section_drafts` schema (§2) has every field literally named in the user's message: `readability{pass,score,details}`, `relevance{pass,missing_aspects[]}`, `compliance{pass,rule_ids[],violations[]}`, `overall_pass`, `feedback_for_generator`. |
| 11 | Sección aprueba cuando pasan las 3 | PASS | `overall_pass = readability.passed and relevance.passed and compliance.passed` (`evaluators.py`). |
| 12 | Falla → feedback al generador; reevalúa; otras secciones intactas | PASS | §5 — `run_department_response_cycle`'s loop; `test_failed_attempt_is_corrected_with_feedback_on_the_second_try` (mocked) AND the real end-to-end run (§8 — all 4 real departments took exactly 2 attempts each, i.e. attempt 1 failed and was corrected on attempt 2, for real, against the real LLM gateway). |
| 13 | Límite de intentos definido; distingue negativa real de fallo técnico | PASS | `MAX_ATTEMPTS_PER_SECTION = 3` (documented reason); `EvaluatorTechnicalError` vs. a well-formed `overall_pass=False` — §4, `test_evaluator_technical_failure_is_distinct_from_a_content_rejection`. |
| 14 | Estados `drafting`/`under_evaluation`; sección agotada conserva último borrador+eval, `needs_human_review`; define propagación al ticket y transición cuando todo aprueba | PASS | §5 — `on_phase_change` callback; `test_section_that_never_passes_is_marked_needs_human_review_and_keeps_last_attempt`; ticket-level rule resolved against the briefing's own §2.3 table (`esperando_aprobación`, not invented). |
| 15 | Handoff a Parte 3 con ticket_id, secciones, borradores, resultados, estados; distingue provisionales; ticket sigue disponible | PASS | `rfp_response_handoffs` + `GET .../response`; `test_handoff_distinguishes_approved_from_needs_human_review_sections`; real run confirmed the ticket stays queryable post-completion. |
| 16 | Unit tests: ≥1 generador + ≥1 evaluador, resultado negativo; fixture que incumple una regla concreta | PASS | `tests/pipelines/test_rfp_response_generation.py` — 13 tests; `test_compliance_rejects_a_competitor_name_with_the_exact_rule_id` names the exact `rule_id`. |
| 17 | Recorrido desde handoff real/representativo; fallo corregido con feedback; agotamiento aparece en handoff de Parte 3 | PASS | §8 below — REAL run (not just mocked): real Postgres, real Celery, real LLM gateway, Part 1's real `brasaland-request-1.pdf` ticket feeding Part 2 directly. The exhaustion case (`needs_human_review` appearing in the Part 3 handoff) is additionally covered by a mocked unit test (`test_ticket_status_is_needs_human_review_if_any_section_exhausts_attempts`) since the real run's 4 departments all happened to approve on attempt 2 — documented honestly, not overclaimed as observed live. |
| 18 | Ejecuta la suite; evidencia por criterio | PASS | §9 below. |

## 8. Real-infra end-to-end run (`scripts/rfp_response_generation_smoke_test.py`)

Real Postgres (Supabase, `DATABASE_URL`), a real Celery worker subprocess
(`--pool=solo`), the real LLM gateway (`LLM_GATEWAY_BASE_URL`), and the
real FastAPI routes driven in-process via `httpx.ASGITransport` (not a
separately-running `uvicorn` — same documented distinction as Part 1's
own smoke test). Ran Part 1 first on the real
`brasaland-request-1.pdf` (formal RFP, activates all 4 departments) to
get a genuine `intake_complete` ticket, then triggered Part 2 on that
SAME `ticket_id` and polled to a terminal state.

```
Part 1 final status=intake_complete
Part 2 final status=awaiting_approval

[db-verify] ticket 9fffd218-6302-4a14-9234-a859e0d508f2:
  8 section-draft attempt rows + 1 response handoff — confirmed in Postgres

  department=marketing    status=approved  attempts_used=2
  department=operaciones  status=approved  attempts_used=2
  department=procurement  status=approved  attempts_used=2
  department=training     status=approved  attempts_used=2

=== SMOKE TEST PASSED ===
```

**All four real departments needed exactly 2 attempts** — i.e. attempt 1
genuinely failed one or more of the three evaluators against the real
LLM gateway's real first draft, and attempt 2 (generated with real
feedback) genuinely passed. This is independent, real-infra confirmation
of the fail→feedback→correct cycle (criterion #12/#17), not just the
mocked unit test. 8 attempt rows = 4 departments × 2 attempts, confirmed
directly against Postgres, not just the HTTP response.

A temporary test user and the uploaded PDF were created and fully
removed afterward. **Note on this pass's own process**: two earlier
iterations of this exact script failed before reaching their cleanup
step (a schema-check-constraint error because the new migration had not
yet been applied, and a timeout before the pipeline — serial across 4
departments × up to 3 attempts × 2 LLM calls each — finished within the
first, too-short poll window). Both left orphaned rows in the real
Supabase DB; both were found and deleted by hand afterward (verified
`SELECT count(*)` = 0 on every `rfp_*` table before and after this
pass's final state), along with their uploaded PDF directories under
`data/raw/rfp_intake/`. Nothing from any of these runs is left behind.

Reproduce with:
`services/api/.venv/bin/python scripts/rfp_response_generation_smoke_test.py`
(takes several minutes — up to 4 departments × 3 attempts × up to 2 real
LLM calls each, run serially).

## 9. Test counts (independently re-run)

- `cd services/api && uv run pytest -q` → **491 passed** (485 before this
  pass + 6 new persistence-layer tests in
  `services/api/tests/test_rfp_response_generation.py`).
- `uv run --project services/api pytest -q tests/pipelines/` →
  **53 passed** (39 before this pass + 13 new pipeline unit tests in
  `tests/pipelines/test_rfp_response_generation.py` + 1 new
  cross-department concurrency test added in the acceptance-review
  pass, see §5bis).

No commit was made for this work — left in the working tree on
`feature/rfp-response-generation`, per this session's standing
convention of never committing without explicit instruction.

## 10. Known limitations / explicitly pending

- `no-competitor-names`'s name list is illustrative, not a verified real
  roster (§4's table) — PENDIENTE DE VERIFICACIÓN against real business
  input.
- `brand-pillars-mentioned` and `offer-validity-30-days` are checked
  per-section (a conservative simplification); the briefing's literal
  "toda propuesta" more naturally reads as the whole MERGED document,
  which is Part 3/synthesis territory, out of scope here.
- Readability's grade-16.0 threshold is a documented design decision, not
  a number the briefing specifies.
- Part 3 (approvals per department + CEO threshold + conflict
  arbitration) is out of scope for this pass, per the briefing's own
  Part 1/2/3 split — this pass only performs the correct state
  transition and persists the handoff Part 3 needs.
