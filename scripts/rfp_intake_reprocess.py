"""Re-enqueue the RFP Intake pipeline for an existing ticket — for a
ticket stuck in `failed` (a technical error, see
app/tasks/rfp_intake.py's failure handling) or one an operator wants to
rerun after a fix. Safe to run on an already-`intake_complete` or
`descartado` ticket too: the pipeline's persistence helpers
(app/services/rfp_intake.py) are all idempotent upserts, so a rerun
overwrites the same rows rather than duplicating them (§4's idempotency
requirement).

Usage (from the repo root, with the services/api virtualenv):

    services/api/.venv/bin/python scripts/rfp_intake_reprocess.py <ticket_id>
"""

from __future__ import annotations

import sys
from pathlib import Path

_API_DIR = Path(__file__).resolve().parent.parent / "services" / "api"
sys.path.insert(0, str(_API_DIR))


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <ticket_id>", file=sys.stderr)
        return 2

    ticket_id = sys.argv[1]

    from app.services import rfp_intake
    from app.tasks.rfp_intake import process_rfp_intake

    ticket = rfp_intake.get_ticket(ticket_id)
    if ticket is None:
        print(f"No such ticket: {ticket_id}", file=sys.stderr)
        return 1

    print(f"Re-enqueueing ticket {ticket_id} (current status: {ticket['status']})")
    process_rfp_intake.apply_async(args=[ticket_id], task_id=f"{ticket_id}-retry-{__import__('uuid').uuid4()}")
    print("Enqueued — poll GET /api/v1/rfp-intake/tickets/{ticket_id} or check the worker logs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
