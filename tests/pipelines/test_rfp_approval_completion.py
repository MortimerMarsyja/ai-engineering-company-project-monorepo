"""Milestone 9 Part 3 — RFP Approval & Completion pipeline tests.

Covers the LangGraph-level acceptance criteria directly against
data/pipelines/rfp_approval_completion/ (no DB, no Celery, no FastAPI —
see services/api/tests/test_rfp_approval_completion.py for the
persistence/CAS/concurrency-safety layer, and
tests/test_rfp_approval_completion_api.py for the HTTP layer).
"""

from __future__ import annotations

import sqlite3

import pytest
from rfp_approval_completion import arbitration, checkpointer, final_document, pipeline
from rfp_response_generation import evaluators, generator


@pytest.fixture(autouse=True)
def _isolated_checkpointer(tmp_path, monkeypatch):
    """Every test gets its own on-disk SQLite checkpoint file — real
    persistence, never shared across tests."""
    db_path = tmp_path / "checkpoints.sqlite"
    monkeypatch.setenv("RFP_APPROVAL_CHECKPOINT_DB_PATH", str(db_path))
    checkpointer.reset_checkpointer_for_tests()
    pipeline.reset_compiled_graphs_for_tests()
    yield
    checkpointer.reset_checkpointer_for_tests()
    pipeline.reset_compiled_graphs_for_tests()


def _draft(body: str = "borrador inicial") -> dict:
    return {"body": body, "confirmed_items": [], "pending_validation": []}


def _evaluation(*, overall_pass: bool = True, violations: list[dict] | None = None) -> dict:
    return {
        "readability": {"pass": True, "score": 8.0, "details": "ok"},
        "relevance": {"pass": True, "missing_aspects": []},
        "compliance": {"pass": overall_pass, "rule_ids": [], "violations": violations or []},
        "overall_pass": overall_pass,
        "feedback_for_generator": None,
    }


# ---------------------------------------------------------------------
# Criterion 1: every department passes through an interrupt before it
# can be considered approved — including a needs_human_review draft.
# ---------------------------------------------------------------------


def test_department_approval_interrupts_before_approved():
    result = pipeline.start_department_approval(
        "ticket-1",
        "marketing",
        key_aspects=["exclusividad"],
        open_questions=[],
        draft=_draft(),
        evaluation=_evaluation(),
        attempt_number=1,
    )
    assert result["is_pending_decision"] is True
    assert result["approval_status"] == "pendiente"


def test_needs_human_review_draft_also_goes_through_an_interrupt():
    """A section Part 2 exhausted (needs_human_review) still must pass
    through the SAME interrupt gate — it is not auto-approved just
    because it already has SOME evaluation attached."""
    result = pipeline.start_department_approval(
        "ticket-2",
        "operaciones",
        key_aspects=["volumen"],
        open_questions=["precio exacto"],
        draft=_draft("borrador que nunca pasó cumplimiento"),
        evaluation=_evaluation(overall_pass=False, violations=[{"rule_id": "min-setup-sla-10-days", "reason": "r", "excerpt": "e"}]),
        attempt_number=3,
    )
    assert result["is_pending_decision"] is True
    assert result["approval_status"] == "pendiente"


def test_approve_resumes_to_terminal_state():
    pipeline.start_department_approval(
        "ticket-3", "marketing", key_aspects=[], open_questions=[], draft=_draft(), evaluation=_evaluation(), attempt_number=1
    )
    result = pipeline.resume_department_approval(
        "ticket-3", "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=1
    )
    assert result["approval_status"] == "aprobado"
    assert result["is_pending_decision"] is False


def test_reject_resumes_to_terminal_state():
    pipeline.start_department_approval(
        "ticket-4", "training", key_aspects=[], open_questions=[], draft=_draft(), evaluation=_evaluation(), attempt_number=1
    )
    result = pipeline.resume_department_approval(
        "ticket-4", "training", decision="reject", approver="Jake Morrison", notes="no cumple", reviewed_attempt_number=1
    )
    assert result["approval_status"] == "rechazado"


