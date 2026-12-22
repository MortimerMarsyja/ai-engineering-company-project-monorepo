import type { RfpTicketStatusDetail, RfpTicketSubmission } from "./rfp-intake";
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
