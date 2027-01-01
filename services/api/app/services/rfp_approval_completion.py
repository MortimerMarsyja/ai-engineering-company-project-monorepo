"""The only module that reads/writes `rfp_section_approvals`,
`rfp_ceo_approvals`, `rfp_arbitration_events`, `rfp_final_documents`, and
`rfp_node_traces` (Milestone 9 Part 3) — same "only this module touches
these tables" convention as app/services/rfp_response_generation.py.
See docs/designs/rfp-approval-completion.md and
supabase/migrations/20261230090000_add_rfp_approval_completion_tables.sql.

This module is the ONLY caller of data/pipelines/rfp_approval_completion/
pipeline.py from the API/Celery side — it glues the LangGraph graphs'
interrupt/resume cycle to this app's relational, API-visible status
(exactly the same split Part 2 has between its orchestrator and
app/services/rfp_response_generation.py).

Criterion 5's "una decisión obsoleta no debe afectar al borrador
vigente" is enforced as a real compare-and-swap at the SQL layer in
`_cas_update_section_approval`/`_cas_update_ceo_approval`: an UPDATE
anchored to the exact `current_attempt_number`/`approval_status` the
caller last saw, `RETURNING id`. Zero rows back means stale — same
pattern docs/designs/agent-memory.md §3.7 already established for the
RAG agent's propose/approve layer, reused here rather than reinvented.
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session

from app.core.database import engine
from app.models.rfp_approval_completion_storage import (
    rfp_arbitration_events_table,
    rfp_ceo_approvals_table,
    rfp_final_documents_table,
    rfp_node_traces_table,
    rfp_section_approvals_table,
)
from app.models.rfp_intake_storage import rfp_tickets_table
from app.services.rfp_intake import STATUS_AWAITING_APPROVAL, STATUS_DONE

_PIPELINES_DIR = Path(__file__).resolve().parents[4] / "data" / "pipelines"


def _pipeline():
    """Dynamically imports data/pipelines/rfp_approval_completion/ (and
    rfp_response_generation/, which its request_changes loop reuses) —
    same sys.path trick as app/tasks/rfp_response_generation.py's own
    `_import_pipeline()`, centralized here since several functions in
    this module need it, not just one Celery task entry point."""
    import importlib

    if "rfp_approval_completion" in sys.modules:
        return sys.modules["rfp_approval_completion"].pipeline
    if str(_PIPELINES_DIR) not in sys.path:
        sys.path.insert(0, str(_PIPELINES_DIR))
    try:
        importlib.import_module("rfp_response_generation")
        importlib.import_module("rfp_approval_completion")
        return importlib.import_module("rfp_approval_completion.pipeline")
    finally:
        if str(_PIPELINES_DIR) in sys.path:
            sys.path.remove(str(_PIPELINES_DIR))


def _pipeline_config():
    _pipeline()  # ensures rfp_approval_completion is in sys.modules
    import importlib

    return importlib.import_module("rfp_approval_completion.config")


def _pipeline_arbitration():
    _pipeline()
    import importlib

    return importlib.import_module("rfp_approval_completion.arbitration")


def _pipeline_final_document():
    _pipeline()
    import importlib

    return importlib.import_module("rfp_approval_completion.final_document")

VALID_DECISIONS = ("approve", "reject", "request_changes")


class ApprovalWorkflowError(Exception):
    """Base class for Part 3 business-rule violations (never a 500 —
    the router maps these to 4xx)."""


class StaleDecisionError(ApprovalWorkflowError):
    """criterion 5: the caller's `reviewed_attempt_number`/approval
    snapshot no longer matches the current row — a concurrent decision
    (human or arbiter) already moved it."""


class NotAuthorizedReviewerError(ApprovalWorkflowError):
    """criterion 5: `approver` does not match the department's/CEO's
    named responsible per the briefing's §2.1/§6 roster."""


