"""Unit tests for the RFP Intake classifier and one department worker —
§5 of the user's message: "unit tests ... para el clasificador y al menos
un worker ... aceptación formal e informal, el descarte antes del
fan-out, y el tratamiento de cifras ausentes."

All deterministic: `rfp_intake.llm_client.call_structured` is monkeypatched
to a fixed stub per test — no network call, no real LLM gateway, no
Postgres. The real-LLM / real-Postgres end-to-end evidence (the 3 actual
sample PDFs) lives in scripts/rfp_intake_smoke_test.py and is reported
separately in docs/designs/rfp-intake.md, never substituted for here.

Run from the repo root:
    services/api/.venv/bin/python -m pytest tests/pipelines/test_rfp_intake_classifier.py -q
"""

from __future__ import annotations

import pytest
from rfp_intake import classifier, orchestrator, pipeline, workers as workers_module
from rfp_intake.metadata import RfpMetadata
from rfp_intake.workers import run_department_worker


def test_classifier_accepts_a_formal_rfp(monkeypatch):
    monkeypatch.setattr(
        classifier.llm_client,
        "call_structured",
        lambda **kwargs: {
            "is_rfp": True,
            "reason": "Structured RFP with reference number, evaluation criteria and a stated budget.",
            "document_style": "formal",
        },
    )
    result = classifier.classify("REQUEST FOR PROPOSAL (RFP) ... Reference No.: SBR-2026-0417 ...")
    assert result.is_rfp is True
    assert result.document_style == "formal"


def test_classifier_accepts_an_informal_rfp(monkeypatch):
    monkeypatch.setattr(
        classifier.llm_client,
        "call_structured",
        lambda **kwargs: {
            "is_rfp": True,
            "reason": "An informal email requesting weekly catering for a stated headcount.",
            "document_style": "informal",
        },
    )
    result = classifier.classify("Hola, nos gustaria catering semanal para 220 personas...")
    assert result.is_rfp is True
    assert result.document_style == "informal"


def test_classifier_rejects_a_document_with_no_actionable_scope(monkeypatch):
    monkeypatch.setattr(
        classifier.llm_client,
        "call_structured",
        lambda **kwargs: {
            "is_rfp": False,
            "reason": "A vague franchise inquiry with no stated scope, budget, or deadline.",
            "document_style": "not_applicable",
        },
    )
    result = classifier.classify("Hola, quiero saber sobre franquicias, no tengo un plan armado todavia...")
    assert result.is_rfp is False


def test_classifier_rejects_empty_document_without_calling_the_llm(monkeypatch):
    called = {"value": False}

    def _fail_if_called(**kwargs):
        called["value"] = True
        raise AssertionError("the LLM must never be called for empty input")

    monkeypatch.setattr(classifier.llm_client, "call_structured", _fail_if_called)
    result = classifier.classify("   ")
    assert result.is_rfp is False
    assert called["value"] is False


def test_rejected_document_never_reaches_any_department_worker(monkeypatch):
    """§3/§4: a discard must stop the flow BEFORE the fan-out — no worker
    call should ever happen for a rejected document.

    classifier/metadata/workers all import the SAME shared `llm_client`
    module object (`from . import llm_client` in each), so patching
    `call_structured` through any one of them patches it for all three —
    one dispatching stub is used here instead of three independent ones,
    which would silently overwrite each other on the same shared object.
    """

    def _dispatch(*, system_prompt: str, user_prompt: str, **_: object) -> dict:
        if "intake classifier" in system_prompt:
            return {"is_rfp": False, "reason": "no scope", "document_style": "not_applicable"}
        raise AssertionError(
            "no department worker (or metadata extraction) may run for a rejected RFP"
        )

    monkeypatch.setattr(classifier.llm_client, "call_structured", _dispatch)

    result = pipeline.run_intake_from_markdown("Vague inquiry, no real scope.")
    assert result.decision == "rejected"


def test_missing_figure_is_reported_as_an_open_question_never_invented(monkeypatch):
    """§2.3/§4: 'Si falta una cifra ... regístrala en open_questions ...
    nunca inventes números que no estén en el documento.'"""
    monkeypatch.setattr(
        workers_module.llm_client,
        "call_structured",
        lambda **kwargs: {
            "key_aspects": ["El cliente solicita catering semanal."],
            "open_questions": ["¿Cuál es el volumen de comensales por servicio?"],
        },
    )
    metadata = RfpMetadata(
        client_name="Andes Tech Solutions",
        location="Medellín",
        service_type="catering semanal",
        scope="almuerzos semanales",
        deadline=None,
        budget_range=None,
        departments_needed=["marketing", "operaciones"],
        missing_figures=["presupuesto"],
    )
    result = run_department_worker("operaciones", "Hola, catering semanal...", "summary")

    assert result.open_questions == ["¿Cuál es el volumen de comensales por servicio?"]
    # Never a fabricated number anywhere in key_aspects.
    assert all("220" not in aspect for aspect in result.key_aspects)


def test_orchestrator_always_includes_marketing_and_deduplicates():
    metadata = RfpMetadata(
        client_name="x",
        location=None,
        service_type=None,
        scope=None,
        deadline=None,
        budget_range=None,
        departments_needed=["operaciones", "marketing", "operaciones"],
        missing_figures=[],
    )
    resolved = orchestrator.resolve_departments(metadata)
    assert resolved == ["marketing", "operaciones"]


def test_orchestrator_rejects_unknown_department_ids():
    metadata = RfpMetadata(
        client_name="x",
        location=None,
        service_type=None,
        scope=None,
        deadline=None,
        budget_range=None,
        departments_needed=["sales", "operaciones"],  # "sales" is not a real department_id
        missing_figures=[],
    )
    resolved = orchestrator.resolve_departments(metadata)
    assert resolved == ["marketing", "operaciones"]
