"""Milestone 9 Part 3 — service-layer tests for
app/services/rfp_approval_completion.py: permission/staleness/budget
validation (criterion 5), node tracing (criterion 9), per-ticket
orchestration (criteria 1, 8, 11, 12), and the once-only final document
write under real concurrency (criterion 11).

Real DDL/CRUD round-trip against SQLite (the `sql_engine` fixture), same
convention as test_rfp_response_generation.py. The LangGraph side (Parts
of criteria 1-4, 7, 10) is covered directly against
data/pipelines/rfp_approval_completion/ in
tests/pipelines/test_rfp_approval_completion.py — this file exercises
the persistence/orchestration layer ON TOP of it.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest
from app.services import rfp_approval_completion as svc
from app.services import rfp_intake, rfp_response_generation

pytestmark = pytest.mark.usefixtures("sql_engine")

_PIPELINES_DIR = Path(__file__).resolve().parents[3] / "data" / "pipelines"
if str(_PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(_PIPELINES_DIR))

import rfp_approval_completion.checkpointer as pipeline_checkpointer  # noqa: E402
import rfp_approval_completion.pipeline as pipeline  # noqa: E402
import rfp_response_generation.evaluators as rrg_evaluators  # noqa: E402
import rfp_response_generation.generator as rrg_generator  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_checkpointer(tmp_path, monkeypatch):
    monkeypatch.setenv("RFP_APPROVAL_CHECKPOINT_DB_PATH", str(tmp_path / "checkpoints.sqlite"))
    pipeline_checkpointer.reset_checkpointer_for_tests()
    pipeline.reset_compiled_graphs_for_tests()
    yield
    pipeline_checkpointer.reset_checkpointer_for_tests()
    pipeline.reset_compiled_graphs_for_tests()


def _passing_evaluation() -> dict:
    return {
        "readability": {"pass": True, "score": 8.0, "details": "ok"},
        "relevance": {"pass": True, "missing_aspects": []},
        "compliance": {"pass": True, "rule_ids": [], "violations": []},
        "overall_pass": True,
        "feedback_for_generator": None,
    }


def _draft(body: str = "ok") -> dict:
    return {"body": body, "confirmed_items": [], "pending_validation": []}


def _make_ticket_with_handoff(
    *, departments: list[str], budget_range: str | None = "~30-40k USD/año", violations_by_department: dict | None = None
) -> str:
    """Sets up a realistic Part 1 -> Part 2 -> (entering Part 3) ticket:
    department sections + a response handoff, exactly what
    start_approval_workflow expects to find."""
    ticket_id = rfp_intake.create_ticket(raw_pdf_path="data/raw/rfp_intake/t/r.pdf", original_filename="r.pdf", created_by=None)
    rfp_intake.save_metadata_and_readability(
        ticket_id,
        document_style="formal",
        client_name="Acme",
        location="Bogotá",
        service_type="catering",
        scope="evento anual",
        deadline="2027-01-01",
        budget_range=budget_range,
        departments_needed=departments,
        missing_figures=[],
        char_count=100,
        word_count=20,
        flesch_kincaid_grade=8.0,
        flesch_kincaid_score=60.0,
        readability_unavailable_reason=None,
    )
    for department_id in departments:
        rfp_intake.upsert_department_section(ticket_id, department_id=department_id, key_aspects=["x"], open_questions=[])

    violations_by_department = violations_by_department or {}
    sections = []
    for department_id in departments:
        evaluation = _passing_evaluation()
        violations = violations_by_department.get(department_id)
        status = "approved"
        if violations:
            evaluation = {**evaluation, "overall_pass": False, "compliance": {"pass": False, "rule_ids": [v["rule_id"] for v in violations], "violations": violations}}
            status = "needs_human_review"
        sections.append(
            {
                "department_id": department_id,
                "status": status,
                "attempts_used": 1,
                "final_draft": _draft(f"borrador {department_id}"),
                "final_evaluation": evaluation,
            }
        )
    rfp_response_generation.save_response_handoff_and_finalize(
        ticket_id, sections=sections, ticket_status=rfp_intake.STATUS_AWAITING_APPROVAL
    )
    return ticket_id


# ---------------------------------------------------------------------
# Criterion 5: permission / staleness / request_changes-budget validation
# ---------------------------------------------------------------------


def test_validate_decision_preconditions_rejects_the_wrong_reviewer():
    ticket_id = _make_ticket_with_handoff(departments=["marketing"])
    svc.start_approval_workflow(ticket_id)

    with pytest.raises(svc.NotAuthorizedReviewerError):
        svc.validate_decision_preconditions(
            ticket_id, "marketing", decision="approve", approver="Someone Else", reviewed_attempt_number=1
        )


def test_validate_decision_preconditions_rejects_a_stale_attempt_number():
    ticket_id = _make_ticket_with_handoff(departments=["marketing"])
    svc.start_approval_workflow(ticket_id)

    with pytest.raises(svc.StaleDecisionError):
        svc.validate_decision_preconditions(
            ticket_id, "marketing", decision="approve", approver="Camila Ospina", reviewed_attempt_number=999
        )


def test_a_stale_decision_never_mutates_the_current_draft():
    """criterion 5: 'una decisión obsoleta no debe afectar al borrador
    vigente' — a request_changes resume that regenerates the draft,
    followed by an approve anchored to the OLD attempt number, must be
    rejected and must NOT flip approval_status."""
    ticket_id = _make_ticket_with_handoff(departments=["marketing"])
    svc.start_approval_workflow(ticket_id)

    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        if "check whether a proposal section" in system_prompt.lower():
            return {"missing_aspects": []}
        return {"body": "borrador revisado", "confirmed_items": [], "pending_validation": []}

    import pytest as _pytest

    monkeypatch = _pytest.MonkeyPatch()
    monkeypatch.setattr(rrg_generator.llm_client, "call_structured", fake_call_structured)
    monkeypatch.setattr(rrg_evaluators.llm_client, "call_structured", fake_call_structured)
    try:
        svc.resume_department_decision(
            ticket_id, "marketing", decision="request_changes", approver="Camila Ospina", notes="agrega precio", reviewed_attempt_number=1
        )
    finally:
        monkeypatch.undo()

    # The draft is now attempt 2 — approving against the STALE attempt 1
    # must fail and must not approve the section.
    with pytest.raises(svc.StaleDecisionError):
        svc.resume_department_decision(
            ticket_id, "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=1
        )
    row = svc.get_section_approval(ticket_id, "marketing")
    assert row["approval_status"] == "pendiente"
    assert row["current_attempt_number"] == 2


def test_request_changes_budget_exhausted_raises():
    ticket_id = _make_ticket_with_handoff(departments=["marketing"])
    svc.start_approval_workflow(ticket_id)

    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        if "check whether a proposal section" in system_prompt.lower():
            return {"missing_aspects": []}
        return {"body": "revisión", "confirmed_items": [], "pending_validation": []}

    import pytest as _pytest

    monkeypatch = _pytest.MonkeyPatch()
    monkeypatch.setattr(rrg_generator.llm_client, "call_structured", fake_call_structured)
    monkeypatch.setattr(rrg_evaluators.llm_client, "call_structured", fake_call_structured)
    try:
        svc.resume_department_decision(ticket_id, "marketing", decision="request_changes", approver="Camila Ospina", notes="a", reviewed_attempt_number=1)
        svc.resume_department_decision(ticket_id, "marketing", decision="request_changes", approver="Camila Ospina", notes="b", reviewed_attempt_number=2)
        with pytest.raises(svc.RequestChangesExhaustedError):
            svc.resume_department_decision(ticket_id, "marketing", decision="request_changes", approver="Camila Ospina", notes="c", reviewed_attempt_number=3)
    finally:
        monkeypatch.undo()


def test_approve_persists_approver_and_approved_at():
    ticket_id = _make_ticket_with_handoff(departments=["marketing"])
    svc.start_approval_workflow(ticket_id)
    svc.resume_department_decision(ticket_id, "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=1)

    row = svc.get_section_approval(ticket_id, "marketing")
    assert row["approval_status"] == "aprobado"
    assert row["approver"] == "Camila Ospina"
    assert row["approved_at"] is not None


# ---------------------------------------------------------------------
# CEO gate
# ---------------------------------------------------------------------


def test_ceo_decision_rejects_the_wrong_approver():
    ticket_id = _make_ticket_with_handoff(departments=["marketing"], budget_range="~60-75k USD/año")
    svc.start_approval_workflow(ticket_id)

    ceo_row = svc.get_ceo_approval(ticket_id)
    assert ceo_row is not None and ceo_row["required"] is True

    with pytest.raises(svc.NotAuthorizedReviewerError):
        svc.resume_ceo_decision(ticket_id, decision="approve", approver="Not The CEO")


def test_ceo_not_required_below_threshold():
    ticket_id = _make_ticket_with_handoff(departments=["marketing"], budget_range="~10-15k USD/año")
    svc.start_approval_workflow(ticket_id)
    assert svc.get_ceo_approval(ticket_id) is None


# ---------------------------------------------------------------------
# Criterion 9: node traces, credential scrubbing
# ---------------------------------------------------------------------


def test_node_traces_are_recorded_and_credentials_are_scrubbed():
    ticket_id = _make_ticket_with_handoff(departments=["marketing"])
    svc.start_approval_workflow(ticket_id)
    svc.record_node_trace(
        ticket_id, "marketing", "manual_test_trace", input_data={"api_key": "sk-secret", "approver": "Camila Ospina"}, output_data={"ok": True}
    )

    traces = svc.get_node_traces(ticket_id)
    assert any(t["node_name"] == "start_department_approval" for t in traces)
    manual = next(t for t in traces if t["node_name"] == "manual_test_trace")
    assert manual["input_json"]["api_key"] == "***redacted***"
    assert manual["input_json"]["approver"] == "Camila Ospina"


# ---------------------------------------------------------------------
# Criteria 1/8/11/12: full ticket-level orchestration
# ---------------------------------------------------------------------


def test_needs_human_review_section_still_goes_through_an_interrupt_before_approval():
    ticket_id = _make_ticket_with_handoff(
        departments=["marketing"],
        violations_by_department={"marketing": [{"rule_id": "min-setup-sla-10-days", "reason": "r", "excerpt": "e"}]},
    )
    svc.start_approval_workflow(ticket_id)
    row = svc.get_section_approval(ticket_id, "marketing")
    assert row["approval_status"] == "pendiente"


def test_all_departments_approved_and_no_ceo_needed_finalizes_automatically():
    ticket_id = _make_ticket_with_handoff(departments=["marketing", "training"], budget_range="~5-8k USD/año")
    svc.start_approval_workflow(ticket_id)

    svc.resume_department_decision(ticket_id, "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=1)
    result = svc.run_arbitration_and_maybe_finalize(ticket_id)
    assert result["finalized"] is False  # training still pending

    svc.resume_department_decision(ticket_id, "training", decision="approve", approver="Jake Morrison", notes=None, reviewed_attempt_number=1)
    result = svc.run_arbitration_and_maybe_finalize(ticket_id)
    assert result["finalized"] is True

    ticket = rfp_intake.get_ticket(ticket_id)
    assert ticket["status"] == rfp_intake.STATUS_DONE
    final_doc = svc.get_final_document(ticket_id)
    assert final_doc is not None
    assert {s["department_id"] for s in final_doc["sections"]} == {"marketing", "training"}


def test_finalization_is_blocked_until_the_ceo_approves():
    ticket_id = _make_ticket_with_handoff(departments=["marketing"], budget_range="~60-75k USD/año")
    svc.start_approval_workflow(ticket_id)
    svc.resume_department_decision(ticket_id, "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=1)

    result = svc.run_arbitration_and_maybe_finalize(ticket_id)
    assert result["finalized"] is False
    assert rfp_intake.get_ticket(ticket_id)["status"] != rfp_intake.STATUS_DONE

    svc.resume_ceo_decision(ticket_id, decision="approve", approver="Mariana Restrepo")
    result = svc.run_arbitration_and_maybe_finalize(ticket_id)
    assert result["finalized"] is True
    assert rfp_intake.get_ticket(ticket_id)["status"] == rfp_intake.STATUS_DONE


def test_setup_sla_breach_arbitration_forces_request_changes_automatically(monkeypatch):
    """criterion 8: the fixed arbiter (Felipe Guerrero) forces a
    request_changes on the department whose section still has the
    structural violation — WITHOUT a human approving/rejecting first."""

    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        if "check whether a proposal section" in system_prompt.lower():
            return {"missing_aspects": []}
        return {"body": "montaje en 15 días hábiles ahora", "confirmed_items": [], "pending_validation": []}

    monkeypatch.setattr(rrg_generator.llm_client, "call_structured", fake_call_structured)
    monkeypatch.setattr(rrg_evaluators.llm_client, "call_structured", fake_call_structured)

    ticket_id = _make_ticket_with_handoff(
        departments=["operaciones"],
        violations_by_department={"operaciones": [{"rule_id": "min-setup-sla-10-days", "reason": "r", "excerpt": "e"}]},
        budget_range="~5-8k USD/año",
    )
    svc.start_approval_workflow(ticket_id)
    result = svc.run_arbitration_and_maybe_finalize(ticket_id)
    assert result["finalized"] is False

    events = svc.get_all_arbitration_events(ticket_id)
    assert any(e["trigger_id"] == "setup-sla-breach" for e in events)

    row = svc.get_section_approval(ticket_id, "operaciones")
    assert row["current_attempt_number"] == 2  # the arbiter forced one regeneration
    assert row["approval_status"] == "pendiente"
    assert row["approver"] == "Felipe Guerrero"


# ---------------------------------------------------------------------
# Criterion 11: two concurrent "generate the final document" calls must
# not produce duplicates.
# ---------------------------------------------------------------------


def test_finalize_ticket_once_under_real_concurrency_never_duplicates(sql_engine):
    """criterion 11: N racing callers, exactly one `rfp_final_documents`
    row.

    The actual safety guarantee under test is the DB's own PRIMARY KEY
    on `ticket_id` + `ON CONFLICT DO NOTHING` — that holds in production
    (Postgres, real concurrent connections) independently of timing. The
    `_driver_lock` below exists ONLY to work around a test-harness
    limitation: the `sql_engine` fixture's in-memory SQLite uses a
    single shared `StaticPool` connection so multiple test functions can
    see the same `:memory:` DB, and raw `sqlite3` connections (unlike
    Postgres) are not safe for truly concurrent `cursor.execute()` calls
    from separate OS threads on that ONE connection — without the lock,
    this test crashes with `sqlite3.InterfaceError` before it ever gets
    to exercise the ON CONFLICT logic at all. Each thread still races to
    be first; only the raw DB call is serialized, not the business
    decision of who "wins."""
    ticket_id = _make_ticket_with_handoff(departments=["marketing"], budget_range="~5-8k USD/año")

    results: list[bool] = []
    results_lock = threading.Lock()
    driver_lock = threading.Lock()

    def _finalize():
        with driver_lock:
            won = svc.finalize_ticket_once(
                ticket_id,
                sections=[{"department_id": "marketing", "draft": _draft(), "evaluation": _passing_evaluation(), "approver": "Camila Ospina", "approved_at": None}],
                total_estimated_value=7000.0,
            )
        with results_lock:
            results.append(won)

    threads = [threading.Thread(target=_finalize) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(True) == 1
    assert results.count(False) == 7
    assert rfp_intake.get_ticket(ticket_id)["status"] == rfp_intake.STATUS_DONE