# ---------------------------------------------------------------------
# Criterion 2: each interrupt pauses ONLY its own department's branch;
# another branch can advance; an approved section never re-runs when
# another branch is resumed.
# ---------------------------------------------------------------------


def test_interrupting_one_department_does_not_block_another():
    pipeline.start_department_approval(
        "ticket-5", "marketing", key_aspects=[], open_questions=[], draft=_draft(), evaluation=_evaluation(), attempt_number=1
    )
    # operaciones can start and reach its own interrupt independently —
    # marketing's pending interrupt has no bearing on it.
    result = pipeline.start_department_approval(
        "ticket-5", "operaciones", key_aspects=[], open_questions=[], draft=_draft(), evaluation=_evaluation(), attempt_number=1
    )
    assert result["is_pending_decision"] is True

    resumed_operaciones = pipeline.resume_department_approval(
        "ticket-5", "operaciones", decision="approve", approver="Felipe Guerrero", notes=None, reviewed_attempt_number=1
    )
    assert resumed_operaciones["approval_status"] == "aprobado"

    # marketing's own thread is untouched: still pendiente/pending.
    marketing_snapshot = pipeline.get_department_snapshot("ticket-5", "marketing")
    assert marketing_snapshot["approval_status"] == "pendiente"
    assert marketing_snapshot["is_pending_decision"] is True


def test_approved_section_does_not_re_run_when_polled_again():
    pipeline.start_department_approval(
        "ticket-6", "marketing", key_aspects=[], open_questions=[], draft=_draft("v1"), evaluation=_evaluation(), attempt_number=1
    )
    pipeline.resume_department_approval(
        "ticket-6", "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=1
    )
    # Calling start_department_approval AGAIN (e.g. a retried orchestration
    # call) must be a no-op read, not a re-run with a fresh seed state.
    result = pipeline.start_department_approval(
        "ticket-6", "marketing", key_aspects=[], open_questions=[], draft=_draft("v2-should-be-ignored"), evaluation=_evaluation(), attempt_number=99
    )
    assert result["approval_status"] == "aprobado"
    assert result["draft"]["body"] == "v1"
    assert result["attempt_number"] == 1


# ---------------------------------------------------------------------
# Criterion 3: persistent checkpointer — state and pending approval
# survive a process restart.
# ---------------------------------------------------------------------


def test_checkpoint_survives_a_simulated_process_restart(tmp_path, monkeypatch):
    db_path = tmp_path / "restart.sqlite"
    monkeypatch.setenv("RFP_APPROVAL_CHECKPOINT_DB_PATH", str(db_path))
    checkpointer.reset_checkpointer_for_tests()
    pipeline.reset_compiled_graphs_for_tests()

    pipeline.start_department_approval(
        "ticket-restart", "marketing", key_aspects=[], open_questions=[], draft=_draft("persisted"), evaluation=_evaluation(), attempt_number=1
    )

    # Simulate a process restart: drop every in-memory handle (singleton
    # checkpointer + compiled graphs + the sqlite3 connection itself) and
    # force the next call to open a brand-new connection against the
    # same file on disk.
    checkpointer.reset_checkpointer_for_tests()
    pipeline.reset_compiled_graphs_for_tests()
    assert db_path.exists()

    snapshot = pipeline.get_department_snapshot("ticket-restart", "marketing")
    assert snapshot is not None
    assert snapshot["is_pending_decision"] is True
    assert snapshot["draft"]["body"] == "persisted"

    # criterion 4: resume works post-restart, exactly like any other call.
    resumed = pipeline.resume_department_approval(
        "ticket-restart", "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=1
    )
    assert resumed["approval_status"] == "aprobado"


# ---------------------------------------------------------------------
# Criterion 7: a bounded request_changes loop; exhausting it keeps state
# and the next await_decision payload reports 0 remaining.
# ---------------------------------------------------------------------