class RequestChangesExhaustedError(ApprovalWorkflowError):
    """criterion 7: no `request_changes` budget left — only approve/reject remain."""


def _get_session() -> Session:
    return Session(engine)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _scrub_for_trace(data: Any) -> Any:
    """Criterion 9: never let a credential-shaped key reach
    `rfp_node_traces` — recursively redacts any dict key containing
    token/password/secret/key/credential (case-insensitive)."""
    _SENSITIVE = ("token", "password", "secret", "credential", "api_key", "apikey")
    if isinstance(data, dict):
        return {
            k: ("***redacted***" if any(s in k.lower() for s in _SENSITIVE) else _scrub_for_trace(v))
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_scrub_for_trace(v) for v in data]
    return data


def record_node_trace(
    ticket_id: str, department_id: str | None, node_name: str, *, input_data: Any, output_data: Any
) -> None:
    with _get_session() as db:
        db.execute(
            rfp_node_traces_table.insert().values(
                id=str(uuid.uuid4()),
                ticket_id=ticket_id,
                department_id=department_id,
                node_name=node_name,
                input_json=json.dumps(_scrub_for_trace(input_data)),
                output_json=json.dumps(_scrub_for_trace(output_data)),
                created_at=_now(),
            )
        )
        db.commit()


def get_node_traces(ticket_id: str) -> list[dict]:
    with _get_session() as db:
        rows = db.execute(
            select(rfp_node_traces_table)
            .where(rfp_node_traces_table.c.ticket_id == ticket_id)
            .order_by(rfp_node_traces_table.c.created_at)
        ).all()
        return [
            {**dict(row._mapping), "input_json": json.loads(row._mapping["input_json"]), "output_json": json.loads(row._mapping["output_json"])}
            for row in rows
        ]


# ---------------------------------------------------------------------
# Department section approvals
# ---------------------------------------------------------------------


def ensure_section_approval_row(ticket_id: str, department_id: str, *, attempt_number: int) -> None:
    """Idempotent: a retried "start Part 3 for this department" call
    never duplicates or resets an already-existing row — ON CONFLICT DO
    NOTHING, since once this row exists the LangGraph thread (checked
    independently via pipeline.get_department_snapshot) is the source of
    truth for anything beyond its initial seed."""
    statement = pg_insert(rfp_section_approvals_table).values(
        id=str(uuid.uuid4()),
        ticket_id=ticket_id,
        department_id=department_id,
        approval_status="pendiente",
        current_attempt_number=attempt_number,
        request_changes_count=0,
        created_at=_now(),
        updated_at=_now(),
    )
    statement = statement.on_conflict_do_nothing(index_elements=["ticket_id", "department_id"])
    with _get_session() as db:
        db.execute(statement)
        db.commit()


def get_section_approval(ticket_id: str, department_id: str) -> dict | None:
    with _get_session() as db:
        row = db.execute(
            select(rfp_section_approvals_table).where(
                rfp_section_approvals_table.c.ticket_id == ticket_id,
                rfp_section_approvals_table.c.department_id == department_id,
            )
        ).first()
        return dict(row._mapping) if row is not None else None


def get_all_section_approvals(ticket_id: str) -> list[dict]:
    with _get_session() as db:
        rows = db.execute(
            select(rfp_section_approvals_table).where(rfp_section_approvals_table.c.ticket_id == ticket_id)
        ).all()
        return [dict(row._mapping) for row in rows]


def _cas_update_section_approval(
    ticket_id: str,
    department_id: str,
    *,
    expected_attempt_number: int,
    approval_status: str,
    current_attempt_number: int,
    request_changes_count: int,
    approver: str | None,
    decision_notes: str | None,
) -> bool:
    """Returns True iff the row was updated — False means
    `expected_attempt_number` was stale (criterion 5)."""
    approved_at = _now() if approval_status in ("aprobado", "rechazado") else None
    with _get_session() as db:
        result = db.execute(
            update(rfp_section_approvals_table)
            .where(
                rfp_section_approvals_table.c.ticket_id == ticket_id,
                rfp_section_approvals_table.c.department_id == department_id,
                rfp_section_approvals_table.c.current_attempt_number == expected_attempt_number,
            )
            .values(
                approval_status=approval_status,
                current_attempt_number=current_attempt_number,
                request_changes_count=request_changes_count,
                approver=approver,
                decision_notes=decision_notes,
                approved_at=approved_at,
                updated_at=_now(),
            )
        )
        db.commit()
        return result.rowcount > 0


