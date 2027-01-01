"""RFP Intake router — Milestone 9 Parts 1, 2 and 3
(docs/brasaland-BRIEFING-arbitraje.es.md, docs/designs/rfp-intake.md,
docs/designs/rfp-response-generation.md,
docs/designs/rfp-approval-completion.md).

POST /rfp-intake/tickets                                     upload a PDF, create a ticket, enqueue Part 1
GET  /rfp-intake/tickets/{ticket_id}                         poll Part 1 ticket status / result
POST /rfp-intake/tickets/{ticket_id}/response                enqueue Part 2 on an intake_complete ticket
GET  /rfp-intake/tickets/{ticket_id}/response                poll Part 2 drafting/evaluation status / result
POST /rfp-intake/tickets/{ticket_id}/approval/start           enqueue Part 3 on a needs_human_review/waiting_for_approval ticket
GET  /rfp-intake/tickets/{ticket_id}/approval                 poll Part 3 status (departments, CEO gate, arbitration, final document)
POST /rfp-intake/tickets/{ticket_id}/approval/{department_id}/resume   apply a human decision to one department's pending interrupt
POST /rfp-intake/tickets/{ticket_id}/approval/ceo/resume       apply the CEO's decision to the CEO gate's pending interrupt
GET  /rfp-intake/tickets/{ticket_id}/final-document            fetch the synthesized final document once `done`

This module owns HTTP + validation + the upload artifact + enqueueing
ONLY — no agent logic. All pipeline logic lives in
data/pipelines/rfp_intake/, data/pipelines/rfp_response_generation/, and
data/pipelines/rfp_approval_completion/, and is invoked exclusively from
their respective Celery tasks, never from here (same "router delegates,
pipeline owns the logic" separation as app/routers/reporting.py vs
data/pipelines/weekly-location-performance/). The one exception, by
design: Part 3's decision-validation checks (permission, staleness,
request_changes budget — criterion 5) run SYNCHRONOUSLY here, before
enqueueing, so an invalid decision gets an immediate 4xx instead of
failing silently in the background — see
app.services.rfp_approval_completion.validate_decision_preconditions's
docstring.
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
    RfpApprovalStatusResponse,
    RfpApprovalWorkflowStartResponse,
    RfpArbitrationEventResponse,
    RfpCeoApprovalResponse,
    RfpCeoDecisionRequest,
    RfpComplianceEvaluationResponse,
    RfpComplianceViolationResponse,
    RfpDecisionAcceptedResponse,
    RfpDecisionHistoryEntryResponse,
    RfpDecisionRequest,
    RfpDepartmentApprovalResponse,
    RfpDepartmentSectionResponse,
    RfpEvaluationResultResponse,
    RfpFinalDocumentResponse,
    RfpFinalDocumentSectionResponse,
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
from app.services import rfp_approval_completion, rfp_intake, rfp_response_generation
from app.services.rfp_intake import API_STATUS_BY_DB_STATUS
from app.tasks.rfp_approval_completion import (
    resume_ceo_decision_task,
    resume_department_decision_task,
    start_approval_workflow_task,
)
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
        "waiting_for_approval",
        "done",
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
    if api_status not in ("drafting", "under_evaluation", "needs_human_review", "waiting_for_approval", "done", "failed"):
        raise HTTPException(
            status_code=409,
            detail=f"Ticket is '{api_status}' — Part 2 has not been started for this ticket.",
        )

    sections: list[RfpResponseSectionResponse] = []
    if api_status in ("needs_human_review", "waiting_for_approval", "done"):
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


# ---------------------------------------------------------------------
# Milestone 9 Part 3 — approval, arbitration, final document.
# ---------------------------------------------------------------------


def _draft_response_from_snapshot(snapshot: dict) -> RfpSectionDraftAttemptResponse:
    draft = snapshot["draft"]
    evaluation = snapshot["evaluation"]
    return RfpSectionDraftAttemptResponse(
        attempt_number=snapshot["attempt_number"],
        body=draft["body"],
        confirmed_items=draft["confirmed_items"],
        pending_validation=draft["pending_validation"],
        evaluation=RfpEvaluationResultResponse(
            readability=RfpReadabilityEvaluationResponse(
                passed=evaluation["readability"]["pass"],
                score=evaluation["readability"]["score"],
                details=evaluation["readability"]["details"],
            ),
            relevance=RfpRelevanceEvaluationResponse(
                passed=evaluation["relevance"]["pass"],
                missing_aspects=evaluation["relevance"]["missing_aspects"],
            ),
            compliance=RfpComplianceEvaluationResponse(
                passed=evaluation["compliance"]["pass"],
                rule_ids=evaluation["compliance"]["rule_ids"],
                violations=[RfpComplianceViolationResponse(**v) for v in evaluation["compliance"]["violations"]],
            ),
            overall_pass=evaluation["overall_pass"],
            feedback_for_generator=evaluation["feedback_for_generator"],
        ),
    )


def _require_part3_ticket(ticket_id: str) -> dict:
    ticket = rfp_intake.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found.")
    api_status = API_STATUS_BY_DB_STATUS[ticket["status"]]
    if api_status not in ("needs_human_review", "waiting_for_approval", "done"):
        raise HTTPException(
            status_code=409,
            detail=f"Ticket is '{api_status}' — Part 3 requires a needs_human_review/waiting_for_approval/done ticket.",
        )
    return ticket


@router.post("/tickets/{ticket_id}/approval/start", response_model=RfpApprovalWorkflowStartResponse, status_code=202)
async def start_approval_workflow(ticket_id: str, current_user: dict = Depends(require_any_user)):
    """Opens an `interrupt()` for every active department's section
    (criterion 1) — including one Part 2 handed over as
    `needs_human_review` — and, if the estimated annual value exceeds
    the CEO threshold, the CEO's own gate too."""
    _require_part3_ticket(ticket_id)

    try:
        start_approval_workflow_task.apply_async(args=[ticket_id], task_id=f"approval-start-{ticket_id}-{uuid.uuid4()}")
    except Exception as exc:
        logger.exception("Failed to enqueue RFP Approval workflow for ticket %s", ticket_id)
        rfp_intake.mark_failed(ticket_id, reason=f"Could not enqueue Part 3: {exc}")
        raise HTTPException(status_code=503, detail="Could not start the RFP approval workflow. Please try again.")

    return RfpApprovalWorkflowStartResponse(ticket_id=ticket_id)


