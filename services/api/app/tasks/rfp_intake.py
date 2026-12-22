"""Celery task for the RFP Intake pipeline (Milestone 9 Part 1) —
docs/designs/rfp-intake.md, docs/brasaland-BRIEFING-arbitraje.es.md.

Same shape as app/tasks/incidents.py: the HTTP request handler only
validates/persists the upload and enqueues this task; all pipeline logic
(conversion, classification, metadata, department workers, synthesis)
lives in data/pipelines/rfp_intake/ and is invoked here, never inlined
into the router.

Failure handling (§2 of the user's own message — "Define cómo se
detectan y recuperan los fallos de encolado o procesamiento"): any
uncaught exception marks the ticket `failed` (app.services.rfp_intake.
mark_failed) and records a dead-letter row via
app.services.task_tracking — `descartado`/`discarded` is reserved
exclusively for an actual classifier rejection, never a technical error,
so a ticket can never be ambiguous between "the agent rejected this RFP"
and "something crashed."
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from app.celery_app import celery_app
from app.services import rfp_intake, task_tracking

logger = logging.getLogger("app.tasks.rfp_intake")

_PIPELINES_DIR = Path(__file__).resolve().parents[4] / "data" / "pipelines"


def _import_rfp_intake_pipeline():
    """Same sys.path-insertion pattern as
    app/services/rag_agent/kb_rag.py, simplified: `rfp_intake` IS a real
    Python package (underscore name, has __init__.py and uses relative
    imports internally), so a single `import rfp_intake` after putting
    its PARENT directory (data/pipelines/) on sys.path is enough — no
    bare-name submodule juggling needed."""
    import importlib

    if "rfp_intake" in sys.modules:
        return sys.modules["rfp_intake"].pipeline

    if str(_PIPELINES_DIR) not in sys.path:
        sys.path.insert(0, str(_PIPELINES_DIR))
    try:
        rfp_intake_pkg = importlib.import_module("rfp_intake")
        return importlib.import_module("rfp_intake.pipeline")
    finally:
        if str(_PIPELINES_DIR) in sys.path:
            sys.path.remove(str(_PIPELINES_DIR))


@celery_app.task(bind=True, name="app.tasks.rfp_intake.process_rfp_intake")
def process_rfp_intake(self, ticket_id: str) -> dict:
    ticket = rfp_intake.get_ticket(ticket_id)
    if ticket is None:
        logger.warning("process_rfp_intake: ticket %s not found", ticket_id)
        return {"status": "not_found"}

    # §4 idempotency: a retry of an already-terminal ticket (discarded,
    # complete, or even failed-and-manually-replayed) must not redo
    # side effects that would duplicate department sections or the
    # handoff. The upsert helpers in app.services.rfp_intake are already
    # safe to call twice (ON CONFLICT DO UPDATE), so simply re-running
    # the whole pipeline on a retry is safe by construction — no separate
    # short-circuit needed here beyond this not-found guard.

    try:
        pipeline = _import_rfp_intake_pipeline()
        result = pipeline.run_intake(ticket["raw_pdf_path"])

        if result.decision == "rejected":
            rfp_intake.mark_discarded(
                ticket_id,
                reason=result.classification.reason,
                document_style=result.classification.document_style,
            )
            return {"status": "discarded", "ticket_id": ticket_id, "reason": result.classification.reason}

        rfp_intake.save_metadata_and_readability(
            ticket_id,
            document_style=result.classification.document_style,
            client_name=result.metadata.client_name,
            location=result.metadata.location,
            service_type=result.metadata.service_type,
            scope=result.metadata.scope,
            deadline=result.metadata.deadline,
            budget_range=result.metadata.budget_range,
            departments_needed=result.metadata.departments_needed,
            missing_figures=result.metadata.missing_figures,
            char_count=result.readability.char_count,
            word_count=result.readability.word_count,
            flesch_kincaid_grade=result.readability.flesch_kincaid_grade,
            flesch_kincaid_score=result.readability.flesch_kincaid_score,
            readability_unavailable_reason=result.readability.readability_unavailable_reason,
        )

        for department_result in result.department_results:
            rfp_intake.upsert_department_section(
                ticket_id,
                department_id=department_result.department_id,
                key_aspects=department_result.key_aspects,
                open_questions=department_result.open_questions,
            )

        rfp_intake.save_handoff_and_complete(
            ticket_id,
            departments_involved=result.handoff.departments_involved,
            summary=result.handoff.summary,
            open_questions_by_department=[
                {"department_id": item.department_id, "questions": item.questions}
                for item in result.handoff.open_questions_by_department
            ],
        )
        return {"status": "intake_complete", "ticket_id": ticket_id}

    except Exception as exc:  # noqa: BLE001 — this is the task's own top-level safety net
        logger.exception("process_rfp_intake failed for ticket %s", ticket_id)
        rfp_intake.mark_failed(ticket_id, reason=str(exc)[:2000])
        task_tracking.record_dead_letter(
            task_id=self.request.id or ticket_id,
            task_name=process_rfp_intake.name,
            attempt_number=self.request.retries,
            error_message=str(exc),
        )
        return {"status": "failed", "ticket_id": ticket_id, "error": str(exc)}
