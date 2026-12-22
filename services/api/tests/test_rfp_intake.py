"""Controlled idempotency test for the RFP Intake persistence layer
(app/services/rfp_intake.py), per docs/designs/rfp-intake.md §3/§17.

This is deliberately NOT "upload the same PDF twice" — that creates two
distinct tickets (one per upload request) and proves nothing about
retry-safety. A real retry is the SAME ticket_id going through
upsert_department_section()/save_handoff_and_complete() a second time
(e.g. a Celery task re-run after a transient failure) — that is what
must never duplicate a row. Uses the `sql_engine` fixture (real DDL/CRUD
round-trip against SQLite), same convention as test_agent_memory.py.
"""

from __future__ import annotations

import pytest

from app.services import rfp_intake

pytestmark = pytest.mark.usefixtures("sql_engine")


def test_retried_department_section_write_overwrites_not_duplicates():
    ticket_id = rfp_intake.create_ticket(
        raw_pdf_path="data/raw/rfp_intake/t1/request.pdf",
        original_filename="request.pdf",
        created_by=None,
    )

    rfp_intake.upsert_department_section(
        ticket_id,
        department_id="operaciones",
        key_aspects=["first attempt key aspect"],
        open_questions=["¿Qué volumen se espera?"],
    )
    # Simulate a retry of the SAME ticket's SAME department worker (e.g.
    # the Celery task re-running after a transient crash) — not a second
    # upload, a second write for the one ticket already created above.
    rfp_intake.upsert_department_section(
        ticket_id,
        department_id="operaciones",
        key_aspects=["second attempt key aspect, corrected"],
        open_questions=[],
    )

    sections = rfp_intake.get_department_sections(ticket_id)
    assert len(sections) == 1
    assert sections[0]["key_aspects"] == ["second attempt key aspect, corrected"]
    assert sections[0]["open_questions"] == []


def test_retried_handoff_write_overwrites_not_duplicates_and_stays_complete():
    ticket_id = rfp_intake.create_ticket(
        raw_pdf_path="data/raw/rfp_intake/t2/request.pdf",
        original_filename="request.pdf",
        created_by=None,
    )
    rfp_intake.upsert_department_section(
        ticket_id, department_id="marketing", key_aspects=["brand terms"], open_questions=[]
    )

    rfp_intake.save_handoff_and_complete(
        ticket_id,
        departments_involved=["marketing"],
        summary="first synthesis",
        open_questions_by_department=[{"department_id": "marketing", "questions": []}],
    )
    # Retry: the same ticket's handoff write runs again (e.g. task
    # re-enqueued) — must overwrite the single row, never insert a
    # second one, and the ticket must remain intake_complete throughout.
    rfp_intake.save_handoff_and_complete(
        ticket_id,
        departments_involved=["marketing", "operaciones"],
        summary="second synthesis, corrected",
        open_questions_by_department=[
            {"department_id": "marketing", "questions": []},
            {"department_id": "operaciones", "questions": ["¿Qué volumen se espera?"]},
        ],
    )

    handoff = rfp_intake.get_handoff(ticket_id)
    assert handoff["summary"] == "second synthesis, corrected"
    assert handoff["departments_involved"] == ["marketing", "operaciones"]

    ticket = rfp_intake.get_ticket(ticket_id)
    assert ticket["status"] == rfp_intake.STATUS_COMPLETE


def test_two_separate_uploads_of_the_same_pdf_create_two_independent_tickets():
    """The counter-case the user flagged: re-uploading the same file is
    NOT a retry of one ticket — it is two unrelated tickets, each with
    its own row, each independently idempotent. Confirms the two
    scenarios are not conflated."""
    first_ticket_id = rfp_intake.create_ticket(
        raw_pdf_path="data/raw/rfp_intake/a/request.pdf",
        original_filename="request.pdf",
        created_by=None,
    )
    second_ticket_id = rfp_intake.create_ticket(
        raw_pdf_path="data/raw/rfp_intake/b/request.pdf",
        original_filename="request.pdf",
        created_by=None,
    )

    assert first_ticket_id != second_ticket_id

    rfp_intake.upsert_department_section(
        first_ticket_id, department_id="marketing", key_aspects=["a"], open_questions=[]
    )
    rfp_intake.upsert_department_section(
        second_ticket_id, department_id="marketing", key_aspects=["b"], open_questions=[]
    )

    assert len(rfp_intake.get_department_sections(first_ticket_id)) == 1
    assert len(rfp_intake.get_department_sections(second_ticket_id)) == 1
