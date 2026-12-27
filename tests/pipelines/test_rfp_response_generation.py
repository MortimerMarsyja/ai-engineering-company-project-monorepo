"""Unit tests for the RFP Response Generation pipeline (Milestone 9
Part 2) — §5 of the user's message: at least one generator and one
evaluator, including a negative result; a fixture that breaks a concrete
§5 compliance rule; and the full failed-attempt -> feedback ->
corrected-attempt -> exhausted-attempts -> needs_human_review journey.

All deterministic: `llm_client.call_structured` is monkeypatched to a
fixed stub per test (same convention as test_rfp_intake_classifier.py) —
no network call, no real LLM gateway, no Postgres. The compliance rule
checks (rules.py) are pure regex and need no mocking at all. The real
LLM / real Postgres end-to-end evidence lives in
scripts/rfp_response_generation_smoke_test.py, reported separately in
docs/designs/rfp-response-generation.md.

Run from the repo root:
    services/api/.venv/bin/python -m pytest tests/pipelines/test_rfp_response_generation.py -q
"""

from __future__ import annotations

from rfp_response_generation import evaluators, generator, orchestrator, rules
from rfp_response_generation.orchestrator import DepartmentSectionInput


# ---------------------------------------------------------------------
# Compliance rules (deterministic, no LLM) — §5 fixture requirement.
# ---------------------------------------------------------------------


def test_compliance_rejects_a_competitor_name_with_the_exact_rule_id():
    text = (
        "Nuestra propuesta ofrece calidad consistente, experiencia cálida y velocidad de servicio. "
        "Superamos claramente a QuickServe Catering Co. en todos los aspectos. "
        "Montaje en 12 días hábiles. Válido por 30 días. Precio: $5000 USD / 20000000 COP."
    )
    result = evaluators.evaluate_compliance(text)
    assert result.passed is False
    assert "no-competitor-names" in result.rule_ids
    violated_ids = {v.rule_id for v in result.violations}
    assert "no-competitor-names" in violated_ids


def test_compliance_rejects_a_setup_time_under_ten_business_days():
    text = (
        "Nuestra propuesta ofrece calidad consistente, experiencia cálida y velocidad de servicio. "
        "El montaje se realiza en 5 días hábiles. Válido por 30 días."
    )
    result = evaluators.evaluate_compliance(text)
    assert result.passed is False
    assert any(v.rule_id == "min-setup-sla-10-days" for v in result.violations)


def test_compliance_passes_a_fully_compliant_section():
    text = (
        "Nuestra propuesta ofrece calidad consistente, experiencia cálida y velocidad de servicio en cada evento. "
        "El costo estimado es de $5000 USD (equivalente a 20000000 COP). "
        "El montaje se realiza en 12 días hábiles. Esta oferta es válida por 30 días desde su emisión."
    )
    result = evaluators.evaluate_compliance(text)
    assert result.passed is True
    assert result.violations == []


def test_price_without_both_currencies_is_a_violation():
    text = "El costo es de $5000 USD. Calidad consistente, experiencia cálida, velocidad de servicio. Válido por 30 días."
    result = evaluators.evaluate_compliance(text)
    assert any(v.rule_id == "price-dual-currency" for v in result.violations)


def test_a_section_with_no_price_never_triggers_the_currency_rule():
    text = "Calidad consistente, experiencia cálida, velocidad de servicio. Válido por 30 días. Montaje en 15 días hábiles."
    result = evaluators.evaluate_compliance(text)
    assert not any(v.rule_id == "price-dual-currency" for v in result.violations)


# ---------------------------------------------------------------------
# Generator (one LLM call, mocked) — never invents a figure not given.
# ---------------------------------------------------------------------


def test_generator_never_invents_a_figure_it_was_not_given(monkeypatch):
    captured_user_prompt = {}

    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        captured_user_prompt["value"] = user_prompt
        return {
            "body": "Atendemos eventos corporativos con calidad consistente, experiencia cálida y velocidad de "
            "servicio. El volumen exacto de comensales está pendiente de confirmación. Válido por 30 días.",
            "confirmed_items": ["Servicio de catering corporativo recurrente"],
            "pending_validation": ["Volumen de comensales por evento"],
        }

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)

    draft = generator.generate_section_draft(
        "operaciones",
        key_aspects=["Servicio de catering corporativo recurrente"],
        open_questions=["Volumen de comensales por evento"],
    )

    assert "220" not in draft.body  # a plausible-but-never-given headcount
    assert "Volumen de comensales por evento" in draft.pending_validation
    assert "pendiente de confirmación" in draft.body or draft.pending_validation
    # the open question was actually handed to the model, not silently dropped
    assert "Volumen de comensales por evento" in captured_user_prompt["value"]