def start_department_approval_and_persist(
    ticket_id: str,
    department_id: str,
    *,
    key_aspects: list[str],
    open_questions: list[str],
    draft: dict,
    evaluation: dict,
    attempt_number: int,
) -> dict:
    pipeline = _pipeline()

    ensure_section_approval_row(ticket_id, department_id, attempt_number=attempt_number)
    snapshot = pipeline.start_department_approval(
        ticket_id,
        department_id,
        key_aspects=key_aspects,
        open_questions=open_questions,
        draft=draft,
        evaluation=evaluation,
        attempt_number=attempt_number,
    )
    record_node_trace(
        ticket_id,
        department_id,
        "start_department_approval",
        input_data={"key_aspects": key_aspects, "open_questions": open_questions, "attempt_number": attempt_number},
        output_data=snapshot,
    )
    return snapshot


def validate_decision_preconditions(
    ticket_id: str,
    department_id: str,
    *,
    decision: str,
    approver: str,
    reviewed_attempt_number: int,
    skip_reviewer_check: bool = False,
) -> dict:
    """criterion 5: the permission/staleness/budget checks, factored out
    so the router can run them SYNCHRONOUSLY (cheap, DB-only) before
    returning 4xx to the caller immediately, instead of deferring an
    invalid request's failure into an opaque background task — same
    "router validates, task performs the pipeline mutation" split Parts
    1/2 already use. `resume_department_decision` re-runs this exact
    check right before mutating (defense against a decision landing
    between the router's check and the task actually running), so it is
    never the ONLY thing standing between a stale decision and the
    checkpoint. Returns the current row (callers that already validated
    don't need to re-fetch it)."""
    RESPONSIBLE_NAME_BY_DEPARTMENT = _pipeline_config().RESPONSIBLE_NAME_BY_DEPARTMENT

    if decision not in VALID_DECISIONS:
        raise ApprovalWorkflowError(f"Invalid decision: {decision!r}")

    row = get_section_approval(ticket_id, department_id)
    if row is None:
        raise ApprovalWorkflowError(f"Part 3 has not been started for department {department_id!r} on this ticket.")

    if not skip_reviewer_check:
        expected_name = RESPONSIBLE_NAME_BY_DEPARTMENT.get(department_id, "")
        if approver.strip().lower() != expected_name.strip().lower():
            raise NotAuthorizedReviewerError(
                f"{approver!r} is not the authorized reviewer for {department_id!r} (expected {expected_name!r})."
            )

    if row["approval_status"] != "pendiente":
        raise StaleDecisionError(f"Section {department_id!r} already reached a terminal decision ({row['approval_status']!r}).")

    if reviewed_attempt_number != row["current_attempt_number"]:
        raise StaleDecisionError(
            f"Reviewed attempt {reviewed_attempt_number} is stale — the current draft is attempt "
            f"{row['current_attempt_number']}. Reload the section and try again."
        )

    if decision == "request_changes" and row["request_changes_count"] >= _max_request_changes_iterations():
        raise RequestChangesExhaustedError(
            f"Department {department_id!r} has exhausted its request_changes budget — only approve/reject remain."
        )
    return row


