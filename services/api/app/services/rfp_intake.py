"""The only module that reads/writes `rfp_tickets`,
`rfp_department_sections`, and `rfp_handoffs` — same "only this module
touches these tables" convention as app/services/task_tracking.py and
app/services/rag_agent/memory.py. See
docs/designs/rfp-intake.md and
supabase/migrations/20261222090000_create_rfp_intake_tables.sql.

Status mapping (docs/brasaland-BRIEFING-arbitraje.es.md §2.3's table vs.
this API's wire contract, per the user's own explicit instruction that
the API expose exactly `intake_complete` / `discarded`):

  briefing status        | DB value             | API status
  ------------------------|-----------------------|------------------
  analizando              | analizando            | analyzing
  descartado              | descartado            | discarded
  analisis_completo       | analisis_completo     | intake_complete
  generando_borrador      | generando_borrador    | drafting
  en_evaluación           | en_evaluación         | under_evaluation
  needs_human_review      | needs_human_review    | needs_human_review
  esperando_aprobación    | esperando_aprobación  | waiting_for_approval
  terminado               | terminado             | done
  (not in the briefing)   | failed                | failed

`failed` is NOT one of the briefing's Part-1 states — it is this
implementation's answer to "define cómo se detectan y recuperan los
fallos de encolado o procesamiento": a technical error (an unhandled
exception, an LLM gateway failure) must never be reported as `descartado`
(discarded), which this module reserves exclusively for a classifier
rejection. See `mark_failed()`'s docstring.

The next four rows are Milestone 9 Part 2's states (added by
app/services/rfp_response_generation.py, which owns the Part 2 tables
but reuses THIS module's `rfp_tickets_table`/status constants/mapping as
the single source of truth for the shared `status` column — see that
module's docstring for why). `esperando_aprobación`/`terminado` are Part
3's own states per the briefing's table (not invented): Part 2
transitions a ticket into `esperando_aprobación` once every active
section has approved; Part 3 (app/services/rfp_approval_completion.py)
owns it from there, including the transition into `terminado`.

`esperando_aprobación`'s API alias is `waiting_for_approval`, NOT
`awaiting_approval` — a deliberate rename from Part 2's own originally
shipped wire value, made when Part 3 was implemented, at the explicit,
literal request of the person who wrote Part 3's acceptance criteria
(criterion 12 named this exact string). This is a breaking change to an
already-PR'd Part 2 contract (PR #21) — flagged here, not hidden,
because every API-facing Literal/test referencing the old
`awaiting_approval` string was updated in the SAME commit as Part 3's
implementation (see docs/designs/rfp-approval-completion.md §1).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session

from app.core.database import engine
from app.models.rfp_intake_storage import (
    rfp_department_sections_table,
    rfp_handoffs_table,
    rfp_tickets_table,
)

STATUS_ANALYZING = "analizando"
STATUS_DISCARDED = "descartado"
STATUS_COMPLETE = "analisis_completo"
STATUS_FAILED = "failed"

# Milestone 9 Part 2/3 states — see app/services/rfp_response_generation.py.
STATUS_DRAFTING = "generando_borrador"
STATUS_UNDER_EVALUATION = "en_evaluación"
STATUS_NEEDS_HUMAN_REVIEW = "needs_human_review"
STATUS_AWAITING_APPROVAL = "esperando_aprobación"

# Milestone 9 Part 3's own terminal state — see app/services/rfp_approval_completion.py.
STATUS_DONE = "terminado"

# API-facing aliases — see module docstring's mapping table.
API_STATUS_BY_DB_STATUS = {
    STATUS_ANALYZING: "analyzing",
    STATUS_DISCARDED: "discarded",
    STATUS_COMPLETE: "intake_complete",
    STATUS_FAILED: "failed",
    STATUS_DRAFTING: "drafting",
    STATUS_UNDER_EVALUATION: "under_evaluation",
    STATUS_NEEDS_HUMAN_REVIEW: "needs_human_review",
    STATUS_AWAITING_APPROVAL: "waiting_for_approval",
    STATUS_DONE: "done",
}


def _get_session() -> Session:
    return Session(engine)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_ticket(
    *, ticket_id: str | None = None, raw_pdf_path: str, original_filename: str, created_by: int | None
) -> str:
    """Called synchronously in the upload request handler, BEFORE the
    Celery task is enqueued — the row (status=analizando) must exist the
    instant the client gets its 202 response, so polling GET
    /rfp-intake/tickets/{id} immediately afterward never 404s.

    `ticket_id` is normally supplied by the caller (the router mints it
    first so the same id names the upload directory, the Celery task_id,
    AND this row) — generated here only as a fallback for direct/test
    callers that don't need that alignment."""
    ticket_id = ticket_id or str(uuid.uuid4())
    now = _now()
    with _get_session() as db:
        db.execute(
            rfp_tickets_table.insert().values(
                id=ticket_id,
                raw_pdf_path=raw_pdf_path,
                original_filename=original_filename,
                status=STATUS_ANALYZING,
                created_by=created_by,
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    return ticket_id


def get_ticket(ticket_id: str) -> dict | None:
    with _get_session() as db:
        row = db.execute(select(rfp_tickets_table).where(rfp_tickets_table.c.id == ticket_id)).first()
        return dict(row._mapping) if row is not None else None


def mark_discarded(ticket_id: str, *, reason: str, document_style: str) -> None:
    """The classifier rejected the document — §3: 'guarda discarded y
    detén el flujo antes de ejecutar los workers'. Never used for a
    technical failure (see mark_failed)."""
    with _get_session() as db:
        db.execute(
            update(rfp_tickets_table)
            .where(rfp_tickets_table.c.id == ticket_id)
            .values(
                status=STATUS_DISCARDED,
                discard_reason=reason,
                document_style=document_style,
                updated_at=_now(),
            )
        )
        db.commit()


def mark_failed(ticket_id: str, *, reason: str) -> None:
    """A technical error (LLM gateway failure, unreadable PDF, unhandled
    exception) — reserved EXCLUSIVELY for this; `descartado`/`discarded`
    must never be used for an error the classifier never actually ran to
    produce. Lets a ticket stuck in `analizando` be told apart from one
    genuinely still processing: a ticket is only ever `analizando`
    transiently, and a task that crashes always lands here, never leaves
    the row stranded in `analizando` forever."""
    with _get_session() as db:
        db.execute(
            update(rfp_tickets_table)
            .where(rfp_tickets_table.c.id == ticket_id)
            .values(status=STATUS_FAILED, failure_reason=reason, updated_at=_now())
        )
        db.commit()


def save_metadata_and_readability(
    ticket_id: str,
    *,
    document_style: str,
    client_name: str | None,
    location: str | None,
    service_type: str | None,
    scope: str | None,
    deadline: str | None,
    budget_range: str | None,
    departments_needed: list[str],
    missing_figures: list[str],
    char_count: int,
    word_count: int,
    flesch_kincaid_grade: float | None,
    flesch_kincaid_score: float | None,
    readability_unavailable_reason: str | None,
) -> None:
    with _get_session() as db:
        db.execute(
            update(rfp_tickets_table)
            .where(rfp_tickets_table.c.id == ticket_id)
            .values(
                document_style=document_style,
                client_name=client_name,
                location=location,
                service_type=service_type,
                scope=scope,
                deadline=deadline,
                budget_range=budget_range,
                departments_needed=json.dumps(departments_needed),
                missing_figures=json.dumps(missing_figures),
                char_count=char_count,
                word_count=word_count,
                flesch_kincaid_grade=flesch_kincaid_grade,
                flesch_kincaid_score=flesch_kincaid_score,
                readability_unavailable_reason=readability_unavailable_reason,
                updated_at=_now(),
            )
        )
        db.commit()


def upsert_department_section(
    ticket_id: str,
    *,
    department_id: str,
    key_aspects: list[str],
    open_questions: list[str],
) -> None:
    """§4's idempotency requirement: a retry of the same ticket must not
    duplicate a department's section — ON CONFLICT (ticket_id,
    department_id) DO UPDATE overwrites the prior attempt's row instead of
    inserting a second one, backed by the unique index in
    app/models/rfp_intake_storage.py."""
    statement = pg_insert(rfp_department_sections_table).values(
        id=str(uuid.uuid4()),
        ticket_id=ticket_id,
        department_id=department_id,
        key_aspects=json.dumps(key_aspects),
        open_questions=json.dumps(open_questions),
        created_at=_now(),
    )
    statement = statement.on_conflict_do_update(
        index_elements=["ticket_id", "department_id"],
        set_={
            "key_aspects": statement.excluded.key_aspects,
            "open_questions": statement.excluded.open_questions,
            "created_at": statement.excluded.created_at,
        },
    )
    with _get_session() as db:
        db.execute(statement)
        db.commit()


def get_department_sections(ticket_id: str) -> list[dict]:
    with _get_session() as db:
        rows = db.execute(
            select(rfp_department_sections_table).where(
                rfp_department_sections_table.c.ticket_id == ticket_id
            )
        ).all()
        return [
            {
                **dict(row._mapping),
                "key_aspects": json.loads(row._mapping["key_aspects"]),
                "open_questions": json.loads(row._mapping["open_questions"]),
            }
            for row in rows
        ]


def save_handoff_and_complete(
    ticket_id: str,
    *,
    departments_involved: list[str],
    summary: str,
    open_questions_by_department: list[dict],
) -> None:
    """§4: 'Marca intake_complete cuando el handoff esté disponible' —
    both writes happen in the same transaction, so a crash between them
    can never leave the ticket marked complete without a handoff row (or
    vice versa). Idempotent: ON CONFLICT (ticket_id) DO UPDATE means a
    retry overwrites the same single handoff row rather than violating
    the primary key or creating a duplicate."""
    statement = pg_insert(rfp_handoffs_table).values(
        ticket_id=ticket_id,
        departments_involved=json.dumps(departments_involved),
        summary=summary,
        open_questions_by_department=json.dumps(open_questions_by_department),
        created_at=_now(),
    )
    statement = statement.on_conflict_do_update(
        index_elements=["ticket_id"],
        set_={
            "departments_involved": statement.excluded.departments_involved,
            "summary": statement.excluded.summary,
            "open_questions_by_department": statement.excluded.open_questions_by_department,
        },
    )
    with _get_session() as db:
        db.execute(statement)
        db.execute(
            update(rfp_tickets_table)
            .where(rfp_tickets_table.c.id == ticket_id)
            .values(status=STATUS_COMPLETE, updated_at=_now())
        )
        db.commit()


def get_handoff(ticket_id: str) -> dict | None:
    with _get_session() as db:
        row = db.execute(
            select(rfp_handoffs_table).where(rfp_handoffs_table.c.ticket_id == ticket_id)
        ).first()
        if row is None:
            return None
        data = dict(row._mapping)
        data["departments_involved"] = json.loads(data["departments_involved"])
        data["open_questions_by_department"] = json.loads(data["open_questions_by_department"])
        return data