@router.get("/tickets/{ticket_id}/approval", response_model=RfpApprovalStatusResponse)
async def get_approval_status(ticket_id: str, current_user: dict = Depends(require_any_user)):
    ticket = _require_part3_ticket(ticket_id)
    api_status = API_STATUS_BY_DB_STATUS[ticket["status"]]

    pipeline = rfp_approval_completion._pipeline()  # noqa: SLF001 — read-only snapshot access, same module family

    departments: list[RfpDepartmentApprovalResponse] = []
    for approval in rfp_approval_completion.get_all_section_approvals(ticket_id):
        snapshot = pipeline.get_department_snapshot(ticket_id, approval["department_id"])
        departments.append(
            RfpDepartmentApprovalResponse(
                department_id=approval["department_id"],
                approval_status=approval["approval_status"],
                attempt_number=approval["current_attempt_number"],
                request_changes_count=approval["request_changes_count"],
                request_changes_remaining=(snapshot or {}).get("request_changes_remaining") or 0,
                is_pending_decision=bool((snapshot or {}).get("is_pending_decision")),
                draft=_draft_response_from_snapshot(snapshot) if snapshot else None,
                approver=approval["approver"],
                decision_notes=approval["decision_notes"],
                approved_at=approval["approved_at"].isoformat() if approval["approved_at"] else None,
            )
        )

    ceo_row = rfp_approval_completion.get_ceo_approval(ticket_id)
    ceo_response: RfpCeoApprovalResponse | None = None
    if ceo_row is not None:
        ceo_snapshot = pipeline.get_ceo_snapshot(ticket_id)
        ceo_response = RfpCeoApprovalResponse(
            required=ceo_row["required"],
            estimated_annual_value=ceo_row["estimated_annual_value"],
            approval_status=ceo_row["approval_status"],
            is_pending_decision=bool((ceo_snapshot or {}).get("is_pending_decision")),
            approver=ceo_row["approver"],
            approved_at=ceo_row["approved_at"].isoformat() if ceo_row["approved_at"] else None,
        )

    arbitration_events = [
        RfpArbitrationEventResponse(
            id=event["id"],
            trigger_id=event["trigger_id"],
            arbiter=event["arbiter"],
            reason=event["reason"],
            affected_department_ids=json.loads(event["affected_department_ids"]),
            status=event["status"],
            created_at=event["created_at"].isoformat(),
            resolved_at=event["resolved_at"].isoformat() if event["resolved_at"] else None,
        )
        for event in rfp_approval_completion.get_all_arbitration_events(ticket_id)
    ]

    final_document_response: RfpFinalDocumentResponse | None = None
    final_document = rfp_approval_completion.get_final_document(ticket_id)
    if final_document is not None:
        final_document_response = RfpFinalDocumentResponse(
            ticket_id=final_document["ticket_id"],
            sections=[RfpFinalDocumentSectionResponse(**s) for s in final_document["sections"]],
            total_estimated_value=final_document["total_estimated_value"],
            generated_at=final_document["generated_at"].isoformat(),
        )

    return RfpApprovalStatusResponse(
        ticket_id=ticket_id,
        status=api_status if api_status in ("waiting_for_approval", "done") else "waiting_for_approval",
        departments=departments,
        ceo=ceo_response,
        arbitration_events=arbitration_events,
        final_document=final_document_response,
    )