def resume_department_decision(
    ticket_id: str,
    department_id: str,
    *,
    decision: Literal["approve", "reject", "request_changes"],
    approver: str,
    notes: str | None,
    reviewed_attempt_number: int,
    _skip_reviewer_check: bool = False,
) -> dict:
    """criterion 5: validates the decision, the reviewer's permission,
    and the exact draft version being reviewed before ever touching the
    LangGraph thread. `_skip_reviewer_check` is set ONLY by the
    arbitration node (run_arbitration_and_maybe_finalize) when it forces
    a `request_changes` as the fixed, non-LLM arbiter itself — never by
    an HTTP-facing caller."""
    pipeline = _pipeline()

    validate_decision_preconditions(
        ticket_id,
        department_id,
        decision=decision,
        approver=approver,
        reviewed_attempt_number=reviewed_attempt_number,
        skip_reviewer_check=_skip_reviewer_check,
    )

    snapshot = pipeline.resume_department_approval(
        ticket_id,
        department_id,
        decision=decision,
        approver=approver,
        notes=notes,
        reviewed_attempt_number=reviewed_attempt_number,
    )

    updated = _cas_update_section_approval(
        ticket_id,
        department_id,
        expected_attempt_number=reviewed_attempt_number,
        approval_status=snapshot["approval_status"],
        current_attempt_number=snapshot["attempt_number"],
        request_changes_count=snapshot["request_changes_count"],
        approver=approver,
        decision_notes=notes,
    )
    if not updated:
        # The LangGraph thread itself is the single-writer source of
        # truth (each thread_id only ever has one caller applying a
        # resume at a time in this app's own usage), so losing this CAS
        # after the graph already applied the decision would mean a
        # concurrent decision beat us to the SQL row between our
        # pre-check above and this write — surfaced honestly rather than
        # silently accepted.
        raise StaleDecisionError("A concurrent decision was already recorded for this department.")

    record_node_trace(
        ticket_id,
        department_id,
        "apply_decision",
        input_data={"decision": decision, "approver": approver, "notes": notes, "reviewed_attempt_number": reviewed_attempt_number},
        output_data=snapshot,
    )
    return snapshot


def _max_request_changes_iterations() -> int:
    return _pipeline_config().MAX_REQUEST_CHANGES_ITERATIONS


# ---------------------------------------------------------------------
# CEO gate
# ---------------------------------------------------------------------


def ensure_ceo_approval_row(ticket_id: str, *, required: bool, estimated_annual_value: float | None) -> None:
    statement = pg_insert(rfp_ceo_approvals_table).values(
        ticket_id=ticket_id,
        required=required,
        estimated_annual_value=estimated_annual_value,
        approval_status="pendiente",
        created_at=_now(),
        updated_at=_now(),
    )
    statement = statement.on_conflict_do_nothing(index_elements=["ticket_id"])
    with _get_session() as db:
        db.execute(statement)
        db.commit()


def get_ceo_approval(ticket_id: str) -> dict | None:
    with _get_session() as db:
        row = db.execute(select(rfp_ceo_approvals_table).where(rfp_ceo_approvals_table.c.ticket_id == ticket_id)).first()
        return dict(row._mapping) if row is not None else None


def resume_ceo_decision(ticket_id: str, *, decision: Literal["approve", "reject"], approver: str) -> dict:
    pipeline = _pipeline()
    CEO_NAME = _pipeline_config().CEO_NAME

    if decision not in ("approve", "reject"):
        raise ApprovalWorkflowError(f"Invalid CEO decision: {decision!r}")

    row = get_ceo_approval(ticket_id)
    if row is None:
        raise ApprovalWorkflowError("CEO approval has not been started for this ticket.")
    if approver.strip().lower() != CEO_NAME.strip().lower():
        raise NotAuthorizedReviewerError(f"{approver!r} is not the authorized CEO reviewer (expected {CEO_NAME!r}).")
    if row["approval_status"] != "pendiente":
        raise StaleDecisionError(f"CEO approval already reached a terminal decision ({row['approval_status']!r}).")

    snapshot = pipeline.resume_ceo_approval(ticket_id, decision=decision, approver=approver)

    with _get_session() as db:
        result = db.execute(
            update(rfp_ceo_approvals_table)
            .where(rfp_ceo_approvals_table.c.ticket_id == ticket_id, rfp_ceo_approvals_table.c.approval_status == "pendiente")
            .values(approval_status=snapshot["approval_status"], approver=approver, approved_at=_now(), updated_at=_now())
        )
        db.commit()
        if result.rowcount == 0:
            raise StaleDecisionError("A concurrent CEO decision was already recorded for this ticket.")

    record_node_trace(ticket_id, None, "ceo_apply_decision", input_data={"decision": decision, "approver": approver}, output_data=snapshot)
    return snapshot


