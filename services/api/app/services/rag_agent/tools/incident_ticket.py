"""Read-only ticket-lookup tool, backed by the real Incident Manager
(app/services/incidents.py) — the same service `GET /incidents` and
`GET /incidents/{id}` call.

Transport decision: in-process call, not HTTP. The Incident Manager
lives in this same `services/api` package (app/services/incidents.py),
so an HTTP round-trip to itself would add a network hop, a second auth
hand-off, and a second place for the 5s timeout to be enforced, for zero
isolation benefit — `kb_rag.py`'s bridge to the *separate*
`data/pipelines/knowledge-base-rag/` package is the opposite case (a
genuinely different, non-importable package) and HTTP still isn't used
there either. See this package's README's "Tools" section.

Only `get_incident_by_id` and `list_incidents` are imported below —
deliberately, not `create_incident`/`update_incident`/
`update_incident_status`. This tool cannot write a ticket; it doesn't
have the names to do so even if a future change to this file tried to
misuse it that way.

Authorization: this tool applies no filtering of its own. It runs with
exactly the same read access `GET /incidents`/`GET /incidents/{id}`
already grant any authenticated user (see app/core/deps.py:
`get_current_user`/`require_any_user` — there is no per-ticket ownership
or tenant check in this schema today; `customer_id`/`reporter_id` are
free-text legacy codes, not foreign keys to any `users` row — confirmed
by reading app/models/incident_storage.py's own docstring). The agent
endpoint (app/routers/agent.py) requires the same authenticated caller
before a run ever starts, so this tool never runs with a more privileged
credential than the human who asked the question already has through
the ordinary REST endpoints. `ToolOutcome.ACCESS_DENIED` is kept in the
result vocabulary for forward compatibility (e.g. if per-tenant
filtering is ever added to the Incident Manager and raises a
`PermissionError`), but is unreachable today — documented here rather
than faked with a rule that doesn't exist.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

from app.models.schemas import IncidentCategory, IncidentOrigin, IncidentStatus
from app.services.incidents import get_incident_by_id, list_incidents
from app.services.rag_agent.tools.contracts import ToolOutcome, ToolTimeoutError, run_with_timeout

logger = logging.getLogger(__name__)

MAX_SEARCH_RESULTS = 5


class TicketQueryArgs(BaseModel):
    """Exactly the lookup the Incident Manager itself supports — no
    invented fields. `ticket_id` goes straight to `get_incident_by_id`;
    any of the filter fields go to `list_incidents` (the same filters
    `GET /incidents` accepts). At least one of the two must be given —
    this model refuses to validate a call with nothing to look up, so
    the graph can never "query a supposed ticket" (see this package's
    README)."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    ticket_id: str | None = None
    status: IncidentStatus | None = None
    category: IncidentCategory | None = None
    branch: str | None = None
    origin: IncidentOrigin | None = None
    search: str | None = None

    @model_validator(mode="after")
    def _at_least_one_criterion(self) -> "TicketQueryArgs":
        if not self.ticket_id and not any(
            [self.status, self.category, self.branch, self.origin, self.search]
        ):
            raise ValueError(
                "TicketQueryArgs requires ticket_id or at least one filter "
                "(status/category/branch/origin/search)"
            )
        return self


@dataclass(frozen=True, slots=True)
class TicketQueryResult:
    outcome: ToolOutcome
    ticket: dict[str, Any] | None = None
    matches: list[dict[str, Any]] | None = None
    error_message: str | None = None


def _run(args: TicketQueryArgs) -> TicketQueryResult:
    if args.ticket_id:
        ticket = get_incident_by_id(args.ticket_id)
        if ticket is None:
            return TicketQueryResult(outcome=ToolOutcome.NOT_FOUND)
        return TicketQueryResult(outcome=ToolOutcome.FOUND, ticket=ticket)

    rows, total = list_incidents(
        status=args.status.value if args.status else None,
        category=args.category,
        branch=args.branch,
        origin=args.origin.value if args.origin else None,
        search=args.search,
        page=1,
        limit=MAX_SEARCH_RESULTS,
    )
    if not rows:
        return TicketQueryResult(outcome=ToolOutcome.NOT_FOUND)
    return TicketQueryResult(outcome=ToolOutcome.FOUND, matches=rows)


def query_ticket(args: TicketQueryArgs, *, timeout: float | None = None) -> TicketQueryResult:
    """Look up one ticket (or a short list of matches) through the real
    Incident Manager. Never raises for "not found" or for an
    infrastructure failure — both come back as an explicit
    `TicketQueryResult.outcome` so the graph can route on it instead of
    needing a try/except around every call site.
    """
    try:
        return run_with_timeout(lambda: _run(args), timeout=timeout)
    except ToolTimeoutError:
        return TicketQueryResult(outcome=ToolOutcome.TIMEOUT, error_message="Ticket lookup timed out")
    except PermissionError as exc:  # unreachable today — see module docstring
        return TicketQueryResult(outcome=ToolOutcome.ACCESS_DENIED, error_message=str(exc))
    except Exception:
        # Real cause stays server-side (logs only) — never echoed to the
        # caller, same rule app/routers/incidents.py already follows for
        # its own unexpected-error paths.
        logger.exception("query_ticket failed for args=%r", args.model_dump(exclude_none=True))
        return TicketQueryResult(
            outcome=ToolOutcome.ERROR,
            error_message="The ticket system could not be reached right now",
        )
