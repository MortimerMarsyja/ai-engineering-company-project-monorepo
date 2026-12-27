"""Celery task for the RFP Response Generation pipeline (Milestone 9
Part 2) — docs/designs/rfp-response-generation.md.

Same shape as app/tasks/rfp_intake.py: the HTTP request handler only
validates the ticket and enqueues this task; all pipeline logic
(generation, parallel evaluation, the feedback/retry cycle) lives in
data/pipelines/rfp_response_generation/ and is invoked here, never
inlined into the router.

§1 of the user's message: this task reads ONLY what Part 1 persisted
(`rfp_department_sections.key_aspects`/`open_questions` via
app.services.rfp_intake.get_department_sections) — it never touches
`raw_pdf_path` or re-converts the PDF, so Part 2 works even if the
original file is gone (see tests/pipelines/test_rfp_response_generation.py's
test for this exact property).

Failure handling mirrors app/tasks/rfp_intake.py exactly: any uncaught
exception (including data.pipelines.rfp_response_generation.evaluators.
EvaluatorTechnicalError, once its own small retry budget is exhausted)
marks the ticket `failed` and records a dead-letter row — a technical
evaluator failure is NEVER reported as a content-based
`needs_human_review`, which is reserved for a section that genuinely
exhausted its ATTEMPT budget with real (if failing) evaluations.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from app.celery_app import celery_app
from app.services import rfp_intake, rfp_response_generation, task_tracking

logger = logging.getLogger("app.tasks.rfp_response_generation")

_PIPELINES_DIR = Path(__file__).resolve().parents[4] / "data" / "pipelines"


def _import_pipeline():
    import importlib

    if "rfp_response_generation" in sys.modules:
        return sys.modules["rfp_response_generation"].pipeline

    if str(_PIPELINES_DIR) not in sys.path:
        sys.path.insert(0, str(_PIPELINES_DIR))
    try:
        importlib.import_module("rfp_response_generation")
        return importlib.import_module("rfp_response_generation.pipeline")
    finally:
        if str(_PIPELINES_DIR) in sys.path:
            sys.path.remove(str(_PIPELINES_DIR))


def _draft_content_dict(draft) -> dict:
    return {
        "body": draft.body,
        "confirmed_items": draft.confirmed_items,
        "pending_validation": draft.pending_validation,
    }


def _evaluation_dicts(evaluation) -> tuple[dict, dict, dict]:
    readability = {
        "pass": evaluation.readability.passed,
        "score": evaluation.readability.score,
        "details": evaluation.readability.details,
    }
    relevance = {
        "pass": evaluation.relevance.passed,
        "missing_aspects": evaluation.relevance.missing_aspects,
    }
    compliance = {
        "pass": evaluation.compliance.passed,
        "rule_ids": evaluation.compliance.rule_ids,
        "violations": [
            {"rule_id": v.rule_id, "reason": v.reason, "excerpt": v.excerpt} for v in evaluation.compliance.violations
        ],
    }
    return readability, relevance, compliance


@celery_app.task(bind=True, name="app.tasks.rfp_response_generation.process_rfp_response_generation")
def process_rfp_response_generation(self, ticket_id: str) -> dict:
    ticket = rfp_intake.get_ticket(ticket_id)
    if ticket is None:
        logger.warning("process_rfp_response_generation: ticket %s not found", ticket_id)
        return {"status": "not_found"}

    try:
        pipeline = _import_pipeline()
        orchestrator_module = sys.modules["rfp_response_generation.orchestrator"]
        DepartmentSectionInput = orchestrator_module.DepartmentSectionInput

        sections = rfp_intake.get_department_sections(ticket_id)
        department_inputs = [
            DepartmentSectionInput(
                department_id=section["department_id"],
                key_aspects=section["key_aspects"],
                open_questions=section["open_questions"],
            )
            for section in sections
        ]

        def on_phase_change(department_id: str, phase: str) -> None:
            rfp_response_generation.set_phase_status(ticket_id, phase)

        result = pipeline.run_response_generation_from_sections(
            department_inputs, on_phase_change=on_phase_change
        )

        response_sections = []
        for department_result in result.department_results:
            for attempt in department_result.attempts:
                readability, relevance, compliance = _evaluation_dicts(attempt.evaluation)
                rfp_response_generation.record_section_attempt(
                    ticket_id,
                    department_id=department_result.department_id,
                    attempt_number=attempt.attempt_number,
                    draft_content=_draft_content_dict(attempt.draft),
                    readability=readability,
                    relevance=relevance,
                    compliance=compliance,
                    overall_pass=attempt.evaluation.overall_pass,
                    feedback_for_generator=attempt.evaluation.feedback_for_generator,
                )

            final_attempt = department_result.final_attempt
            readability, relevance, compliance = _evaluation_dicts(final_attempt.evaluation)
            response_sections.append(
                {
                    "department_id": department_result.department_id,
                    "status": department_result.status,
                    "attempts_used": len(department_result.attempts),
                    "final_draft": _draft_content_dict(final_attempt.draft),
                    "final_evaluation": {
                        "readability": readability,
                        "relevance": relevance,
                        "compliance": compliance,
                        "overall_pass": final_attempt.evaluation.overall_pass,
                        "feedback_for_generator": final_attempt.evaluation.feedback_for_generator,
                    },
                }
            )

        rfp_response_generation.save_response_handoff_and_finalize(
            ticket_id,
            sections=response_sections,
            ticket_status=result.ticket_status,
        )
        return {"status": result.ticket_status, "ticket_id": ticket_id}

    except Exception as exc:  # noqa: BLE001 — this task's own top-level safety net, same as process_rfp_intake
        logger.exception("process_rfp_response_generation failed for ticket %s", ticket_id)
        rfp_intake.mark_failed(ticket_id, reason=str(exc)[:2000])
        task_tracking.record_dead_letter(
            task_id=self.request.id or ticket_id,
            task_name=process_rfp_response_generation.name,
            attempt_number=self.request.retries,
            error_message=str(exc),
        )
        return {"status": "failed", "ticket_id": ticket_id, "error": str(exc)}