# ---------------------------------------------------------------------
# Arbitration events
# ---------------------------------------------------------------------


def record_arbitration_event(ticket_id: str, trigger) -> None:
    with _get_session() as db:
        db.execute(
            rfp_arbitration_events_table.insert().values(
                id=str(uuid.uuid4()),
                ticket_id=ticket_id,
                trigger_id=trigger.trigger_id,
                arbiter=trigger.arbiter,
                reason=trigger.reason,
                affected_department_ids=json.dumps(list(trigger.affected_department_ids)),
                status="open",
                created_at=_now(),
            )
        )
        db.commit()


def get_open_arbitration_events(ticket_id: str) -> list[dict]:
    with _get_session() as db:
        rows = db.execute(
            select(rfp_arbitration_events_table).where(
                rfp_arbitration_events_table.c.ticket_id == ticket_id,
                rfp_arbitration_events_table.c.status == "open",
            )
        ).all()
        return [dict(row._mapping) for row in rows]


def get_all_arbitration_events(ticket_id: str) -> list[dict]:
    with _get_session() as db:
        rows = db.execute(
            select(rfp_arbitration_events_table)
            .where(rfp_arbitration_events_table.c.ticket_id == ticket_id)
            .order_by(rfp_arbitration_events_table.c.created_at)
        ).all()
        return [dict(row._mapping) for row in rows]


def resolve_arbitration_event(event_id: str) -> None:
    with _get_session() as db:
        db.execute(
            update(rfp_arbitration_events_table)
            .where(rfp_arbitration_events_table.c.id == event_id)
            .values(status="resolved", resolved_at=_now())
        )
        db.commit()


# ---------------------------------------------------------------------
# Final document (criterion 11)
# ---------------------------------------------------------------------


def get_final_document(ticket_id: str) -> dict | None:
    with _get_session() as db:
        row = db.execute(select(rfp_final_documents_table).where(rfp_final_documents_table.c.ticket_id == ticket_id)).first()
        if row is None:
            return None
        data = dict(row._mapping)
        data["sections"] = json.loads(data["sections"])
        return data


def finalize_ticket_once(ticket_id: str, *, sections: list[dict], total_estimated_value: float | None) -> bool:
    """Criterion 11/12: atomically inserts `rfp_final_documents`
    (PRIMARY KEY ticket_id, ON CONFLICT DO NOTHING — the DB itself is the
    single arbiter of "only once", not any Python-level lock) and, ONLY
    if this call's insert actually won, transitions the ticket to
    `terminado`. Returns True iff THIS call generated the document (a
    concurrent loser returns False and must not report success)."""
    statement = pg_insert(rfp_final_documents_table).values(
        ticket_id=ticket_id,
        sections=json.dumps(sections),
        total_estimated_value=total_estimated_value,
        generated_at=_now(),
    )
    statement = statement.on_conflict_do_nothing(index_elements=["ticket_id"])
    with _get_session() as db:
        result = db.execute(statement)
        won = result.rowcount > 0
        if won:
            db.execute(
                update(rfp_tickets_table)
                .where(rfp_tickets_table.c.id == ticket_id)
                .values(status=STATUS_DONE, updated_at=_now())
            )
        db.commit()
    if won:
        record_node_trace(ticket_id, None, "finalize_ticket", input_data={"sections": sections}, output_data={"status": STATUS_DONE})
    return won


