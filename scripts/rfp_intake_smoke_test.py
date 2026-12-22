"""End-to-end smoke test for the RFP Intake pipeline (Milestone 9 Part 1)
against REAL infrastructure: real Postgres/Supabase (DATABASE_URL), a
real Celery worker process (REDIS_URL as broker/backend), the real LLM
gateway, and the real FastAPI app/route (POST /api/v1/rfp-intake/tickets,
GET /api/v1/rfp-intake/tickets/{id}) driven in-process via
httpx.ASGITransport — NOT a separately-running uvicorn server, same
documented distinction as every other "real endpoint" check in this repo
(see tests/test_agent_router.py's module docstring for the same
convention).

Uploads the three real sample PDFs
(data/rfp-reqs-samples/brasaland-request-{1,2,3}.pdf), polls each ticket
to a terminal state, verifies the result DIRECTLY against Postgres (not
just the HTTP response), and cleans up everything it created (the test
user, the ticket/section/handoff rows, and the uploaded PDF copies) at
the end — nothing is left behind in the real database or filesystem.

Run with the services/api virtualenv's Python from the repo root:

    services/api/.venv/bin/python scripts/rfp_intake_smoke_test.py

Prerequisites: a real DATABASE_URL + REDIS_URL + LLM_GATEWAY_* already
configured (services/api/.env + repo-root .env, as this checkout already
has), and the rfp_intake tables migration already applied
(supabase/migrations/20261222090000_create_rfp_intake_tables.sql).
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_API_DIR = _REPO_ROOT / "services" / "api"
sys.path.insert(0, str(_API_DIR))

SAMPLES_DIR = _REPO_ROOT / "data" / "rfp-reqs-samples"
SAMPLES = {
    1: ("brasaland-request-1.pdf", "intake_complete", "formal"),
    2: ("brasaland-request-2.pdf", "intake_complete", "informal"),
    3: ("brasaland-request-3.pdf", "discarded", None),
}

POLL_TIMEOUT_SECONDS = 180
POLL_INTERVAL_SECONDS = 2


def _start_worker() -> subprocess.Popen:
    # --pool=solo: required on macOS — the default prefork/billiard pool
    # crashes with "ValueError: not enough values to unpack" (same
    # documented workaround used for every other Celery worker launched
    # during this project's real-infra verifications).
    return subprocess.Popen(
        [
            str(_API_DIR / ".venv" / "bin" / "celery"),
            "-A",
            "app.celery_app",
            "worker",
            "--loglevel=info",
            "--pool=solo",
            "--queues=celery",
        ],
        cwd=str(_API_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


async def _run() -> int:
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import delete, insert

    from app.core.security import create_access_token
    from app.main import app
    from app.models.rfp_intake_storage import (
        rfp_department_sections_table,
        rfp_handoffs_table,
        rfp_tickets_table,
    )
    from app.models.user_storage import users_table
    from app.services.users import engine as users_engine

    test_user_id = 900_000_001
    test_email = f"rfp-intake-smoke-{int(time.time())}@test.brasaland.invalid"

    print(f"[setup] creating temp test user id={test_user_id} ({test_email}) in real Postgres")
    with users_engine.begin() as conn:
        conn.execute(delete(users_table).where(users_table.c.id == test_user_id))
        conn.execute(
            insert(users_table).values(
                id=test_user_id,
                email=test_email,
                hashed_password="x",
                is_active=True,
                role="manager",
                created_at=datetime.now(timezone.utc),
            )
        )
    token = create_access_token(subject=str(test_user_id), role="manager")
    headers = {"Authorization": f"Bearer {token}"}

    print("[setup] starting a real Celery worker subprocess (--pool=solo)")
    worker = _start_worker()
    time.sleep(5)  # let the worker finish connecting to the broker

    ticket_ids: dict[int, str] = {}
    results: list[dict] = []

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for n, (filename, expected_status, expected_style) in SAMPLES.items():
                pdf_path = SAMPLES_DIR / filename
                print(f"\n[upload] request {n}: {filename}")
                with pdf_path.open("rb") as fh:
                    response = await client.post(
                        "/api/v1/rfp-intake/tickets",
                        headers=headers,
                        files={"file": (filename, fh, "application/pdf")},
                    )
                assert response.status_code == 202, f"upload failed: {response.status_code} {response.text}"
                ticket_id = response.json()["ticket_id"]
                ticket_ids[n] = ticket_id
                print(f"  ticket_id={ticket_id}  initial status={response.json()['status']}")

                deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
                status = "analyzing"
                payload = {}
                while time.monotonic() < deadline:
                    poll = await client.get(f"/api/v1/rfp-intake/tickets/{ticket_id}", headers=headers)
                    payload = poll.json()
                    status = payload["status"]
                    if status != "analyzing":
                        break
                    await asyncio.sleep(POLL_INTERVAL_SECONDS)

                print(f"  final observed status={status} (expected {expected_status})")
                assert status == expected_status, (
                    f"request {n}: expected status {expected_status!r}, got {status!r}: {payload}"
                )
                if expected_style is not None:
                    assert payload["document_style"] == expected_style, payload
                results.append({"n": n, "ticket_id": ticket_id, "status": status, "payload": payload})
    finally:
        print("\n[teardown] stopping the Celery worker")
        worker.terminate()
        try:
            worker.wait(timeout=10)
        except subprocess.TimeoutExpired:
            worker.kill()

    # ── Direct Postgres verification (never just trust the HTTP response) ──
    from sqlalchemy import select

    with users_engine.connect() as conn:
        for r in results:
            ticket_id = r["ticket_id"]
            sections = conn.execute(
                select(rfp_department_sections_table).where(
                    rfp_department_sections_table.c.ticket_id == ticket_id
                )
            ).all()
            handoff = conn.execute(
                select(rfp_handoffs_table).where(rfp_handoffs_table.c.ticket_id == ticket_id)
            ).first()
            if r["status"] == "intake_complete":
                assert len(sections) > 0, f"ticket {ticket_id}: expected department sections in Postgres, found none"
                assert handoff is not None, f"ticket {ticket_id}: expected a handoff row in Postgres, found none"
                print(f"[db-verify] ticket {ticket_id}: {len(sections)} department sections + 1 handoff — confirmed in Postgres")
            else:
                assert len(sections) == 0, f"ticket {ticket_id}: discarded RFP must have NO department sections, found {len(sections)}"
                assert handoff is None, f"ticket {ticket_id}: discarded RFP must have NO handoff, found one"
                print(f"[db-verify] ticket {ticket_id}: 0 department sections, 0 handoff — confirmed in Postgres (correctly discarded)")

    # ── Cleanup: remove everything this run created ──
    print("\n[cleanup] removing test tickets/sections/handoffs, test user, and uploaded PDFs")
    import shutil

    with users_engine.begin() as conn:
        for r in results:
            ticket_id = r["ticket_id"]
            conn.execute(delete(rfp_handoffs_table).where(rfp_handoffs_table.c.ticket_id == ticket_id))
            conn.execute(
                delete(rfp_department_sections_table).where(
                    rfp_department_sections_table.c.ticket_id == ticket_id
                )
            )
            conn.execute(delete(rfp_tickets_table).where(rfp_tickets_table.c.id == ticket_id))
        conn.execute(delete(users_table).where(users_table.c.id == test_user_id))

    raw_uploads_dir = _REPO_ROOT / "data" / "raw" / "rfp_intake"
    for r in results:
        ticket_dir = raw_uploads_dir / r["ticket_id"]
        if ticket_dir.is_dir():
            shutil.rmtree(ticket_dir)

    print("\n=== SMOKE TEST PASSED ===")
    for r in results:
        print(f"  request {r['n']}: ticket_id={r['ticket_id']} -> {r['status']}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
