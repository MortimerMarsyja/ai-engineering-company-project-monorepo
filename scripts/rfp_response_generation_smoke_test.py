"""End-to-end smoke test for the RFP Response Generation pipeline
(Milestone 9 Part 2) against REAL infrastructure: real Postgres/Supabase
(DATABASE_URL), a real Celery worker process, the real LLM gateway, and
the real FastAPI app/route (POST/GET /api/v1/rfp-intake/tickets/{id}
and /response) driven in-process via httpx.ASGITransport — same
documented distinction as scripts/rfp_intake_smoke_test.py (NOT a
separately-running uvicorn server).

Runs Part 1 first (upload brasaland-request-1.pdf, the formal RFP that
activates all 4 departments) to get a real intake_complete ticket with
real department_sections, then triggers Part 2 on that SAME ticket and
polls it to a terminal state, verifying the section drafts and the
Part 2 -> Part 3 handoff DIRECTLY in Postgres. Cleans up everything
(test user, all rfp_* rows, uploaded PDF) at the end.

Run with the services/api virtualenv's Python from the repo root:

    services/api/.venv/bin/python scripts/rfp_response_generation_smoke_test.py

Prerequisites: real DATABASE_URL + REDIS_URL + LLM_GATEWAY_* (as this
checkout already has), and BOTH rfp_intake migrations applied
(20261222090000_create_rfp_intake_tables.sql AND
20261223090000_add_rfp_response_generation_tables.sql).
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

SAMPLE_PDF = _REPO_ROOT / "data" / "rfp-reqs-samples" / "brasaland-request-1.pdf"

POLL_TIMEOUT_SECONDS = 900
POLL_INTERVAL_SECONDS = 3


_WORKER_LOG_PATH = _REPO_ROOT / "scripts" / ".rfp_response_generation_worker.log"


def _start_worker() -> subprocess.Popen:
    log_fh = _WORKER_LOG_PATH.open("w")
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
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        text=True,
    )


async def _run() -> int:
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import delete, insert, select

    from app.core.security import create_access_token
    from app.main import app
    from app.models.rfp_intake_storage import (
        rfp_department_sections_table,
        rfp_handoffs_table,
        rfp_tickets_table,
    )
    from app.models.rfp_response_generation_storage import (
        rfp_response_handoffs_table,
        rfp_section_drafts_table,
    )
    from app.models.user_storage import users_table
    from app.services.users import engine as users_engine

    test_user_id = 900_000_002
    test_email = f"rfp-response-gen-smoke-{int(time.time())}@test.brasaland.invalid"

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
    time.sleep(5)

    ticket_id = None
    final_payload = {}

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", timeout=60.0) as client:
            print(f"\n[part1] uploading {SAMPLE_PDF.name}")
            with SAMPLE_PDF.open("rb") as fh:
                response = await client.post(
                    "/api/v1/rfp-intake/tickets",
                    headers=headers,
                    files={"file": (SAMPLE_PDF.name, fh, "application/pdf")},
                )
            assert response.status_code == 202, response.text
            ticket_id = response.json()["ticket_id"]
            print(f"  ticket_id={ticket_id}")

            deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
            status = "analyzing"
            while time.monotonic() < deadline:
                poll = await client.get(f"/api/v1/rfp-intake/tickets/{ticket_id}", headers=headers)
                status = poll.json()["status"]
                if status != "analyzing":
                    break
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
            assert status == "intake_complete", f"Part 1 did not complete: {status}"
            print(f"  Part 1 final status={status}")

            print("\n[part2] starting response generation")
            response = await client.post(f"/api/v1/rfp-intake/tickets/{ticket_id}/response", headers=headers)
            assert response.status_code == 202, response.text
            print(f"  initial status={response.json()['status']}")

            deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
            status = "drafting"
            while time.monotonic() < deadline:
                poll = await client.get(f"/api/v1/rfp-intake/tickets/{ticket_id}/response", headers=headers)
                final_payload = poll.json()
                status = final_payload["status"]
                if status in ("needs_human_review", "awaiting_approval", "failed"):
                    break
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
            print(f"  Part 2 final status={status}")
            assert status in ("needs_human_review", "awaiting_approval"), f"Part 2 did not reach a terminal state: {status} / {final_payload}"
    finally:
        print("\n[teardown] stopping the Celery worker")
        worker.terminate()
        try:
            worker.wait(timeout=10)
        except subprocess.TimeoutExpired:
            worker.kill()

    # ── Direct Postgres verification ──
    with users_engine.connect() as conn:
        draft_rows = conn.execute(
            select(rfp_section_drafts_table).where(rfp_section_drafts_table.c.ticket_id == ticket_id)
        ).all()
        handoff_row = conn.execute(
            select(rfp_response_handoffs_table).where(rfp_response_handoffs_table.c.ticket_id == ticket_id)
        ).first()
        assert len(draft_rows) > 0, "expected section-draft attempt rows in Postgres, found none"
        assert handoff_row is not None, "expected a Part 2 -> Part 3 handoff row in Postgres, found none"
        print(f"\n[db-verify] ticket {ticket_id}: {len(draft_rows)} section-draft attempt rows + 1 response handoff — confirmed in Postgres")

    for section in final_payload["sections"]:
        print(
            f"  department={section['department_id']:12s} status={section['status']:18s} "
            f"attempts_used={section['attempts_used']}"
        )

    # ── Cleanup ──
    print("\n[cleanup] removing test rows and test user")
    with users_engine.begin() as conn:
        conn.execute(delete(rfp_response_handoffs_table).where(rfp_response_handoffs_table.c.ticket_id == ticket_id))
        conn.execute(delete(rfp_section_drafts_table).where(rfp_section_drafts_table.c.ticket_id == ticket_id))
        conn.execute(delete(rfp_handoffs_table).where(rfp_handoffs_table.c.ticket_id == ticket_id))
        conn.execute(delete(rfp_department_sections_table).where(rfp_department_sections_table.c.ticket_id == ticket_id))
        conn.execute(delete(rfp_tickets_table).where(rfp_tickets_table.c.id == ticket_id))
        conn.execute(delete(users_table).where(users_table.c.id == test_user_id))

    import shutil

    ticket_dir = _REPO_ROOT / "data" / "raw" / "rfp_intake" / ticket_id
    if ticket_dir.is_dir():
        shutil.rmtree(ticket_dir)

    print("\n=== SMOKE TEST PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