# ---------------------------------------------------------------------
# Ticket-level orchestration — called from
# app/tasks/rfp_approval_completion.py
# ---------------------------------------------------------------------


def start_approval_workflow(ticket_id: str) -> dict:
    """Criterion 1/12: opens an interrupt for every active department's
    section (reading Part 2's handoff — including a `needs_human_review`
    one, which still must pass through the SAME gate) and sets the
    ticket to `esperando_aprobación` (API: `waiting_for_approval`) —
    whether it arrived here already in that status or via
    `needs_human_review`, Part 3 now owns it."""
    from app.services import rfp_intake, rfp_response_generation

    handoff = rfp_response_generation.get_response_handoff(ticket_id)
    if handoff is None:
        raise ApprovalWorkflowError("Part 2 has not produced a handoff for this ticket yet.")

    key_aspects_by_department = {s["department_id"]: s["key_aspects"] for s in rfp_intake.get_department_sections(ticket_id)}
    open_questions_by_department = {s["department_id"]: s["open_questions"] for s in rfp_intake.get_department_sections(ticket_id)}

    with _get_session() as db:
        db.execute(
            update(rfp_tickets_table)
            .where(rfp_tickets_table.c.id == ticket_id)
            .values(status=STATUS_AWAITING_APPROVAL, updated_at=_now())
        )
        db.commit()

    for section in handoff["sections"]:
        department_id = section["department_id"]
        start_department_approval_and_persist(
            ticket_id,
            department_id,
            key_aspects=key_aspects_by_department.get(department_id, []),
            open_questions=open_questions_by_department.get(department_id, []),
            draft=section["final_draft"],
            evaluation=section["final_evaluation"],
            attempt_number=section["attempts_used"],
        )

    return run_arbitration_and_maybe_finalize(ticket_id)