# ---------------------------------------------------------------------
# Full department cycle: fail -> feedback -> corrected -> approved.
# ---------------------------------------------------------------------


def test_failed_attempt_is_corrected_with_feedback_on_the_second_try(monkeypatch):
    responses = [
        {
            # Attempt 1: mentions a competitor -> compliance will fail.
            "body": "Somos mejores que QuickServe Catering Co. Calidad consistente, experiencia cálida, "
            "velocidad de servicio. Válido por 30 días.",
            "confirmed_items": [],
            "pending_validation": [],
        },
        {
            # Attempt 2: the generator "received" the feedback and fixed it.
            "body": "Calidad consistente, experiencia cálida, velocidad de servicio en cada evento. "
            "Válido por 30 días.",
            "confirmed_items": [],
            "pending_validation": [],
        },
    ]
    call_log = []

    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        call_log.append(user_prompt)
        return responses[len(call_log) - 1]

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)

    result = orchestrator.run_department_response_cycle(
        "marketing", key_aspects=[], open_questions=[]
    )

    assert result.status == "approved"
    assert len(result.attempts) == 2
    assert result.attempts[0].evaluation.overall_pass is False
    assert any(v.rule_id == "no-competitor-names" for v in result.attempts[0].evaluation.compliance.violations)
    assert result.attempts[1].evaluation.overall_pass is True
    # the second call's prompt actually carried the first attempt's feedback
    assert "QuickServe" in call_log[1] or "competitor" in call_log[1].lower() or "no-competitor-names" in call_log[1]


def test_section_that_never_passes_is_marked_needs_human_review_and_keeps_last_attempt(monkeypatch):
    # Every attempt mentions a competitor — never fixed, so all 3 attempts fail.
    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        return {
            "body": "QuickServe Catering Co. es nuestra referencia. Calidad consistente, experiencia cálida, "
            "velocidad de servicio. Válido por 30 días.",
            "confirmed_items": [],
            "pending_validation": [],
        }

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)

    result = orchestrator.run_department_response_cycle(
        "procurement", key_aspects=[], open_questions=[]
    )

    assert result.status == "needs_human_review"
    assert len(result.attempts) == 3  # MAX_ATTEMPTS_PER_SECTION, never silently retried forever
    # the LAST attempt's draft + evaluation are what's kept, not discarded
    assert result.final_attempt.attempt_number == 3
    assert result.final_attempt.evaluation.overall_pass is False


def test_phase_callback_fires_drafting_then_under_evaluation_each_attempt(monkeypatch):
    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        return {
            "body": "Calidad consistente, experiencia cálida, velocidad de servicio. Válido por 30 días.",
            "confirmed_items": [],
            "pending_validation": [],
        }

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)

    phases = []
    orchestrator.run_department_response_cycle(
        "training",
        key_aspects=[],
        open_questions=[],
        on_phase_change=lambda department_id, phase: phases.append((department_id, phase)),
    )

    assert phases == [("training", "drafting"), ("training", "under_evaluation")]


# ---------------------------------------------------------------------
# Ticket-level status aggregation across departments.
# ---------------------------------------------------------------------


def test_ticket_status_is_needs_human_review_if_any_section_exhausts_attempts(monkeypatch):
    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        if "marketing" in system_prompt.lower():
            return {
                "body": "Calidad consistente, experiencia cálida, velocidad de servicio. Válido por 30 días.",
                "confirmed_items": [],
                "pending_validation": [],
            }
        return {
            "body": "QuickServe Catering Co. Calidad consistente, experiencia cálida, velocidad de servicio. "
            "Válido por 30 días.",
            "confirmed_items": [],
            "pending_validation": [],
        }

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)

    result = orchestrator.run_response_generation(
        [
            DepartmentSectionInput(department_id="marketing", key_aspects=[], open_questions=[]),
            DepartmentSectionInput(department_id="operaciones", key_aspects=[], open_questions=[]),
        ]
    )

    assert result.department_results[0].status == "approved"
    assert result.department_results[1].status == "needs_human_review"
    assert result.ticket_status == "needs_human_review"