def test_request_changes_regenerates_the_section(monkeypatch):
    calls = {"n": 0}

    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        calls["n"] += 1
        if "check whether a proposal section" in system_prompt.lower():
            return {"missing_aspects": []}
        return {"body": f"revisión {calls['n']}", "confirmed_items": [], "pending_validation": []}

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)
    monkeypatch.setattr(evaluators.llm_client, "call_structured", fake_call_structured)

    pipeline.start_department_approval(
        "ticket-7", "marketing", key_aspects=["x"], open_questions=[], draft=_draft("v1"), evaluation=_evaluation(), attempt_number=1
    )
    result = pipeline.resume_department_approval(
        "ticket-7", "marketing", decision="request_changes", approver="Camila Ospina", notes="agrega precio en COP", reviewed_attempt_number=1
    )
    assert result["is_pending_decision"] is True
    assert result["approval_status"] == "pendiente"
    assert result["attempt_number"] == 2
    assert result["request_changes_remaining"] == 1  # MAX_REQUEST_CHANGES_ITERATIONS=2, used 1


def test_request_changes_budget_is_exhausted_after_the_configured_max(monkeypatch):
    def fake_call_structured(*, system_prompt, user_prompt, **kwargs):
        if "check whether a proposal section" in system_prompt.lower():
            return {"missing_aspects": []}
        return {"body": "revisión", "confirmed_items": [], "pending_validation": []}

    monkeypatch.setattr(generator.llm_client, "call_structured", fake_call_structured)
    monkeypatch.setattr(evaluators.llm_client, "call_structured", fake_call_structured)

    pipeline.start_department_approval(
        "ticket-8", "marketing", key_aspects=[], open_questions=[], draft=_draft(), evaluation=_evaluation(), attempt_number=1
    )
    pipeline.resume_department_approval("ticket-8", "marketing", decision="request_changes", approver="Camila Ospina", notes="a", reviewed_attempt_number=1)
    result = pipeline.resume_department_approval("ticket-8", "marketing", decision="request_changes", approver="Camila Ospina", notes="b", reviewed_attempt_number=2)

    assert result["request_changes_remaining"] == 0
    assert result["is_pending_decision"] is True  # still needs a human decision — only approve/reject now
    assert result["approval_status"] == "pendiente"


# ---------------------------------------------------------------------
# Criterion 8: arbitration — deterministic triggers over structured
# state, fixed (non-LLM) arbiters.
# ---------------------------------------------------------------------


def test_setup_sla_breach_trigger_fires_from_a_structured_compliance_violation():
    sections = {
        "operaciones": {
            "draft": _draft("montaje en 5 días"),
            "evaluation": _evaluation(overall_pass=False, violations=[{"rule_id": "min-setup-sla-10-days", "reason": "r", "excerpt": "e"}]),
        },
        "marketing": {"draft": _draft("ok"), "evaluation": _evaluation()},
    }
    triggers = arbitration.detect_triggers(sections, estimated_annual_value=None, ceo_required=False, ceo_status="pendiente")
    [trigger] = [t for t in triggers if t.trigger_id == "setup-sla-breach"]
    assert trigger.arbiter == "Felipe Guerrero"
    assert trigger.affected_department_ids == ("operaciones",)


def test_no_setup_sla_trigger_when_no_section_has_that_violation():
    sections = {"marketing": {"draft": _draft("ok"), "evaluation": _evaluation()}}
    triggers = arbitration.detect_triggers(sections, estimated_annual_value=None, ceo_required=False, ceo_status="pendiente")
    assert not any(t.trigger_id == "setup-sla-breach" for t in triggers)


def test_cost_vs_feasibility_trigger_fires_when_cost_exceeds_price():
    sections = {
        "procurement": {"draft": _draft("Costo estimado: USD 80 por evento."), "evaluation": _evaluation()},
        "operaciones": {"draft": _draft("Precio: USD 50 por evento."), "evaluation": _evaluation()},
    }
    triggers = arbitration.detect_triggers(sections, estimated_annual_value=None, ceo_required=False, ceo_status="pendiente")
    [trigger] = [t for t in triggers if t.trigger_id == "cost-vs-feasibility"]
    assert trigger.arbiter == "Camila Ospina"


