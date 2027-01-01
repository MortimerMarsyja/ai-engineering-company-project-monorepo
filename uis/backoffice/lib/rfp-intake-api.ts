import type {
  RfpApprovalStatus,
  RfpDecision,
  RfpDecisionHistoryEntry,
  RfpFinalDocument,
  RfpResponseGenerationStatus,
  RfpTicketStatusDetail,
  RfpTicketSubmission,
} from "./rfp-intake";
import { authenticatedFetch } from "./authenticated-fetch";
import { ACCESS_DENIED_ACTION_MESSAGE, ApiError } from "./api-error";

async function buildApiError(res: Response, fallback: string): Promise<ApiError> {
  if (res.status === 403) {
    return new ApiError(ACCESS_DENIED_ACTION_MESSAGE, 403);
  }
  if (res.status === 404) {
    return new ApiError("We couldn't find that RFP ticket.", 404);
  }
  const json = await res.json().catch(() => null);
  const detail = typeof json?.detail === "string" ? json.detail : fallback;
  return new ApiError(detail, res.status);
}

export async function uploadRfp(file: File): Promise<RfpTicketSubmission> {
  const formData = new FormData();
  formData.append("file", file);

  const res = await authenticatedFetch("/api/proxy/rfp-intake", {
    method: "POST",
    body: formData,
  });

  if (!res.ok) {
    throw await buildApiError(res, "We couldn't upload that RFP. Please check the file and try again.");
  }
  return (await res.json()) as RfpTicketSubmission;
}

export async function fetchRfpTicket(ticketId: string): Promise<RfpTicketStatusDetail> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}`);

  if (!res.ok) {
    throw await buildApiError(res, "We couldn't load that RFP ticket.");
  }
  return (await res.json()) as RfpTicketStatusDetail;
}

// ---------------------------------------------------------------------
// Milestone 9 Part 2 — response generation.
// ---------------------------------------------------------------------

export async function startResponseGeneration(ticketId: string): Promise<void> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}/response`, { method: "POST" });
  if (!res.ok) {
    throw await buildApiError(res, "We couldn't start drafting the response.");
  }
}

export async function fetchResponseGenerationStatus(ticketId: string): Promise<RfpResponseGenerationStatus> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}/response`);
  if (!res.ok) {
    throw await buildApiError(res, "We couldn't load the drafting status.");
  }
  return (await res.json()) as RfpResponseGenerationStatus;
}

// ---------------------------------------------------------------------
// Milestone 9 Part 3 — approval, arbitration, final document.
// ---------------------------------------------------------------------

export async function startApprovalWorkflow(ticketId: string): Promise<void> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}/approval`, { method: "POST" });
  if (!res.ok) {
    throw await buildApiError(res, "We couldn't start the approval workflow.");
  }
}

export async function fetchApprovalStatus(ticketId: string): Promise<RfpApprovalStatus> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}/approval`);
  if (!res.ok) {
    throw await buildApiError(res, "We couldn't load the approval status.");
  }
  return (await res.json()) as RfpApprovalStatus;
}

export async function submitDepartmentDecision(
  ticketId: string,
  departmentId: string,
  decision: RfpDecision,
  approver: string,
  reviewedAttemptNumber: number,
  notes: string | null,
): Promise<void> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}/approval/${departmentId}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ decision, approver, reviewed_attempt_number: reviewedAttemptNumber, notes }),
  });
  if (!res.ok) {
    throw await buildApiError(res, "We couldn't record that decision.");
  }
}

export async function submitCeoDecision(
  ticketId: string,
  decision: "approve" | "reject",
  approver: string,
): Promise<void> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}/approval/ceo/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ decision, approver }),
  });
  if (!res.ok) {
    throw await buildApiError(res, "We couldn't record the CEO decision.");
  }
}

export async function fetchDepartmentDecisionHistory(ticketId: string, departmentId: string): Promise<RfpDecisionHistoryEntry[]> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}/approval/${departmentId}/history`);
  if (!res.ok) {
    throw await buildApiError(res, "We couldn't load the decision history.");
  }
  return (await res.json()) as RfpDecisionHistoryEntry[];
}

export async function fetchFinalDocument(ticketId: string): Promise<RfpFinalDocument> {
  const res = await authenticatedFetch(`/api/proxy/rfp-intake/${ticketId}/final-document`);
  if (!res.ok) {
    throw await buildApiError(res, "We couldn't load the final document.");
  }
  return (await res.json()) as RfpFinalDocument;
}