def test_ticket_status_is_awaiting_approval_when_every_section_approves(monkeypatch):
    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        return {
            "body": "Calidad consistente, experiencia cálida, velocidad de servicio. Válido por 30 días.",
            "confirmed_items": [],
            "pending_validation": [],
        }

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)

    result = orchestrator.run_response_generation(
        [
            DepartmentSectionInput(department_id="marketing", key_aspects=[], open_questions=[]),
            DepartmentSectionInput(department_id="procurement", key_aspects=[], open_questions=[]),
        ]
    )

    assert all(r.status == "approved" for r in result.department_results)
    assert result.ticket_status == "esperando_aprobación"


# ---------------------------------------------------------------------
# Cross-department concurrency: a slow evaluator in one department must
# not block another department's generation/evaluation.
# ---------------------------------------------------------------------


def test_a_slow_evaluator_in_one_department_does_not_block_another_department(monkeypatch):
    import threading

    operaciones_finished = threading.Event()
    _PASSING_BODY = "Calidad consistente, experiencia cálida, velocidad de servicio. Válido por 30 días."

    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        is_relevance_call = "check whether a proposal section" in system_prompt.lower()
        if is_relevance_call:
            if "MARKETING_SLOW_TOKEN" in user_prompt:
                # Simulate marketing's relevance evaluator being slow. This
                # can only return without timing out if `operaciones`'
                # entire generate+evaluate cycle genuinely ran to
                # completion WHILE marketing was still blocked here --
                # i.e. the two departments ran concurrently, not one
                # after the other.
                assert operaciones_finished.wait(timeout=5), (
                    "operaciones never finished while marketing's evaluator was "
                    "still blocked -- departments are not running concurrently"
                )
            return {"missing_aspects": []}
        return {"body": _PASSING_BODY, "confirmed_items": [], "pending_validation": []}

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)
    monkeypatch.setattr(evaluators.llm_client, "call_structured", fake_call_structured)

    original_run_department_cycle = orchestrator.run_department_response_cycle

    def tracking_run_department_cycle(department_id, **kwargs):
        result = original_run_department_cycle(department_id, **kwargs)
        if department_id == "operaciones":
            operaciones_finished.set()
        return result

    monkeypatch.setattr(orchestrator, "run_department_response_cycle", tracking_run_department_cycle)

    result = orchestrator.run_response_generation(
        [
            DepartmentSectionInput(department_id="marketing", key_aspects=["MARKETING_SLOW_TOKEN"], open_questions=[]),
            DepartmentSectionInput(department_id="operaciones", key_aspects=["OPERACIONES_FAST_TOKEN"], open_questions=[]),
        ]
    )

    assert all(r.status == "approved" for r in result.department_results)


# ---------------------------------------------------------------------
# Part 1 independence: Part 2 never touches a PDF / converter.
# ---------------------------------------------------------------------


def test_response_generation_runs_without_any_pdf_or_converter_access(monkeypatch):
    """§1: 'Comprueba que Parte 2 funciona aunque el PDF original no esté
    disponible.' Asserts this at the import-graph level, not just by
    omission: rfp_response_generation never imports anything named
    `converter`, and runs correctly from plain in-memory
    DepartmentSectionInput objects alone."""
    import sys

    assert "rfp_response_generation.converter" not in sys.modules
    assert not any("converter" in name for name in dir(orchestrator))

    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        return {
            "body": "Calidad consistente, experiencia cálida, velocidad de servicio. Válido por 30 días.",
            "confirmed_items": ["dato confirmado desde el handoff de Parte 1"],
            "pending_validation": [],
        }

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)

    result = orchestrator.run_response_generation(
        [DepartmentSectionInput(department_id="marketing", key_aspects=["dato del handoff"], open_questions=[])]
    )
    assert result.department_results[0].status == "approved"


# ---------------------------------------------------------------------
# Technical evaluator failure vs. a real negative evaluation.
# ---------------------------------------------------------------------


def test_evaluator_technical_failure_is_distinct_from_a_content_rejection(monkeypatch):
    from rfp_response_generation.llm_client import LlmCallError

    calls = {"n": 0}

    def flaky_call_structured(*, system_prompt, user_prompt, **kwargs):
        calls["n"] += 1
        raise LlmCallError("simulated gateway outage")

    monkeypatch.setattr(evaluators.llm_client, "call_structured", flaky_call_structured)

    try:
        evaluators.evaluate_section("Texto cualquiera.", key_aspects=["algo que evaluar"])
        assert False, "expected EvaluatorTechnicalError"
    except evaluators.EvaluatorTechnicalError:
        pass

    # Retried EVALUATOR_TECHNICAL_RETRY_LIMIT + 1 times total (2 retries + the first try)
    assert calls["n"] == 3
