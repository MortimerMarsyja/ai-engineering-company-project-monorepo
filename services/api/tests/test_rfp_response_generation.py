"""Controlled tests for the RFP Response Generation persistence layer
(app/services/rfp_response_generation.py) and its status-mapping
extension to app/services/rfp_intake.py — Milestone 9 Part 2.

Uses the `sql_engine` fixture (real DDL/CRUD round-trip against SQLite),
same convention as test_rfp_intake.py / test_agent_memory.py.
"""

from __future__ import annotations

import pytest

from app.services import rfp_intake, rfp_response_generation

pytestmark = pytest.mark.usefixtures("sql_engine")


def _make_ticket() -> str:
    return rfp_intake.create_ticket(
        raw_pdf_path="data/raw/rfp_intake/t/request.pdf",
        original_filename="request.pdf",
        created_by=None,
    )


def test_status_mapping_covers_every_part2_and_part3_state():
    for db_status, api_status in [
        (rfp_intake.STATUS_DRAFTING, "drafting"),
        (rfp_intake.STATUS_UNDER_EVALUATION, "under_evaluation"),
        (rfp_intake.STATUS_NEEDS_HUMAN_REVIEW, "needs_human_review"),
        (rfp_intake.STATUS_AWAITING_APPROVAL, "waiting_for_approval"),
        (rfp_intake.STATUS_DONE, "done"),
    ]:
        assert rfp_intake.API_STATUS_BY_DB_STATUS[db_status] == api_status


def test_set_phase_status_updates_the_shared_ticket_status():
    ticket_id = _make_ticket()
    rfp_response_generation.set_phase_status(ticket_id, "drafting")
    assert rfp_intake.get_ticket(ticket_id)["status"] == rfp_intake.STATUS_DRAFTING

    rfp_response_generation.set_phase_status(ticket_id, "under_evaluation")
    assert rfp_intake.get_ticket(ticket_id)["status"] == rfp_intake.STATUS_UNDER_EVALUATION


def test_retried_attempt_write_overwrites_not_duplicates():
    """Same idempotency convention as test_rfp_intake.py's department
    section test, but at the (ticket, department, attempt_number)
    granularity: a retried write for the SAME attempt_number must
    overwrite, never duplicate."""
    ticket_id = _make_ticket()

    rfp_response_generation.record_section_attempt(
        ticket_id,
        department_id="marketing",
        attempt_number=1,
        draft_content={"body": "first", "confirmed_items": [], "pending_validation": []},
        readability={"pass": True, "score": 8.0, "details": "ok"},
        relevance={"pass": False, "missing_aspects": ["x"]},
        compliance={"pass": True, "rule_ids": ["no-competitor-names"], "violations": []},
        overall_pass=False,
        feedback_for_generator="fix x",
    )
    # Retry of the SAME attempt (e.g. a Celery task re-run mid-write).
    rfp_response_generation.record_section_attempt(
        ticket_id,
        department_id="marketing",
        attempt_number=1,
        draft_content={"body": "first, corrected", "confirmed_items": [], "pending_validation": []},
        readability={"pass": True, "score": 8.0, "details": "ok"},
        relevance={"pass": True, "missing_aspects": []},
        compliance={"pass": True, "rule_ids": ["no-competitor-names"], "violations": []},
        overall_pass=True,
        feedback_for_generator=None,
    )

    attempts = rfp_response_generation.get_section_attempts(ticket_id, "marketing")
    assert len(attempts) == 1
    assert attempts[0]["draft_content"]["body"] == "first, corrected"
    assert attempts[0]["overall_pass"] is True