def run_arbitration_and_maybe_finalize(ticket_id: str) -> dict:
    """Criteria 8/11/12: re-checks every arbitration trigger against the
    LATEST known state of every department + the CEO gate, forces
    `request_changes` on whatever the fixed arbiter's resolution rule
    names (when that department's thread can still accept one — see the
    documented limitation below), and generates the final document
    exactly once IFF every required department has `aprobado` AND the
    CEO gate (if required) has `aprobado` AND no un-resolved
    cost-vs-feasibility/setup-sla-breach event remains open.

    Documented limitation: if a trigger implicates a department whose
    thread has ALREADY reached `aprobado` (a later department's edit, or
    the CEO gate, revealed the conflict only after that department's own
    human already approved), this function cannot retroactively reopen
    that LangGraph thread — Command(resume=...) only targets a thread
    still paused at an interrupt. The event is still recorded (status=
    open) and blocks finalization either way; resolving it requires a
    human to act through `resume_department_decision` with `reject`,
    which a caller can always do regardless of this function's own
    automatic forcing attempt."""
    from app.services import rfp_intake, rfp_response_generation

    arbitration_module = _pipeline_arbitration()
    final_document_module = _pipeline_final_document()
    pipeline = _pipeline()

    handoff = rfp_response_generation.get_response_handoff(ticket_id)
    if handoff is None:
        return {"finalized": False, "reason": "no_handoff"}
    required_department_ids = [s["department_id"] for s in handoff["sections"]]

    sections_by_department: dict[str, dict] = {}
    for department_id in required_department_ids:
        snapshot = pipeline.get_department_snapshot(ticket_id, department_id)
        if snapshot is not None:
            sections_by_department[department_id] = snapshot

    ticket = rfp_intake.get_ticket(ticket_id)
    estimated_annual_value = final_document_module.parse_estimated_annual_value(
        ticket["budget_range"] if ticket else None
    )
    ceo_required = (
        estimated_annual_value is not None and estimated_annual_value > _pipeline_config().CEO_APPROVAL_THRESHOLD_USD
    )

    ceo_row = get_ceo_approval(ticket_id)
    if ceo_required and ceo_row is None:
        ensure_ceo_approval_row(ticket_id, required=True, estimated_annual_value=estimated_annual_value)
        pipeline.start_ceo_approval(ticket_id, estimated_annual_value=estimated_annual_value)
        ceo_row = get_ceo_approval(ticket_id)
    ceo_status = ceo_row["approval_status"] if ceo_row else "pendiente"

    triggers = arbitration_module.detect_triggers(
        sections_by_department,
        estimated_annual_value=estimated_annual_value,
        ceo_required=ceo_required,
        ceo_status=ceo_status,
    )

    open_trigger_ids = {e["trigger_id"] for e in get_open_arbitration_events(ticket_id)}

    for trigger in triggers:
        if trigger.trigger_id in open_trigger_ids:
            continue
        record_arbitration_event(ticket_id, trigger)
        for department_id in trigger.affected_department_ids:
            approval = get_section_approval(ticket_id, department_id)
            if approval is None or approval["approval_status"] != "pendiente":
                continue
            if approval["request_changes_count"] >= _max_request_changes_iterations():
                continue
            try:
                resume_department_decision(
                    ticket_id,
                    department_id,
                    decision="request_changes",
                    approver=trigger.arbiter,
                    notes=trigger.forced_feedback,
                    reviewed_attempt_number=approval["current_attempt_number"],
                    _skip_reviewer_check=True,
                )
            except ApprovalWorkflowError:
                pass

    # Re-read EVERYTHING after any forcing above: a trigger recorded
    # earlier in THIS SAME call may already have been resolved by the
    # regeneration that call just forced (e.g. setup-sla-breach, fixed
    # in one round) — checking "is it still firing" against the
    # pre-forcing `triggers`/snapshots would otherwise leave that event
    # stuck `open` (and finalization wrongly blocked) for one whole
    # extra call. Found and fixed via the full-lifecycle E2E test
    # (criterion 15) — see
    # tests/test_rfp_e2e_full_lifecycle.py::test_full_lifecycle_needs_human_review_then_part3_request_changes_then_approve.
    sections_by_department = {}
    for department_id in required_department_ids:
        snapshot = pipeline.get_department_snapshot(ticket_id, department_id)
        if snapshot is not None:
            sections_by_department[department_id] = snapshot

    still_firing_triggers = arbitration_module.detect_triggers(
        sections_by_department,
        estimated_annual_value=estimated_annual_value,
        ceo_required=ceo_required,
        ceo_status=ceo_status,
    )
    still_firing_ids = {t.trigger_id for t in still_firing_triggers}
    for event in get_open_arbitration_events(ticket_id):
        if event["trigger_id"] not in still_firing_ids:
            resolve_arbitration_event(event["id"])

    approvals_by_department = {a["department_id"]: a for a in get_all_section_approvals(ticket_id)}
    all_approved = bool(required_department_ids) and all(
        approvals_by_department.get(d, {}).get("approval_status") == "aprobado" for d in required_department_ids
    )
    ceo_ok = (not ceo_required) or ceo_status == "aprobado"
    remaining_open = get_open_arbitration_events(ticket_id)
    no_open_blocking_events = not any(e["trigger_id"] != "ceo-threshold" for e in remaining_open)

    if not (all_approved and ceo_ok and no_open_blocking_events):
        return {"finalized": False}

    approved_sections = [
        {
            "department_id": d,
            "draft": sections_by_department[d]["draft"],
            "evaluation": sections_by_department[d]["evaluation"],
            "approver": approvals_by_department[d]["approver"],
            "approved_at": (
                approvals_by_department[d]["approved_at"].isoformat()
                if approvals_by_department[d]["approved_at"]
                else None
            ),
        }
        for d in required_department_ids
    ]
    won = finalize_ticket_once(ticket_id, sections=approved_sections, total_estimated_value=estimated_annual_value)
    return {"finalized": won}
