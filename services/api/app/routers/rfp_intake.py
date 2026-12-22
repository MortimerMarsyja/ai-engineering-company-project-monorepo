"""RFP Intake router — Milestone 9 Part 1
(docs/brasaland-BRIEFING-arbitraje.es.md, docs/designs/rfp-intake.md).

POST /rfp-intake/tickets                upload a PDF, create a ticket, enqueue the pipeline
GET  /rfp-intake/tickets/{ticket_id}    poll ticket status / result

This module owns HTTP + validation + the upload artifact + enqueueing
ONLY — no agent logic. All pipeline logic lives in
data/pipelines/rfp_intake/ and is invoked exclusively from
app/tasks/rfp_intake.py's Celery task, never from here (same "router
delegates, pipeline owns the logic" separation as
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
    RfpDepartmentSectionResponse,
    RfpHandoffResponse,
    RfpOpenQuestionsForDepartment,
    RfpTicketStatusResponse,
    RfpTicketSubmissionResponse,
)
from app.services import rfp_intake
from app.services.rfp_intake import API_STATUS_BY_DB_STATUS
from app.tasks.rfp_intake import process_rfp_intake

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
    if api_status == "intake_complete":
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
