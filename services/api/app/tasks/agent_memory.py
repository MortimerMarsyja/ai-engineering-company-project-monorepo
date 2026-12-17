"""Celery tasks for agent-memory episode indexing and the reconciliation
sweeps — docs/designs/agent-memory.md §4.3/§4.4/§3.9. Same shape as
app/tasks/incidents.py's `process_incidents_csv`: bind=True, a fixed
retryable-exception tuple, idempotent by construction (the Qdrant point
ID is deterministic from `episode_id` — a retried upsert overwrites the
same point, never a duplicate).
"""

from __future__ import annotations

import json
import logging

import httpx

from app.celery_app import celery_app
from app.services.rag_agent import episode_index, memory

logger = logging.getLogger("app.tasks.agent_memory")

MAX_RETRIES = 3
BASE_BACKOFF_SECONDS = 2

_TRANSIENT_EXCEPTIONS = (httpx.ConnectError, httpx.TimeoutException)


@celery_app.task(bind=True, name="app.tasks.agent_memory.index_episode", max_retries=MAX_RETRIES)
def index_episode(self, episode_id: str) -> dict:
    """§4.3 — reads the episode row, embeds + upserts into Qdrant, marks
    it indexed. Never writes agent_memory_episodes itself (that already
    happened, transactionally, at approval time — see
    app/services/rag_agent/memory.py:resolve_proposal)."""
    episode = memory.get_episode(episode_id)
    if episode is None:
        logger.warning("index_episode: episode %s not found — nothing to index", episode_id)
        return {"status": "not_found"}

    context_text = None
    if episode.get("context"):
        try:
            context_text = json.dumps(json.loads(episode["context"]))
        except (TypeError, ValueError):
            context_text = str(episode["context"])

    try:
        episode_index.upsert_episode(
            episode_id=episode["id"],
            point_id=episode["qdrant_point_id"],
            symptom=episode["symptom"],
            context_text=context_text,
            incident_id=episode["incident_id"],
            branch=episode["branch"],
            category=episode["category"],
            actions=episode["actions"],
            confirmed_outcome=episode["confirmed_outcome"],
            satisfaction_score=episode["satisfaction_score"],
        )
    except _TRANSIENT_EXCEPTIONS as exc:
        backoff = BASE_BACKOFF_SECONDS * (2**self.request.retries)
        raise self.retry(exc=exc, countdown=backoff)

    memory.mark_episode_indexed(episode_id)
    return {"status": "indexed", "episode_id": episode_id}


@celery_app.task(name="app.tasks.agent_memory.reconcile_pending_episodes")
def reconcile_pending_episodes(older_than_seconds: int = 300) -> int:
    """§4.3's recovery mechanism: re-enqueues `index_episode` for every
    row with `qdrant_indexed_at IS NULL` older than the threshold —
    Postgres is the durable queue, not Celery/Redis state."""
    ids = memory.pending_episode_ids(older_than_seconds=older_than_seconds)
    for episode_id in ids:
        index_episode.delay(episode_id)
    return len(ids)


@celery_app.task(name="app.tasks.agent_memory.sweep_expired_proposals")
def sweep_expired_proposals(older_than_seconds: int = 86400) -> int:
    """§3.9 — marks any 'pending' proposal older than the threshold as
    'expired'. Never 'edited_pending', which is already terminal."""
    return memory.sweep_expired_proposals(older_than_seconds=older_than_seconds)


@celery_app.task(bind=True, name="app.tasks.agent_memory.retire_episode", max_retries=MAX_RETRIES)
def retire_episode(self, episode_id: str) -> dict:
    """§4.4 — two layers, in order, so a crash mid-retirement never
    leaves a stale result reachable: (1) Postgres `is_active=false`
    (the CAS in memory.retire_episode — a no-op if already retired),
    (2) the Qdrant payload is RE-UPSERTED with `is_active=false` (never
    a bare delete-then-check — every `query_points` call already filters
    on `is_active=true`, so this alone makes the point unreachable even
    before step 3 runs), (3) the point is deleted outright. The Postgres
    row itself is never deleted at this tier (§4.4's second, longer-
    horizon tier is a separate, not-yet-scheduled concern — O-M10)."""
    episode = memory.retire_episode(episode_id)
    if episode is None:
        return {"status": "already_retired_or_missing", "episode_id": episode_id}

    try:
        episode_index.upsert_episode(
            episode_id=episode["id"],
            point_id=episode["qdrant_point_id"],
            symptom=episode["symptom"],
            context_text=episode.get("context"),
            incident_id=episode["incident_id"],
            branch=episode["branch"],
            category=episode["category"],
            actions=episode["actions"],
            confirmed_outcome=episode["confirmed_outcome"],
            satisfaction_score=episode["satisfaction_score"],
            is_active=False,
        )
        episode_index.delete_point(episode["qdrant_point_id"])
    except _TRANSIENT_EXCEPTIONS as exc:
        backoff = BASE_BACKOFF_SECONDS * (2**self.request.retries)
        raise self.retry(exc=exc, countdown=backoff)

    return {"status": "retired", "episode_id": episode_id}


@celery_app.task(name="app.tasks.agent_memory.sweep_episode_retirement")
def sweep_episode_retirement(older_than_days: int = 365) -> int:
    """§4.4's periodic half of the mechanism — finds every still-active
    episode past the retention window and enqueues `retire_episode` for
    each. Postgres is the durable source of truth for "which episodes
    are due", same pattern as `reconcile_pending_episodes` above."""
    ids = memory.expired_episode_ids(older_than_days=older_than_days)
    for episode_id in ids:
        retire_episode.delay(episode_id)
    return len(ids)