@router.post("/tickets/{ticket_id}/approval/{department_id}/resume", response_model=RfpDecisionAcceptedResponse, status_code=202)
async def resume_department_approval(
    ticket_id: str, department_id: str, payload: RfpDecisionRequest, current_user: dict = Depends(require_any_user)
):
    """criterion 4: the explicit `resume` entry point — it resumes the
    EXISTING checkpoint (data/pipelines/rfp_approval_completion/
    pipeline.py's `Command(resume=...)`), it never restarts the
    pipeline. criterion 5: validated synchronously, right here, before
    ever enqueueing — an invalid decision gets an immediate 4xx and
    never reaches the background task. Same "submission response, poll
    GET .../approval for the applied result" convention as Part 2's own
    POST .../response (`request_changes` may call an LLM, so this stays
    async rather than blocking the request on it)."""
    _require_part3_ticket(ticket_id)

    try:
        rfp_approval_completion.validate_decision_preconditions(
            ticket_id,
            department_id,
            decision=payload.decision,
            approver=payload.approver,
            reviewed_attempt_number=payload.reviewed_attempt_number,
        )
    except rfp_approval_completion.NotAuthorizedReviewerError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except rfp_approval_completion.StaleDecisionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except rfp_approval_completion.RequestChangesExhaustedError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except rfp_approval_completion.ApprovalWorkflowError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        resume_department_decision_task.apply_async(
            args=[ticket_id, department_id],
            kwargs={
                "decision": payload.decision,
                "approver": payload.approver,
                "notes": payload.notes,
                "reviewed_attempt_number": payload.reviewed_attempt_number,
            },
            task_id=f"approval-resume-{ticket_id}-{department_id}-{uuid.uuid4()}",
        )
    except Exception as exc:
        logger.exception("Failed to enqueue department decision for ticket %s/%s", ticket_id, department_id)
        raise HTTPException(status_code=503, detail=f"Could not record the decision. Please try again: {exc}")

    return RfpDecisionAcceptedResponse(ticket_id=ticket_id, department_id=department_id, decision=payload.decision)


@router.post("/tickets/{ticket_id}/approval/ceo/resume", response_model=RfpDecisionAcceptedResponse, status_code=202)
async def resume_ceo_approval(ticket_id: str, payload: RfpCeoDecisionRequest, current_user: dict = Depends(require_any_user)):
    _require_part3_ticket(ticket_id)

    ceo_row = rfp_approval_completion.get_ceo_approval(ticket_id)
    if ceo_row is None:
        raise HTTPException(status_code=409, detail="The CEO gate has not been started for this ticket.")
    config = rfp_approval_completion._pipeline_config()  # noqa: SLF001 — read-only constant access, same module family
    if payload.approver.strip().lower() != config.CEO_NAME.strip().lower():
        raise HTTPException(status_code=403, detail=f"{payload.approver!r} is not the authorized CEO reviewer.")
    if ceo_row["approval_status"] != "pendiente":
        raise HTTPException(status_code=409, detail=f"CEO approval already reached a terminal decision ({ceo_row['approval_status']!r}).")

    try:
        resume_ceo_decision_task.apply_async(
            args=[ticket_id],
            kwargs={"decision": payload.decision, "approver": payload.approver},
            task_id=f"approval-ceo-resume-{ticket_id}-{uuid.uuid4()}",
        )
    except Exception as exc:
        logger.exception("Failed to enqueue CEO decision for ticket %s", ticket_id)
        raise HTTPException(status_code=503, detail=f"Could not record the CEO decision. Please try again: {exc}")

    return RfpDecisionAcceptedResponse(ticket_id=ticket_id, decision=payload.decision)


@router.get("/tickets/{ticket_id}/final-document", response_model=RfpFinalDocumentResponse)
async def get_final_document(ticket_id: str, current_user: dict = Depends(require_any_user)):
    _require_part3_ticket(ticket_id)
    final_document = rfp_approval_completion.get_final_document(ticket_id)
    if final_document is None:
        raise HTTPException(status_code=404, detail="The final document has not been generated yet.")
    return RfpFinalDocumentResponse(
        ticket_id=final_document["ticket_id"],
        sections=[RfpFinalDocumentSectionResponse(**s) for s in final_document["sections"]],
        total_estimated_value=final_document["total_estimated_value"],
        generated_at=final_document["generated_at"].isoformat(),
    )


@router.get("/tickets/{ticket_id}/approval/{department_id}/history", response_model=list[RfpDecisionHistoryEntryResponse])
async def get_department_decision_history(ticket_id: str, department_id: str, current_user: dict = Depends(require_any_user)):
    """criterion 6: "consultar su historial" — every decision EVER applied
    to this department's section (one entry per `apply_decision` node
    execution — criterion 9's own trace log, filtered to this
    department), oldest first."""
    _require_part3_ticket(ticket_id)
    traces = rfp_approval_completion.get_node_traces(ticket_id)
    return [
        RfpDecisionHistoryEntryResponse(
            decision=t["input_json"]["decision"],
            approver=t["input_json"]["approver"],
            notes=t["input_json"].get("notes"),
            resulting_approval_status=t["output_json"]["approval_status"],
            resulting_attempt_number=t["output_json"]["attempt_number"],
            created_at=t["created_at"].isoformat(),
        )
        for t in traces
        if t["department_id"] == department_id and t["node_name"] == "apply_decision"
    ]
