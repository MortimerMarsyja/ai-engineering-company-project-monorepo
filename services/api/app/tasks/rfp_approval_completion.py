"""Celery tasks for the RFP Approval & Completion pipeline (Milestone 9
Part 3) — docs/designs/rfp-approval-completion.md.

Same split as app/tasks/rfp_response_generation.py: the HTTP router
validates (cheap, synchronous, DB-only — see app/services/
rfp_approval_completion.validate_decision_preconditions) and enqueues;
the actual LangGraph interrupt/resume cycle (which may call an LLM, for
`request_changes`) runs here, never inlined into the router.
"""

from __future__ import annotations

import logging

from app.celery_app import celery_app
from app.services import rfp_approval_completion, task_tracking

logger = logging.getLogger("app.tasks.rfp_approval_completion")


@celery_app.task(bind=True, name="app.tasks.rfp_approval_completion.start_approval_workflow_task")
def start_approval_workflow_task(self, ticket_id: str) -> dict:
    try:
        return rfp_approval_completion.start_approval_workflow(ticket_id)
    except Exception as exc:  # noqa: BLE001 — same top-level safety net as Parts 1/2's tasks
        logger.exception("start_approval_workflow_task failed for ticket %s", ticket_id)
        task_tracking.record_dead_letter(
            task_id=self.request.id or ticket_id,
            task_name=start_approval_workflow_task.name,
            attempt_number=self.request.retries,
            error_message=str(exc),
        )
        return {"status": "failed", "ticket_id": ticket_id, "error": str(exc)}


@celery_app.task(bind=True, name="app.tasks.rfp_approval_completion.resume_department_decision_task")
def resume_department_decision_task(
    self,
    ticket_id: str,
    department_id: str,
    *,
    decision: str,
    approver: str,
    notes: str | None,
    reviewed_attempt_number: int,
) -> dict:
    try:
        snapshot = rfp_approval_completion.resume_department_decision(
            ticket_id,
            department_id,
            decision=decision,
            approver=approver,
            notes=notes,
            reviewed_attempt_number=reviewed_attempt_number,
        )
        arbitration_result = rfp_approval_completion.run_arbitration_and_maybe_finalize(ticket_id)
        return {"snapshot": snapshot, "arbitration": arbitration_result}
    except rfp_approval_completion.ApprovalWorkflowError:
        # Already validated synchronously by the router before enqueueing
        # — reaching this here means the state changed in the narrow
        # window between that check and this task actually running.
        # Re-raised as-is (not wrapped as a technical failure/dead
        # letter): it is an expected business-rule rejection, and Celery
        # records the task's own result/traceback for anyone polling it.
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("resume_department_decision_task failed for ticket %s/%s", ticket_id, department_id)
        task_tracking.record_dead_letter(
            task_id=self.request.id or f"{ticket_id}:{department_id}",
            task_name=resume_department_decision_task.name,
            attempt_number=self.request.retries,
            error_message=str(exc),
        )
        return {"status": "failed", "ticket_id": ticket_id, "department_id": department_id, "error": str(exc)}


@celery_app.task(bind=True, name="app.tasks.rfp_approval_completion.resume_ceo_decision_task")
def resume_ceo_decision_task(self, ticket_id: str, *, decision: str, approver: str) -> dict:
    try:
        snapshot = rfp_approval_completion.resume_ceo_decision(ticket_id, decision=decision, approver=approver)
        arbitration_result = rfp_approval_completion.run_arbitration_and_maybe_finalize(ticket_id)
        return {"snapshot": snapshot, "arbitration": arbitration_result}
    except rfp_approval_completion.ApprovalWorkflowError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("resume_ceo_decision_task failed for ticket %s", ticket_id)
        task_tracking.record_dead_letter(
            task_id=self.request.id or ticket_id,
            task_name=resume_ceo_decision_task.name,
            attempt_number=self.request.retries,
            error_message=str(exc),
        )
        return {"status": "failed", "ticket_id": ticket_id, "error": str(exc)}
