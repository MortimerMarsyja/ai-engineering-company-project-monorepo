"""The only module that reads/writes `agent_memory_facts`,
`agent_memory_proposals`, and `agent_memory_episodes` — mirrors
app/services/task_tracking.py's "only this module touches these tables"
convention. See docs/designs/agent-memory.md §3, §4, §7.

Portability note on the design doc's CTE statements: `WITH closed AS
(UPDATE ... RETURNING ...) INSERT ... SELECT ... FROM closed` is valid
Postgres but SQLite's WITH clause does not accept DML inside a CTE
(confirmed empirically). The atomicity guarantee the design doc's CTEs
exist for — "the UPDATE and the dependent INSERT happen as one
indivisible unit, so a concurrent writer can never observe a half-done
edit" — is implemented here instead as two statements inside one
`engine.begin()` transaction, which gives the identical guarantee on
both Postgres and SQLite (the row lock/latch the first UPDATE takes is
held until COMMIT either way) without relying on Postgres-only syntax.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core.database import engine
from app.models.agent_memory_storage import (
    agent_memory_episodes_table,
    agent_memory_facts_table,
    agent_memory_proposals_table,
)


class ForbiddenMemoryContent(Exception):
    """Raised when a proposal's `proposed_value` contains content this
    module refuses to persist as durable memory.

    `docs/company-briefing.md` (an unrelated weekly cost/waste reporting
    pipeline) states no data-prohibition/PII policy for this feature,
    but the real briefing found during this audit —
    `docs/company-knowledge-base/brasaland-memory-politics.md`,
    Milestone 8 Part 1 — explicitly does, under "What must NEVER enter
    memory": (1) Brasa Points customer personal data beyond what's
    strictly operational (it lives in the CRM, not agent memory); (2)
    payroll figures or individual staff compensation; (3) one-off,
    non-repeatable content (handled separately — see
    `_check_forbidden_content`'s module-level note below; a one-off
    complaint is "not memorable", not "actively forbidden", so it is
    kept out by never passing the correction-intent/evidence bar in the
    first place, not by this exception).

    This guard checks `proposed_value` — never `field_name` — on
    purpose: an otherwise-permitted field_name (e.g. 'customer_note')
    does not make its VALUE admissible. A severe-allergy/health detail,
    a payment-card-like number, a payroll amount, or a national-ID/
    home-address-shaped personal detail is rejected regardless of which
    field_name it was filed under.

    Checked at BOTH boundaries, independently (defense in depth):
    `create_proposal()` (before anything is even proposed) and the
    approve branch of `resolve_proposal()` (before the fact/episode
    write), so a proposal that somehow reached `pending`/`edited_pending`
    with forbidden content (e.g. via a future edit path) still cannot be
    saved."""


_FORBIDDEN_CONTENT_PATTERNS: tuple[re.Pattern, ...] = (
    # Payment-card-like digit sequences (13-19 digits, optionally
    # grouped) — never a legitimate ticket/preference correction.
    re.compile(r"(?:\d[ -]?){13,19}"),
    # Severe/life-threatening allergy or health detail — real domain
    # content exists for this (docs/company-knowledge-base/
    # brasaland-menu-allergens.en.md's customer-allergy protocol), but
    # recording WHICH specific severe condition a named customer has, as
    # a durable, globally-reusable "fact", is exactly the kind of
    # free-text health data a controlled vocabulary is meant to exclude
    # — the live allergy protocol in that document already handles this
    # per-order, it does not need a cross-ticket memory of it.
    re.compile(r"alerg\w*\s+(?:sever\w*|anafil\w*|mortal\w*|grave)", re.IGNORECASE),
    re.compile(r"reacci[oó]n\s+anafil[aá]ctica", re.IGNORECASE),
    # Payroll / individual compensation figures — brasaland-memory-
    # politics.md's "What must NEVER enter memory", item 2.
    re.compile(r"(?:salario|n[oó]mina|payroll|sueldo|compensaci[oó]n)[^.]{0,60}?\$\s*[\d.,]{4,}", re.IGNORECASE),
    # Brasa Points customer personal data beyond what's operationally
    # necessary — item 1. A national-ID-shaped number (Colombian cédula,
    # 6-10 digits) or a street-address-shaped string is non-operational
    # personal data regardless of which loyalty-program context it's
    # attached to; Brasa Points balances/tiers themselves (operational)
    # are NOT matched by this — only identity/address-shaped content is.
    re.compile(r"c[eé]dula\s*(?:de\s*ciudadan[ií]a)?\s*(?:n[úu]mero)?\s*[:#]?\s*\d{6,10}", re.IGNORECASE),
    re.compile(r"\b(?:cra|calle|avenida|av)\.?\s*\d+[a-z]?\s*#\s*\d+\s*-\s*\d+", re.IGNORECASE),
)


def contains_forbidden_content(value: str) -> bool:
    """Non-raising check against the same patterns `_check_forbidden_content`
    enforces at the memory-write boundary. Milestone 8 Part 2's output
    guardrail (guardrails.py:validate_output) reuses this directly — a
    value forbidden to SAVE as memory is equally forbidden to SPEAK in
    an answer, so the two checks share one pattern set rather than
    drifting apart."""
    return any(pattern.search(value) for pattern in _FORBIDDEN_CONTENT_PATTERNS)


def _check_forbidden_content(value: str) -> None:
    """Inspects `value` (the proposal's content) — never the field_name
    it was filed under; see `ForbiddenMemoryContent`'s docstring."""
    if contains_forbidden_content(value):
        raise ForbiddenMemoryContent(
            f"proposed_value contains content this module refuses to persist as durable memory: {value!r}"
        )


class ProposalAlreadyPending(Exception):
    """Raised by create_proposal() when a pending proposal already exists
    for this (user_id, conversation_id) — the caller must re-fetch it via
    get_pending_proposal() and resolve the incoming message against THAT
    one instead (docs/designs/agent-memory.md §3.7's concurrent-insert
    handling)."""


@dataclass(frozen=True, slots=True)
class ProposalDecision:
    intent: Literal["approve", "reject", "edit", "topic_change", "ambiguous"]
    confidence: Literal["high", "low"] = "high"
    requested_changes: str | None = None
    additional_query: str | None = None


@dataclass(frozen=True, slots=True)
class ResolveOutcome:
    status: Literal["approved", "rejected", "discarded", "stale", "edited_pending"]
    applied_fact_id: str | None = None
    applied_episode_id: str | None = None
    new_proposal: dict | None = None  # the fresh pending row created by an edit
    current_proposal: dict | None = None  # populated on "stale" — the version actually pending now


def _row_to_dict(row) -> dict[str, Any]:
    return dict(row._mapping)


def _get_session() -> Session:
    return Session(engine)


# ── Facts ──────────────────────────────────────────────────────────────


def load_facts(*, user_id: int, ticket_id: str | None, branch: str | None = None) -> list[dict]:
    """§5.1 — user-scoped facts are always included; ticket-scoped facts
    only if `ticket_id` is given (the caller has already applied §1.7's
    authz gate before calling this with a non-None ticket_id).

    `branch` (added for the Milestone 8 Part 1 briefing audit —
    docs/company-knowledge-base/brasaland-memory-politics.md — see
    §3.1/§3.3's revision in docs/designs/agent-memory.md) includes
    scope_type='branch' facts for that exact branch name when given.
    Branch-scoped facts are NOT gated by §1.7/O-M1 — they never read or
    write a ticket, so there is no per-ticket access decision to apply;
    exact equality on `scope_id` is what keeps a Medellín correction from
    ever surfacing for a Bogotá query, the same mechanism §8's "Isolation
    across branches" row already relies on for episodes."""
    with _get_session() as db:
        stmt = select(agent_memory_facts_table).where(
            agent_memory_facts_table.c.superseded_at.is_(None)
        )
        clauses = [
            (agent_memory_facts_table.c.scope_type == "user")
            & (agent_memory_facts_table.c.scope_id == str(user_id))
        ]
        if ticket_id is not None:
            clauses.append(
                (agent_memory_facts_table.c.scope_type == "ticket")
                & (agent_memory_facts_table.c.scope_id == ticket_id)
            )
        if branch is not None:
            clauses.append(
                (agent_memory_facts_table.c.scope_type == "branch")
                & (agent_memory_facts_table.c.scope_id == branch)
            )
        combined = clauses[0]
        for clause in clauses[1:]:
            combined = combined | clause
        stmt = stmt.where(combined)
        return [_row_to_dict(row) for row in db.execute(stmt).all()]


def record_fact(
    *,
    scope_type: str,
    scope_id: str,
    field_name: str,
    field_value: str,
    evidence_ticket_id: str,
    source_run_id: str,
    created_by: int | None,
) -> dict:
    """§3.2 — supersede the current row for this key (if any) and insert
    the new one, inside one transaction (see module docstring).

    Three ordered steps, found and fixed in the O-M11 pass — a single
    UPDATE-then-INSERT (the original order) fails Postgres's
    `superseded_by` foreign key (it references `new_id` before that row
    exists); a single INSERT-then-UPDATE fails the OTHER way, tripping
    `agent_memory_facts_current_idx` (the new, not-yet-superseded row
    and the still-not-yet-superseded old row both match the partial
    unique index's predicate at once). Neither failure is a concurrency
    race — both are deterministic on every real second correction for an
    already-current key, which is exactly why no prior test caught this
    (every existing edit-cycle test only edits a PROPOSAL before its
    first approval, never supersedes an already-approved fact). The
    design doc's own §3.2 CTE closes this in one atomic Postgres
    statement, but SQLite (this repo's test fixture) has no equivalent
    data-modifying-CTE feature, so the fix here is three plain
    statements — still one DB transaction (`engine.begin()`), portable
    to both backends via `UPDATE ... RETURNING`, which both support:
      1. Supersede the old row's `superseded_at` ONLY (never
         `superseded_by` yet) — this alone clears it from the partial
         unique index's predicate, with nothing yet to reference the
         not-yet-inserted new row.
      2. Insert the new row — no unique-index conflict now (step 1
         already excluded the old row), no FK target needed yet.
      3. Point the old row's `superseded_by` at the new row's real id,
         now that it exists.
    """
    new_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        superseded_ids = conn.execute(
            update(agent_memory_facts_table)
            .where(
                agent_memory_facts_table.c.scope_type == scope_type,
                agent_memory_facts_table.c.scope_id == scope_id,
                agent_memory_facts_table.c.field_name == field_name,
                agent_memory_facts_table.c.superseded_at.is_(None),
            )
            .values(superseded_at=now)
            .returning(agent_memory_facts_table.c.id)
        ).scalars().all()
        conn.execute(
            insert(agent_memory_facts_table).values(
                id=new_id,
                scope_type=scope_type,
                scope_id=scope_id,
                field_name=field_name,
                field_value=field_value,
                evidence_ticket_id=evidence_ticket_id,
                source_run_id=source_run_id,
                created_by=created_by,
                created_at=now,
            )
        )
        if superseded_ids:
            conn.execute(
                update(agent_memory_facts_table)
                .where(agent_memory_facts_table.c.id.in_(superseded_ids))
                .values(superseded_by=new_id)
            )
        row = conn.execute(
            select(agent_memory_facts_table).where(agent_memory_facts_table.c.id == new_id)
        ).one()
        return _row_to_dict(row)


# ── Proposals ──────────────────────────────────────────────────────────


def get_pending_proposal(*, user_id: int, conversation_id: str) -> dict | None:
    """§3.6 — scoped by the exact same (user_id, conversation_id) pair
    the unique index enforces, matching only status='pending' (never
    'edited_pending', which is terminal — see the migration's index
    comment)."""
    with _get_session() as db:
        stmt = select(agent_memory_proposals_table).where(
            agent_memory_proposals_table.c.user_id == user_id,
            agent_memory_proposals_table.c.conversation_id == conversation_id,
            agent_memory_proposals_table.c.status == "pending",
        )
        if db.bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        row = db.execute(stmt).first()
        return _row_to_dict(row) if row is not None else None


def create_proposal(
    *,
    kind: str,
    user_id: int,
    conversation_id: str,
    scope_type: str,
    scope_id: str,
    field_name: str,
    proposed_value: str,
    evidence_ticket_id: str,
    source_run_id: str,
) -> dict:
    """§3.5/§4.2 — raises ProposalAlreadyPending (not a 500) if the
    unique index already has a pending row for this (user_id,
    conversation_id); the caller must re-fetch and resolve against it
    instead (§3.7's concurrent-insert handling).

    Raises ForbiddenMemoryContent (checked BEFORE anything is persisted)
    if `proposed_value` matches the forbidden-content guard above — this
    is the "blocked at propose" half of that guard."""
    _check_forbidden_content(proposed_value)
    new_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    # A Python-level pre-check (cheap, avoids a round-trip to find out
    # what the caller can usually already tell from context), but the
    # REAL guarantee is the unique index — the insert below is what's
    # actually race-safe under two concurrent create_proposal() calls.
    existing = get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    if existing is not None:
        raise ProposalAlreadyPending()
    try:
        with engine.begin() as conn:
            conn.execute(
                insert(agent_memory_proposals_table).values(
                    id=new_id,
                    kind=kind,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    field_name=field_name,
                    proposed_value=proposed_value,
                    evidence_ticket_id=evidence_ticket_id,
                    source_run_id=source_run_id,
                    status="pending",
                    created_at=now,
                )
            )
            row = conn.execute(
                select(agent_memory_proposals_table).where(agent_memory_proposals_table.c.id == new_id)
            ).one()
            return _row_to_dict(row)
    except IntegrityError as exc:
        # Only the unique-pending-proposal index collision means "already
        # pending" — any other integrity error (e.g. evidence_ticket_id
        # not actually referencing a real incident) is a real bug and
        # must propagate, not be silently swallowed as if a pending row
        # existed when it doesn't (get_pending_proposal() would then
        # return None, and the caller's "already pending" message would
        # crash on it).
        if get_pending_proposal(user_id=user_id, conversation_id=conversation_id) is not None:
            raise ProposalAlreadyPending() from exc
        raise


def _enqueue_episode_indexing(episode_id: str) -> None:
    # Imported here, not at module top, to avoid a circular import
    # (app.tasks.agent_memory imports this module) — same pattern as
    # services that enqueue Celery tasks elsewhere in this codebase.
    from app.tasks.agent_memory import index_episode

    index_episode.delay(episode_id)


def _current_row(conn, proposal_id: str) -> dict | None:
    row = conn.execute(
        select(agent_memory_proposals_table).where(agent_memory_proposals_table.c.id == proposal_id)
    ).first()
    return _row_to_dict(row) if row is not None else None


def resolve_proposal(pending: dict, decision: ProposalDecision) -> ResolveOutcome:
    """§3.7 — applies the decision via a CAS anchored to `pending["id"]`
    (the exact row the caller already fetched/pinned), never "whatever is
    currently pending". Every statement here matches only
    `status = 'pending'` — narrowed in design review so an Approve/
    Reject/Discard in flight can never succeed against a row a
    concurrent Edit has already moved to 'edited_pending' (§3.7's second
    worked example), in either lock-ordering.
    """
    proposal_id = pending["id"]
    now = datetime.now(timezone.utc)

    if decision.intent == "edit":
        return _apply_edit(pending, decision, now)

    if decision.intent == "approve":
        # Defense in depth — the same guard create_proposal() already
        # applied, re-checked here at the save boundary itself, so a
        # proposal that reached 'pending'/'edited_pending' with
        # forbidden content via any other path (e.g. a future edit flow
        # that doesn't re-run create_proposal()) still cannot be saved.
        _check_forbidden_content(pending["proposed_value"])
        episode_id_to_index: str | None = None
        with engine.begin() as conn:
            result = conn.execute(
                update(agent_memory_proposals_table)
                .where(
                    agent_memory_proposals_table.c.id == proposal_id,
                    agent_memory_proposals_table.c.status == "pending",
                )
                .values(status="approved", decided_at=now)
            )
            if result.rowcount == 0:
                current = _current_row(conn, proposal_id)
                return ResolveOutcome(status="stale", current_proposal=current)

            if pending["kind"] == "fact":
                fact_id = _record_fact_in_conn(conn, pending, now)
                conn.execute(
                    update(agent_memory_proposals_table)
                    .where(agent_memory_proposals_table.c.id == proposal_id)
                    .values(applied_fact_id=fact_id)
                )
                return ResolveOutcome(status="approved", applied_fact_id=fact_id)

            episode_id_to_index = _record_episode_in_conn(conn, pending, now)
        # §4.3 Part B, step 3 — enqueued AFTER the transaction above has
        # committed (the `with engine.begin()` block's __exit__ already
        # ran by this point), never inside it: the Celery enqueue is a
        # separate, non-transactional call, and a crash between commit
        # and this line is exactly what the pending-episode reconciliation
        # sweep (app/tasks/agent_memory.py:reconcile_pending_episodes)
        # recovers from.
        _enqueue_episode_indexing(episode_id_to_index)
        return ResolveOutcome(status="approved", applied_episode_id=episode_id_to_index)

    # reject / topic_change / ambiguous -> 'rejected' or 'discarded'
    outcome_status = "rejected" if decision.intent == "reject" else "discarded"
    with engine.begin() as conn:
        result = conn.execute(
            update(agent_memory_proposals_table)
            .where(
                agent_memory_proposals_table.c.id == proposal_id,
                agent_memory_proposals_table.c.status == "pending",
            )
            .values(status=outcome_status, decided_at=now)
        )
        if result.rowcount == 0:
            current = _current_row(conn, proposal_id)
            return ResolveOutcome(status="stale", current_proposal=current)
    return ResolveOutcome(status=outcome_status)


def _apply_edit(pending: dict, decision: ProposalDecision, now: datetime) -> ResolveOutcome:
    # §3.7: "the edited value is re-validated against the same evidence
    # rule... before this statement ever runs" — the forbidden-content
    # guard is part of that same re-validation.
    _check_forbidden_content(decision.requested_changes or pending["proposed_value"])
    proposal_id = pending["id"]
    new_id = str(uuid.uuid4())
    with engine.begin() as conn:
        result = conn.execute(
            update(agent_memory_proposals_table)
            .where(
                agent_memory_proposals_table.c.id == proposal_id,
                agent_memory_proposals_table.c.status == "pending",
            )
            .values(status="edited_pending", decided_at=now)
        )
        if result.rowcount == 0:
            current = _current_row(conn, proposal_id)
            return ResolveOutcome(status="stale", current_proposal=current)

        conn.execute(
            insert(agent_memory_proposals_table).values(
                id=new_id,
                kind=pending["kind"],
                user_id=pending["user_id"],
                conversation_id=pending["conversation_id"],
                scope_type=pending["scope_type"],
                scope_id=pending["scope_id"],
                field_name=pending["field_name"],
                proposed_value=decision.requested_changes or pending["proposed_value"],
                evidence_ticket_id=pending["evidence_ticket_id"],
                source_run_id=pending["source_run_id"],
                status="pending",
                previous_proposal_id=proposal_id,
                created_at=now,
            )
        )
        new_row = conn.execute(
            select(agent_memory_proposals_table).where(agent_memory_proposals_table.c.id == new_id)
        ).one()
        return ResolveOutcome(status="edited_pending", new_proposal=_row_to_dict(new_row))


def _record_fact_in_conn(conn, pending: dict, now: datetime) -> str:
    """Same three-step ordering fix as `record_fact()` above, and for
    the identical reason — see that function's docstring."""
    new_id = str(uuid.uuid4())
    superseded_ids = conn.execute(
        update(agent_memory_facts_table)
        .where(
            agent_memory_facts_table.c.scope_type == pending["scope_type"],
            agent_memory_facts_table.c.scope_id == pending["scope_id"],
            agent_memory_facts_table.c.field_name == pending["field_name"],
            agent_memory_facts_table.c.superseded_at.is_(None),
        )
        .values(superseded_at=now)
        .returning(agent_memory_facts_table.c.id)
    ).scalars().all()
    conn.execute(
        insert(agent_memory_facts_table).values(
            id=new_id,
            scope_type=pending["scope_type"],
            scope_id=pending["scope_id"],
            field_name=pending["field_name"],
            field_value=pending["proposed_value"],
            evidence_ticket_id=pending["evidence_ticket_id"],
            source_run_id=pending["source_run_id"],
            created_by=pending["user_id"],
            created_at=now,
        )
    )
    if superseded_ids:
        conn.execute(
            update(agent_memory_facts_table)
            .where(agent_memory_facts_table.c.id.in_(superseded_ids))
            .values(superseded_by=new_id)
        )
    return new_id


def _record_episode_in_conn(conn, pending: dict, now: datetime) -> str:
    draft = json.loads(pending["proposed_value"])
    episode_id = str(uuid.uuid4())
    qdrant_point_id = episode_point_id(episode_id)
    conn.execute(
        insert(agent_memory_episodes_table).values(
            id=episode_id,
            incident_id=pending["scope_id"],
            branch=draft["branch"],
            category=draft["category"],
            symptom=draft["symptom"],
            context=json.dumps(draft.get("context")) if draft.get("context") is not None else None,
            actions=draft["actions"],
            confirmed_outcome=draft["confirmed_outcome"],
            satisfaction_score=draft["satisfaction_score"],
            resolved_by=None,
            is_active=True,
            created_at=now,
            qdrant_point_id=qdrant_point_id,
            qdrant_indexed_at=None,
        )
    )
    return episode_id


# Fixed, non-random namespace — deterministic point IDs, same pattern as
# data/pipelines/knowledge-base-rag/indexing.py's own _ID_NAMESPACE.
_EPISODE_ID_NAMESPACE = uuid.UUID("3b9e2c5a-7e8e-4b7a-9d9a-8f6f0b5c2a11")


def episode_point_id(episode_id: str) -> str:
    return str(uuid.uuid5(_EPISODE_ID_NAMESPACE, f"episode:{episode_id}"))


def propose_episode_if_eligible(
    *, incident: dict, user_id: int, conversation_id: str
) -> dict | None:
    """§4.2 Part A / §4.5 — creates a `kind='episode'` proposal when the
    incident already has sufficient evidence (resolved + satisfaction_score
    + resolution_notes) AND no episode/pending-episode-proposal already
    exists for it. Returns None (no-op) when ineligible, already covered,
    or when a proposal is already pending for this (user_id,
    conversation_id) — this is a best-effort trigger, never a hard
    requirement the caller must react to.

    The caller is responsible for the §1.7 authz gate (`authz.
    may_read_ticket()`) — this function does not call it itself, so it
    stays usable from contexts that have already checked (both §4.2's
    immediate-resolution hook and §4.5's lazy lookup check it themselves,
    at the point they decide whether to call this at all).
    """
    if incident.get("status") != "resolved":
        return None
    if incident.get("satisfaction_score") is None or not incident.get("resolution_notes"):
        return None

    with _get_session() as db:
        existing_episode = db.execute(
            select(agent_memory_episodes_table.c.id).where(
                agent_memory_episodes_table.c.incident_id == incident["id"]
            )
        ).first()
    if existing_episode is not None:
        return None

    draft = json.dumps(
        {
            "symptom": f"{incident['title']} — {incident['description']}",
            "context": None,
            "actions": incident["resolution_notes"],
            "confirmed_outcome": f"resuelto, satisfacción {incident['satisfaction_score']}/5",
            "branch": incident["branch"],
            "category": incident["category"],
            "satisfaction_score": incident["satisfaction_score"],
        }
    )
    try:
        return create_proposal(
            kind="episode",
            user_id=user_id,
            conversation_id=conversation_id,
            scope_type="ticket",
            scope_id=incident["id"],
            field_name="episode",
            proposed_value=draft,
            evidence_ticket_id=incident["id"],
            source_run_id="",
        )
    except ProposalAlreadyPending:
        return None


def sweep_expired_proposals(*, older_than_seconds: int) -> int:
    """§3.9 — marks any 'pending' row older than the threshold as
    'expired'. Never 'edited_pending', which is already terminal."""
    cutoff = datetime.now(timezone.utc).timestamp() - older_than_seconds
    cutoff_dt = datetime.fromtimestamp(cutoff, tz=timezone.utc)
    with engine.begin() as conn:
        result = conn.execute(
            update(agent_memory_proposals_table)
            .where(
                agent_memory_proposals_table.c.status == "pending",
                agent_memory_proposals_table.c.created_at < cutoff_dt,
            )
            .values(status="expired", decided_at=datetime.now(timezone.utc))
        )
        return result.rowcount


# ── Episodes (read side helpers used by the pending-episode reconciliation
#    job / tests; the Qdrant upsert itself lives in app/tasks/agent_memory.py) ──


def get_episode(episode_id: str) -> dict | None:
    with _get_session() as db:
        row = db.execute(
            select(agent_memory_episodes_table).where(agent_memory_episodes_table.c.id == episode_id)
        ).first()
        return _row_to_dict(row) if row is not None else None


def mark_episode_indexed(episode_id: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(agent_memory_episodes_table)
            .where(agent_memory_episodes_table.c.id == episode_id)
            .values(qdrant_indexed_at=datetime.now(timezone.utc))
        )


def pending_episode_ids(*, older_than_seconds: int = 0) -> list[str]:
    cutoff_dt = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() - older_than_seconds, tz=timezone.utc
    )
    with _get_session() as db:
        rows = db.execute(
            select(agent_memory_episodes_table.c.id).where(
                agent_memory_episodes_table.c.qdrant_indexed_at.is_(None),
                agent_memory_episodes_table.c.created_at < cutoff_dt,
            )
        ).all()
        return [row[0] for row in rows]