def test_cost_vs_feasibility_does_not_fire_when_price_covers_cost():
    sections = {
        "procurement": {"draft": _draft("Costo estimado: USD 30 por evento."), "evaluation": _evaluation()},
        "operaciones": {"draft": _draft("Precio: USD 50 por evento."), "evaluation": _evaluation()},
    }
    triggers = arbitration.detect_triggers(sections, estimated_annual_value=None, ceo_required=False, ceo_status="pendiente")
    assert not any(t.trigger_id == "cost-vs-feasibility" for t in triggers)


def test_ceo_threshold_trigger_fires_above_50k_while_pending():
    triggers = arbitration.detect_triggers({}, estimated_annual_value=75_000.0, ceo_required=True, ceo_status="pendiente")
    [trigger] = [t for t in triggers if t.trigger_id == "ceo-threshold"]
    assert trigger.arbiter == "Mariana Restrepo"


def test_ceo_threshold_does_not_fire_once_ceo_already_approved():
    triggers = arbitration.detect_triggers({}, estimated_annual_value=75_000.0, ceo_required=True, ceo_status="aprobado")
    assert not any(t.trigger_id == "ceo-threshold" for t in triggers)


# ---------------------------------------------------------------------
# CEO gate — its own independent thread.
# ---------------------------------------------------------------------


def test_ceo_gate_is_its_own_independent_thread_from_any_department():
    pipeline.start_department_approval(
        "ticket-9", "marketing", key_aspects=[], open_questions=[], draft=_draft(), evaluation=_evaluation(), attempt_number=1
    )
    ceo_result = pipeline.start_ceo_approval("ticket-9", estimated_annual_value=75_000.0)
    assert ceo_result["is_pending_decision"] is True

    resumed = pipeline.resume_ceo_approval("ticket-9", decision="approve", approver="Mariana Restrepo")
    assert resumed["approval_status"] == "aprobado"

    marketing_snapshot = pipeline.get_department_snapshot("ticket-9", "marketing")
    assert marketing_snapshot["approval_status"] == "pendiente"  # untouched by the CEO's own thread


# ---------------------------------------------------------------------
# Criterion 10: thread_id is derived from ticket_id (+ department for
# separate-checkpoint branches); two concurrent tickets are isolated.
# ---------------------------------------------------------------------


def test_thread_id_derivation():
    assert pipeline.department_thread_id("t1", "marketing") == "t1:marketing"
    assert pipeline.ceo_thread_id("t1") == "t1:ceo"


def test_two_concurrent_tickets_do_not_share_state():
    pipeline.start_department_approval(
        "ticket-A", "marketing", key_aspects=[], open_questions=[], draft=_draft("A"), evaluation=_evaluation(), attempt_number=1
    )
    pipeline.start_department_approval(
        "ticket-B", "marketing", key_aspects=[], open_questions=[], draft=_draft("B"), evaluation=_evaluation(), attempt_number=1
    )
    pipeline.resume_department_approval(
        "ticket-A", "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=1
    )

    snapshot_a = pipeline.get_department_snapshot("ticket-A", "marketing")
    snapshot_b = pipeline.get_department_snapshot("ticket-B", "marketing")
    assert snapshot_a["approval_status"] == "aprobado"
    assert snapshot_b["approval_status"] == "pendiente"
    assert snapshot_b["draft"]["body"] == "B"


# ---------------------------------------------------------------------
# Final document synthesis (pure function; concurrency-safety for
# criterion 11 is tested at the service layer).
# ---------------------------------------------------------------------


def test_parse_estimated_annual_value_reads_the_upper_bound_of_a_range():
    assert final_document.parse_estimated_annual_value("~60-75k USD/año") == 75_000.0


def test_parse_estimated_annual_value_returns_none_when_unparseable():
    assert final_document.parse_estimated_annual_value(None) is None
    assert final_document.parse_estimated_annual_value("a definir con el cliente") is None


def test_synthesize_final_document_merges_approved_sections():
    doc = final_document.synthesize_final_document(
        "ticket-10",
        approved_sections=[{"department_id": "marketing", "body": "ok"}],
        budget_range="~60-75k USD/año",
    )
    assert doc.ticket_id == "ticket-10"
    assert doc.total_estimated_value == 75_000.0
    assert doc.sections == [{"department_id": "marketing", "body": "ok"}]
    assert doc.generated_at
