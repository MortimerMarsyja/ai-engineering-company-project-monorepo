"""Ticket-scoped memory authorization gate — docs/designs/agent-memory.md
§1.7 / §9.1 (O-M1).

Brasaland has not confirmed, in writing, which of the two branches
applies:
  (a) global ticket access (any authenticated user, any ticket) is the
      intended v1 policy — `may_read_ticket()` would return True
      unconditionally, as an explicit, confirmed rule; or
  (b) that global access is an unexamined backend limitation, not a
      deliberate choice — ticket-scoped memory read AND write stay
      disabled until a real per-ticket rule exists.

§9.1 is explicit: if this remains undecided at implementation time,
ticket-scoped memory ships DISABLED (branch b) — it never defaults to
the permissive branch just because no one answered. That is exactly
what this module does: `TICKET_SCOPE_POLICY` reads an environment
variable that must be set to "global_access_confirmed" to enable branch
(a); any other value (including unset) is branch (b).

This governs ticket-scoped `agent_memory_facts` reads/writes (§5.1,
§3.4) and `agent_memory_episodes`/the `kind='episode'` proposal path
(§5.2, §4.2 Part A, §4.5) identically — both read and write, per §1.7's
own "read and write both disabled together" promise. It never governs
the live `query_incident` MCP call itself (§5.1's corrected note): no
per-ticket authorization exists anywhere in the real backend or MCP
layer today, and this module does not pretend otherwise.
"""

from __future__ import annotations

import os

_CONFIRMED_VALUE = "global_access_confirmed"


def ticket_scope_enabled() -> bool:
    """True only once Brasaland has explicitly confirmed branch (a) via
    AGENT_MEMORY_TICKET_ACCESS_POLICY=global_access_confirmed. Unset or
    any other value means branch (b): disabled."""
    return os.environ.get("AGENT_MEMORY_TICKET_ACCESS_POLICY", "") == _CONFIRMED_VALUE


def may_read_ticket(user_id: int, ticket_id: str) -> bool:
    """The single function §5.1/§5.2/§4.2/§4.5 call. Returns the same
    answer for every (user_id, ticket_id) pair — never "true for this
    ticket, false for that one" without a real per-ticket rule actually
    existing (there is none today)."""
    return ticket_scope_enabled()
