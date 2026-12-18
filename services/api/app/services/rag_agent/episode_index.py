"""Qdrant collection for confirmed, approved agent-memory episodes —
docs/designs/agent-memory.md §4.3/§4.4.

A NEW collection (`brasaland_agent_episodes`), never the knowledge-base
pipeline's own `brasaland_knowledge_base` — same `Distance.COSINE`/
`EMBEDDING_DIM`, and the exact same `embed()` (re-exported from
kb_rag.py, §1.6/§4.3), so vectors stay comparable the same way the KB
pipeline's own indexing/query embedding already is.

Idempotency: a deterministic point ID (`uuid5` of a fixed namespace +
`episode_id`) — the same mechanism `data/pipelines/knowledge-base-rag/
indexing.py` already uses for its own chunks. A retried `upsert()`
overwrites the same point; it never creates a duplicate.
"""

from __future__ import annotations

import os

from qdrant_client.models import Distance, FieldCondition, Filter, MatchValue, PointStruct, VectorParams

from app.services.rag_agent import kb_rag

COLLECTION_NAME = os.environ.get("AGENT_MEMORY_QDRANT_COLLECTION", "brasaland_agent_episodes")


class EpisodeCollectionMisconfigured(RuntimeError):
    """Raised when AGENT_MEMORY_QDRANT_COLLECTION is configured to the
    same name as the RAG knowledge-base's own collection
    (kb_rag.RAG_COLLECTION_NAME) — writing episode points into that
    collection would silently corrupt the knowledge-base index (mixed
    vector semantics, payload shape, and retrieval filters that assume
    KB-chunk payloads, not episode payloads). Checked BEFORE any Qdrant
    call is made, every time a write is attempted — not only once at
    import time — so a collection name changed at runtime (e.g. via
    monkeypatching COLLECTION_NAME in a test, or re-reading the env var)
    is still caught before it can write anything."""


def _assert_collection_is_isolated() -> None:
    if COLLECTION_NAME == kb_rag.RAG_COLLECTION_NAME:
        raise EpisodeCollectionMisconfigured(
            f"AGENT_MEMORY_QDRANT_COLLECTION ({COLLECTION_NAME!r}) must never be the same as the "
            f"RAG knowledge-base collection ({kb_rag.RAG_COLLECTION_NAME!r}) — refusing to write."
        )


def _ensure_collection(client) -> None:
    _assert_collection_is_isolated()
    if not client.collection_exists(COLLECTION_NAME):
        client.create_collection(
            COLLECTION_NAME,
            vectors_config=VectorParams(size=kb_rag.EMBEDDING_DIM, distance=Distance.COSINE),
        )


def upsert_episode(
    *,
    episode_id: str,
    point_id: str,
    symptom: str,
    context_text: str | None,
    incident_id: str,
    branch: str,
    category: str,
    actions: str,
    confirmed_outcome: str,
    satisfaction_score: int,
    is_active: bool = True,
) -> None:
    _assert_collection_is_isolated()
    client = kb_rag.get_qdrant_client()
    _ensure_collection(client)
    text = symptom if not context_text else f"{symptom}\n\n{context_text}"
    vector = kb_rag.embed(text)
    client.upsert(
        collection_name=COLLECTION_NAME,
        points=[
            PointStruct(
                id=point_id,
                vector=vector,
                payload={
                    "episode_id": episode_id,
                    "incident_id": incident_id,
                    "branch": branch,
                    "category": category,
                    "actions": actions,
                    "confirmed_outcome": confirmed_outcome,
                    "satisfaction_score": satisfaction_score,
                    "is_active": is_active,
                },
            )
        ],
    )


def delete_point(point_id: str) -> None:
    from qdrant_client.models import PointIdsList

    _assert_collection_is_isolated()
    client = kb_rag.get_qdrant_client()
    if client.collection_exists(COLLECTION_NAME):
        client.delete(collection_name=COLLECTION_NAME, points_selector=PointIdsList(points=[point_id]))


def query_similar_episodes(
    *, query_text: str, branch: str | None, limit: int = 3, min_score: float = 0.5
) -> list[dict]:
    """§5.2 — `branch` (when given) is a relevance pre-filter, applied
    server-side before scoring, never a security control."""
    client = kb_rag.get_qdrant_client()
    if not client.collection_exists(COLLECTION_NAME):
        return []
    vector = kb_rag.embed(query_text)
    must = [FieldCondition(key="is_active", match=MatchValue(value=True))]
    if branch is not None:
        must.append(FieldCondition(key="branch", match=MatchValue(value=branch)))
    result = client.query_points(
        collection_name=COLLECTION_NAME,
        query=vector,
        query_filter=Filter(must=must),
        limit=limit,
        score_threshold=min_score,
        with_payload=True,
    )
    return [{**hit.payload, "score": hit.score} for hit in result.points]
