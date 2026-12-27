"""The only module that reads/writes `rfp_section_drafts` and
`rfp_response_handoffs` (Milestone 9 Part 2) — same "only this module
touches these tables" convention as app/services/rfp_intake.py. See
docs/designs/rfp-response-generation.md and
supabase/migrations/20261223090000_add_rfp_response_generation_tables.sql.

Exception to that convention, stated explicitly: this module ALSO
updates `rfp_tickets.status` directly (importing `rfp_tickets_table` from
app.models.rfp_intake_storage) for the four Part 2/3 states
(drafting/under_evaluation/needs_human_review/awaiting_approval) —
app.services.rfp_intake remains the single source of truth for the
STATUS CONSTANTS and the DB<->API mapping (see its module docstring),
but Part 1's module has no reason to know about Part 2's states, so the
narrow status-only UPDATE statements for those four values live here
instead, right next to the code that actually produces them.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session

from app.core.database import engine
from app.models.rfp_intake_storage import rfp_tickets_table
from app.models.rfp_response_generation_storage import (
    rfp_response_handoffs_table,
    rfp_section_drafts_table,
)
from app.services.rfp_intake import STATUS_DRAFTING, STATUS_UNDER_EVALUATION

_PHASE_TO_DB_STATUS = {
    "drafting": STATUS_DRAFTING,
    "under_evaluation": STATUS_UNDER_EVALUATION,
}


def _get_session() -> Session:
    return Session(engine)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def set_phase_status(ticket_id: str, phase: Literal["drafting", "under_evaluation"]) -> None:
    """Called from the orchestrator's `on_phase_change` callback (see
    data/pipelines/rfp_response_generation/orchestrator.py) at the start
    of every generation/evaluation step — this is what makes
    `drafting`/`under_evaluation` an OBSERVABLE ticket state while the
    generator<->evaluator cycle runs, not just an internal detail."""
    with _get_session() as db:
        db.execute(
            update(rfp_tickets_table)
            .where(rfp_tickets_table.c.id == ticket_id)
            .values(status=_PHASE_TO_DB_STATUS[phase], updated_at=_now())
        )
        db.commit()


def record_section_attempt(
    ticket_id: str,
    *,
    department_id: str,
    attempt_number: int,
    draft_content: dict[str, Any],
    readability: dict[str, Any],
    relevance: dict[str, Any],
    compliance: dict[str, Any],
    overall_pass: bool,
    feedback_for_generator: str | None,
) -> None:
    """§4's idempotency requirement applied at the attempt level: a retry
    of the SAME (ticket_id, department_id, attempt_number) overwrites the
    row via ON CONFLICT DO UPDATE instead of creating a duplicate,
    backed by the unique index in app/models/rfp_response_generation_storage.py."""
    statement = pg_insert(rfp_section_drafts_table).values(
        id=str(uuid.uuid4()),
        ticket_id=ticket_id,
        department_id=department_id,
        attempt_number=attempt_number,
        draft_content=json.dumps(draft_content),
        readability_pass=readability["pass"],
        readability_score=readability["score"],
        readability_details=json.dumps({"text": readability["details"]}),
        relevance_pass=relevance["pass"],
        relevance_missing_aspects=json.dumps(relevance["missing_aspects"]),
        compliance_pass=compliance["pass"],
        compliance_rule_ids=json.dumps(compliance["rule_ids"]),
        compliance_violations=json.dumps(compliance["violations"]),
        overall_pass=overall_pass,
        feedback_for_generator=feedback_for_generator,
        created_at=_now(),
    )
    statement = statement.on_conflict_do_update(
        index_elements=["ticket_id", "department_id", "attempt_number"],
        set_={
            "draft_content": statement.excluded.draft_content,
            "readability_pass": statement.excluded.readability_pass,
            "readability_score": statement.excluded.readability_score,
            "readability_details": statement.excluded.readability_details,
            "relevance_pass": statement.excluded.relevance_pass,
            "relevance_missing_aspects": statement.excluded.relevance_missing_aspects,
            "compliance_pass": statement.excluded.compliance_pass,
            "compliance_rule_ids": statement.excluded.compliance_rule_ids,
            "compliance_violations": statement.excluded.compliance_violations,
            "overall_pass": statement.excluded.overall_pass,
            "feedback_for_generator": statement.excluded.feedback_for_generator,
            "created_at": statement.excluded.created_at,
        },
    )
    with _get_session() as db:
        db.execute(statement)
        db.commit()


def _decode_attempt_row(row: Any) -> dict[str, Any]:
    data = dict(row._mapping)
    data["draft_content"] = json.loads(data["draft_content"])
    data["readability_details"] = json.loads(data["readability_details"])
    data["relevance_missing_aspects"] = json.loads(data["relevance_missing_aspects"])
    data["compliance_rule_ids"] = json.loads(data["compliance_rule_ids"])
    data["compliance_violations"] = json.loads(data["compliance_violations"])
    return data


def get_section_attempts(ticket_id: str, department_id: str) -> list[dict[str, Any]]:
    with _get_session() as db:
        rows = db.execute(
            select(rfp_section_drafts_table)
            .where(
                rfp_section_drafts_table.c.ticket_id == ticket_id,
                rfp_section_drafts_table.c.department_id == department_id,
            )
            .order_by(rfp_section_drafts_table.c.attempt_number)
        ).all()
        return [_decode_attempt_row(row) for row in rows]


def save_response_handoff_and_finalize(
    ticket_id: str,
    *,
    sections: list[dict[str, Any]],
    ticket_status: Literal["needs_human_review", "esperando_aprobación"],
) -> None:
    """§4: persists the Part 2 -> Part 3 handoff AND transitions the
    ticket's status in the SAME transaction (same "a crash between the
    two writes can never leave them inconsistent" guarantee Part 1's
    save_handoff_and_complete already gives). Idempotent: ON CONFLICT
    (ticket_id) DO UPDATE, same as Part 1's rfp_handoffs."""
    statement = pg_insert(rfp_response_handoffs_table).values(
        ticket_id=ticket_id,
        sections=json.dumps(sections),
        created_at=_now(),
    )
    statement = statement.on_conflict_do_update(
        index_elements=["ticket_id"],
        set_={"sections": statement.excluded.sections},
    )
    with _get_session() as db:
        db.execute(statement)
        db.execute(
            update(rfp_tickets_table)
            .where(rfp_tickets_table.c.id == ticket_id)
            .values(status=ticket_status, updated_at=_now())
        )
        db.commit()


def get_response_handoff(ticket_id: str) -> dict[str, Any] | None:
    with _get_session() as db:
        row = db.execute(
            select(rfp_response_handoffs_table).where(rfp_response_handoffs_table.c.ticket_id == ticket_id)
        ).first()
        if row is None:
            return None
        data = dict(row._mapping)
        data["sections"] = json.loads(data["sections"])
        return data