def test_two_attempts_for_the_same_section_are_both_kept():
    ticket_id = _make_ticket()
    for attempt_number, passed in ((1, False), (2, True)):
        rfp_response_generation.record_section_attempt(
            ticket_id,
            department_id="operaciones",
            attempt_number=attempt_number,
            draft_content={"body": f"draft {attempt_number}", "confirmed_items": [], "pending_validation": []},
            readability={"pass": True, "score": 8.0, "details": "ok"},
            relevance={"pass": True, "missing_aspects": []},
            compliance={"pass": passed, "rule_ids": [], "violations": []},
            overall_pass=passed,
            feedback_for_generator=None if passed else "fix compliance",
        )

    attempts = rfp_response_generation.get_section_attempts(ticket_id, "operaciones")
    assert [a["attempt_number"] for a in attempts] == [1, 2]
    assert attempts[0]["overall_pass"] is False
    assert attempts[1]["overall_pass"] is True


def test_handoff_distinguishes_approved_from_needs_human_review_sections():
    ticket_id = _make_ticket()
    sections = [
        {
            "department_id": "marketing",
            "status": "approved",
            "attempts_used": 1,
            "final_draft": {"body": "ok", "confirmed_items": [], "pending_validation": []},
            "final_evaluation": {
                "readability": {"pass": True, "score": 8.0, "details": "ok"},
                "relevance": {"pass": True, "missing_aspects": []},
                "compliance": {"pass": True, "rule_ids": [], "violations": []},
                "overall_pass": True,
                "feedback_for_generator": None,
            },
        },
        {
            "department_id": "operaciones",
            "status": "needs_human_review",
            "attempts_used": 3,
            "final_draft": {"body": "still failing", "confirmed_items": [], "pending_validation": []},
            "final_evaluation": {
                "readability": {"pass": True, "score": 8.0, "details": "ok"},
                "relevance": {"pass": True, "missing_aspects": []},
                "compliance": {
                    "pass": False,
                    "rule_ids": ["no-competitor-names"],
                    "violations": [{"rule_id": "no-competitor-names", "reason": "r", "excerpt": "e"}],
                },
                "overall_pass": False,
                "feedback_for_generator": "fix competitor mention",
            },
        },
    ]

    rfp_response_generation.save_response_handoff_and_finalize(
        ticket_id, sections=sections, ticket_status=rfp_intake.STATUS_NEEDS_HUMAN_REVIEW
    )

    ticket = rfp_intake.get_ticket(ticket_id)
    assert ticket["status"] == rfp_intake.STATUS_NEEDS_HUMAN_REVIEW

    handoff = rfp_response_generation.get_response_handoff(ticket_id)
    by_department = {s["department_id"]: s for s in handoff["sections"]}
    assert by_department["marketing"]["status"] == "approved"
    assert by_department["operaciones"]["status"] == "needs_human_review"
    # Sales can tell a provisional section apart without re-deriving
    # anything: the status is right there, and the failing evaluation
    # detail survives into the handoff.
    assert by_department["operaciones"]["final_evaluation"]["feedback_for_generator"] == "fix competitor mention"


def test_retried_handoff_write_overwrites_not_duplicates():
    ticket_id = _make_ticket()
    base_section = {
        "department_id": "marketing",
        "status": "approved",
        "attempts_used": 1,
        "final_draft": {"body": "v1", "confirmed_items": [], "pending_validation": []},
        "final_evaluation": {
            "readability": {"pass": True, "score": 8.0, "details": "ok"},
            "relevance": {"pass": True, "missing_aspects": []},
            "compliance": {"pass": True, "rule_ids": [], "violations": []},
            "overall_pass": True,
            "feedback_for_generator": None,
        },
    }
    rfp_response_generation.save_response_handoff_and_finalize(
        ticket_id, sections=[base_section], ticket_status=rfp_intake.STATUS_AWAITING_APPROVAL
    )
    updated_section = {**base_section, "final_draft": {**base_section["final_draft"], "body": "v2"}}
    rfp_response_generation.save_response_handoff_and_finalize(
        ticket_id, sections=[updated_section], ticket_status=rfp_intake.STATUS_AWAITING_APPROVAL
    )

    handoff = rfp_response_generation.get_response_handoff(ticket_id)
    assert len(handoff["sections"]) == 1
    assert handoff["sections"][0]["final_draft"]["body"] == "v2"
    assert rfp_intake.get_ticket(ticket_id)["status"] == rfp_intake.STATUS_AWAITING_APPROVAL
