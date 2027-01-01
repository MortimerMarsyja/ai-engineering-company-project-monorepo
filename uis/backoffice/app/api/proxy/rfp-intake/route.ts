import { NextResponse } from "next/server";

// Multipart upload — forwarded as-is (no JSON Content-Type override),
// same pattern as app/api/proxy/incidents/analyze/route.ts. See
// lib/backend-proxy.ts for why BACKEND_INTERNAL_URL takes precedence
// (this route handler runs server-side, inside the Docker network).
const BACKEND_URL =
  process.env.BACKEND_INTERNAL_URL ??
  process.env.NEXT_PUBLIC_API_URL ??
  "http://localhost:8000/api/v1";

export async function POST(request: Request) {
  const authorization = request.headers.get("authorization");
  if (!authorization) {
    return NextResponse.json({ detail: "Not authenticated" }, { status: 401 });
  }

  try {
    const formData = await request.formData();
    const response = await fetch(`${BACKEND_URL}/rfp-intake/tickets`, {
      method: "POST",
      headers: { Authorization: authorization },
      body: formData,
    });
    const body = await response.text();

    return new NextResponse(body, {
      status: response.status,
      headers: { "Content-Type": "application/json" },
    });
  } catch {
    return NextResponse.json(
      { detail: "RFP intake service is unavailable" },
      { status: 503 },
    );
  }
}
