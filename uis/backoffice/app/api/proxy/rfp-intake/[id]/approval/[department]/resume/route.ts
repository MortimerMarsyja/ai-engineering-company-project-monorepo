import { proxyAuthenticated } from "@/lib/backend-proxy";

export async function POST(
  request: Request,
  { params }: { params: Promise<{ id: string; department: string }> },
) {
  const { id, department } = await params;
  return proxyAuthenticated(request, `/rfp-intake/tickets/${id}/approval/${department}/resume`, "POST");
}