def expired_episode_ids(*, older_than_days: int = 365) -> list[str]:
    """§4.4's retirement sweep source query — every still-active episode
    older than the retention window (12 months by default)."""
    cutoff_dt = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() - older_than_days * 86400, tz=timezone.utc
    )
    with _get_session() as db:
        rows = db.execute(
            select(agent_memory_episodes_table.c.id).where(
                agent_memory_episodes_table.c.is_active.is_(True),
                agent_memory_episodes_table.c.created_at < cutoff_dt,
            )
        ).all()
        return [row[0] for row in rows]


def retire_episode(episode_id: str) -> dict | None:
    """§4.4 layer 1 — CAS: only a currently-active row is retired, so a
    retried sweep never double-retires (and never clobbers
    `retired_at`). Returns the updated row (for the Qdrant payload
    re-upsert/point delete that follow, §4.4 layers 1-2), or None if the
    row was already retired or doesn't exist."""
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        result = conn.execute(
            update(agent_memory_episodes_table)
            .where(
                agent_memory_episodes_table.c.id == episode_id,
                agent_memory_episodes_table.c.is_active.is_(True),
            )
            .values(is_active=False, retired_at=now)
        )
        if result.rowcount == 0:
            return None
        row = conn.execute(
            select(agent_memory_episodes_table).where(agent_memory_episodes_table.c.id == episode_id)
        ).one()
        return _row_to_dict(row)
