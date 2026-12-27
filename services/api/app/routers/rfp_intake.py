"""RFP Intake router — Milestone 9 Parts 1 and 2
(docs/brasaland-BRIEFING-arbitraje.es.md, docs/designs/rfp-intake.md,
docs/designs/rfp-response-generation.md).

POST /rfp-intake/tickets                           upload a PDF, create a ticket, enqueue Part 1
GET  /rfp-intake/tickets/{ticket_id}               poll Part 1 ticket status / result
POST /rfp-intake/tickets/{ticket_id}/response       enqueue Part 2 on an intake_complete ticket
GET  /rfp-intake/tickets/{ticket_id}/response       poll Part 2 drafting/evaluation status / result

This module owns HTTP + validation + the upload artifact + enqueueing
ONLY — no agent logic. All pipeline logic lives in
data/pipelines/rfp_intake/ and data/pipelines/rfp_response_generation/
and is invoked exclusively from their respective Celery tasks, never from
here (same "router delegates, pipeline owns the logic" separation as
app/routers/reporting.py vs data/pipelines/weekly-location-performance/).
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from app.core.deps import require_any_user
from app.models.schemas import (
    RfpComplianceEvaluationResponse,
    RfpComplianceViolationResponse,
    RfpDepartmentSectionResponse,
    RfpEvaluationResultResponse,
    RfpHandoffResponse,
    RfpOpenQuestionsForDepartment,
    RfpReadabilityEvaluationResponse,
    RfpRelevanceEvaluationResponse,
    RfpResponseGenerationStatusResponse,
    RfpResponseGenerationSubmissionResponse,
    RfpResponseSectionResponse,
    RfpSectionDraftAttemptResponse,
    RfpTicketStatusResponse,
    RfpTicketSubmissionResponse,
)
from app.services import rfp_intake, rfp_response_generation
from app.services.rfp_intake import API_STATUS_BY_DB_STATUS
from app.tasks.rfp_intake import process_rfp_intake
from app.tasks.rfp_response_generation import process_rfp_response_generation

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rfp-intake", tags=["rfp-intake"])

# Same directory data/pipelines/rfp_intake/config.py's RAW_UPLOADS_DIR
# resolves to — computed independently here (rather than imported from
# the pipeline package) so this HTTP-layer module never imports agent
# pipeline code, only shares the on-disk convention both the API process
# and the Celery worker (same filesystem, same checkout) rely on.
_REPO_ROOT = Path(__file__).resolve().parents[4]
RAW_UPLOADS_DIR = _REPO_ROOT / "data" / "raw" / "rfp_intake"

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_filename(original: str) -> str:
    """Strip anything that isn't a conservative filename character —
    defends the per-ticket upload path against path traversal
    (`../../etc/passwd`) and null-byte tricks from a client-controlled
    filename, without depending on the client's Content-Disposition
    parsing being correct."""
    name = original.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    cleaned = _SAFE_FILENAME_RE.sub("_", name).strip("._") or "upload.pdf"
    return cleaned[:200]


@router.post("/tickets", response_model=RfpTicketSubmissionResponse, status_code=202)
async def upload_rfp(
    file: UploadFile = File(...),
    current_user: dict = Depends(require_any_user),
):
    """Accept a PDF via multipart/form-data, persist it under
    data/raw/rfp_intake/<ticket_id>/<safe_filename> (a path both this API
    process and the Celery worker can read — same local filesystem,
    same checkout, no object storage needed at this scale), create the
    ticket row (status=analizando/analyzing), enqueue the pipeline, and
    return 202 immediately — the pipeline itself never runs inside this
    request."""
    if file.content_type and file.content_type not in ("application/pdf", "application/octet-stream"):
        raise HTTPException(status_code=422, detail="Invalid file type. Expected a PDF file.")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    ticket_id = str(uuid.uuid4())
    safe_name = _safe_filename(file.filename or "upload.pdf")
    ticket_dir = RAW_UPLOADS_DIR / ticket_id
    ticket_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = ticket_dir / safe_name
    pdf_path.write_bytes(content)

    rfp_intake.create_ticket(
        ticket_id=ticket_id,
        raw_pdf_path=str(pdf_path),
        original_filename=file.filename or safe_name,
        created_by=current_user["id"],
    )

    try:
        process_rfp_intake.apply_async(args=[ticket_id], task_id=ticket_id)
    except Exception as exc:
        # The broker never accepted the task — it will never run, so the
        # ticket (already persisted as `analizando`) would otherwise be
        # stranded there forever with no trace of what happened (same
        # failure class app/tasks/rfp_intake.py's own try/except handles
        # for an error INSIDE the task; this is the symmetric case for an
        # error enqueueing it in the first place).
        logger.exception("Failed to enqueue RFP Intake pipeline for ticket %s", ticket_id)
        rfp_intake.mark_failed(ticket_id, reason=f"Could not enqueue the pipeline: {exc}")
        raise HTTPException(
            status_code=503,
            detail="Could not start the RFP intake pipeline. Please try again.",
        )

    return RfpTicketSubmissionResponse(ticket_id=ticket_id)


@router.get("/tickets/{ticket_id}", response_model=RfpTicketStatusResponse)
async def get_rfp_ticket(ticket_id: str, current_user: dict = Depends(require_any_user)):
    ticket = rfp_intake.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found.")

    api_status = API_STATUS_BY_DB_STATUS[ticket["status"]]

    department_sections: list[RfpDepartmentSectionResponse] = []
    handoff_response: RfpHandoffResponse | None = None
    # Part 1's own output (key_aspects + handoff) never disappears once
    # Part 2 starts working on the same ticket — the ticket's status just
    # keeps advancing past intake_complete (see
    # app.services.rfp_intake's module docstring).
    if api_status in (
        "intake_complete",
        "drafting",
        "under_evaluation",
        "needs_human_review",
        "awaiting_approval",
    ):
        department_sections = [
            RfpDepartmentSectionResponse(
                department_id=section["department_id"],
                key_aspects=section["key_aspects"],
                open_questions=section["open_questions"],
            )
            for section in rfp_intake.get_department_sections(ticket_id)
        ]
        handoff = rfp_intake.get_handoff(ticket_id)
        if handoff is not None:
            handoff_response = RfpHandoffResponse(
                departments_involved=handoff["departments_involved"],
                summary=handoff["summary"],
                open_questions_by_department=[
                    RfpOpenQuestionsForDepartment(**item)
                    for item in handoff["open_questions_by_department"]
                ],
            )

    return RfpTicketStatusResponse(
        ticket_id=ticket["id"],
        status=api_status,
        original_filename=ticket["original_filename"],
        discard_reason=ticket["discard_reason"],
        failure_reason=ticket["failure_reason"],
        document_style=ticket["document_style"],
        client_name=ticket["client_name"],
        location=ticket["location"],
        service_type=ticket["service_type"],
        scope=ticket["scope"],
        deadline=ticket["deadline"],
        budget_range=ticket["budget_range"],
        departments_needed=json.loads(ticket["departments_needed"]) if ticket["departments_needed"] else None,
        missing_figures=json.loads(ticket["missing_figures"]) if ticket["missing_figures"] else None,
        char_count=ticket["char_count"],
        word_count=ticket["word_count"],
        flesch_kincaid_grade=ticket["flesch_kincaid_grade"],
        flesch_kincaid_score=ticket["flesch_kincaid_score"],
        readability_unavailable_reason=ticket["readability_unavailable_reason"],
        department_sections=department_sections,
        handoff=handoff_response,
    )


def _attempt_response(attempt: dict) -> RfpSectionDraftAttemptResponse:
    draft = attempt["draft_content"]
    return RfpSectionDraftAttemptResponse(
        attempt_number=attempt["attempt_number"],
        body=draft["body"],
        confirmed_items=draft["confirmed_items"],
        pending_validation=draft["pending_validation"],
        evaluation=RfpEvaluationResultResponse(
            readability=RfpReadabilityEvaluationResponse(
                passed=attempt["readability_pass"],
                score=attempt["readability_score"],
                details=attempt["readability_details"]["text"],
            ),
            relevance=RfpRelevanceEvaluationResponse(
                passed=attempt["relevance_pass"],
                missing_aspects=attempt["relevance_missing_aspects"],
            ),
            compliance=RfpComplianceEvaluationResponse(
                passed=attempt["compliance_pass"],
                rule_ids=attempt["compliance_rule_ids"],
                violations=[RfpComplianceViolationResponse(**v) for v in attempt["compliance_violations"]],
            ),
            overall_pass=attempt["overall_pass"],
            feedback_for_generator=attempt["feedback_for_generator"],
        ),
    )


@router.post(
    "/tickets/{ticket_id}/response",
    response_model=RfpResponseGenerationSubmissionResponse,
    status_code=202,
)
async def start_response_generation(ticket_id: str, current_user: dict = Depends(require_any_user)):
    """Enqueues Part 2 for an already intake_complete (or later) ticket.
    Never re-reads the PDF — Part 2 only consumes what Part 1 persisted
    (see app/tasks/rfp_response_generation.py's module docstring)."""
    ticket = rfp_intake.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found.")

    api_status = API_STATUS_BY_DB_STATUS[ticket["status"]]
    if api_status in ("analyzing", "discarded", "failed"):
        raise HTTPException(
            status_code=409,
            detail=f"Ticket is '{api_status}' — Part 2 requires an intake_complete ticket.",
        )

    # Set the ticket to `drafting` SYNCHRONOUSLY before enqueueing — same
    # "the row must already reflect the new phase the instant the client
    # gets its response" reasoning as Part 1's create_ticket(). Without
    # this, a client polling GET .../response immediately after this 202
    # could still see the ticket in its PREVIOUS state (intake_complete,
    # or a prior failed/needs_human_review retry) before the Celery task
    # has had a chance to run its own first on_phase_change callback —
    # and GET .../response 409s on any status outside the Part 2/3 set,
    # so that race would surface as a spurious error to a caller that
    # polls right away (found via the real end-to-end smoke test).
    rfp_response_generation.set_phase_status(ticket_id, "drafting")

    try:
        process_rfp_response_generation.apply_async(args=[ticket_id], task_id=f"response-{ticket_id}-{uuid.uuid4()}")
    except Exception as exc:
        logger.exception("Failed to enqueue RFP Response Generation pipeline for ticket %s", ticket_id)
        rfp_intake.mark_failed(ticket_id, reason=f"Could not enqueue Part 2: {exc}")
        raise HTTPException(
            status_code=503,
            detail="Could not start the RFP response generation pipeline. Please try again.",
        )

    return RfpResponseGenerationSubmissionResponse(ticket_id=ticket_id)


@router.get("/tickets/{ticket_id}/response", response_model=RfpResponseGenerationStatusResponse)
async def get_response_generation_status(ticket_id: str, current_user: dict = Depends(require_any_user)):
    ticket = rfp_intake.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found.")

    api_status = API_STATUS_BY_DB_STATUS[ticket["status"]]
    if api_status not in ("drafting", "under_evaluation", "needs_human_review", "awaiting_approval", "failed"):
        raise HTTPException(
            status_code=409,
            detail=f"Ticket is '{api_status}' — Part 2 has not been started for this ticket.",
        )

    sections: list[RfpResponseSectionResponse] = []
    if api_status in ("needs_human_review", "awaiting_approval"):
        handoff = rfp_response_generation.get_response_handoff(ticket_id)
        if handoff is not None:
            for section in handoff["sections"]:
                # attempts is always non-empty here: record_section_attempt()
                # persists at least one row per department before
                # save_response_handoff_and_finalize() ever runs (see
                # app/tasks/rfp_response_generation.py).
                attempts = rfp_response_generation.get_section_attempts(ticket_id, section["department_id"])
                sections.append(
                    RfpResponseSectionResponse(
                        department_id=section["department_id"],
                        status=section["status"],
                        attempts_used=section["attempts_used"],
                        final_draft=_attempt_response(attempts[-1]),
                        attempts=[_attempt_response(a) for a in attempts],
                    )
                )

    return RfpResponseGenerationStatusResponse(
        ticket_id=ticket["id"],
        status=api_status,
        sections=sections,
    )
