"""A minimal in-memory fake standing in for qdrant_client.QdrantClient.

Covers exactly the surface indexing.py/retrieval.py use (collection_exists,
create_collection, delete_collection, get_collection, scroll, delete,
upsert, query_points) — enough to test reconciliation/idempotency and
retrieval filtering without a real Qdrant instance. The real connectivity
path is exercised separately by the documented end-to-end check.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class FakePoint:
    id: str
    payload: dict
    vector: list | None = None


@dataclass
class FakeScoredPoint:
    id: str
    payload: dict
    score: float


class FakeQueryResult:
    def __init__(self, points):
        self.points = points


class _FakeVectorsHolder:
    def __init__(self, vectors):
        self.vectors = vectors


class _FakeCollectionConfig:
    def __init__(self, vectors):
        self.params = _FakeVectorsHolder(vectors)


class _FakeCollectionInfo:
    def __init__(self, vectors):
        self.config = _FakeCollectionConfig(vectors)


class FakeQdrantClient:
    def __init__(self):
        self.exists = False
        self.vectors_config = None
        self.points: dict[str, FakePoint] = {}
        # Tests assign this directly before calling retrieve() — the fake
        # doesn't do real vector math, since score semantics are already
        # verified against the real gateway/Qdrant in the e2e check.
        self.next_query_points: list[FakeScoredPoint] = []

    def collection_exists(self, _name):
        return self.exists

    def create_collection(self, _name, vectors_config):
        self.exists = True
        self.vectors_config = vectors_config

    def delete_collection(self, _name):
        self.exists = False
        self.points.clear()
        self.vectors_config = None

    def get_collection(self, _name):
        return _FakeCollectionInfo(self.vectors_config)

    def scroll(self, collection_name, limit, offset=None, scroll_filter=None, with_payload=True, with_vectors=False):
        items = list(self.points.values())
        if scroll_filter is not None:
            for condition in scroll_filter.must:
                expected = condition.match.value
                items = [p for p in items if p.payload.get(condition.key) == expected]
        return items, None

    def delete(self, collection_name, points_selector):
        for point_id in points_selector.points:
            self.points.pop(str(point_id), None)

    def upsert(self, collection_name, points):
        for point in points:
            self.points[str(point.id)] = FakePoint(id=str(point.id), payload=point.payload, vector=point.vector)

    def query_points(self, collection_name, query, limit, score_threshold, with_payload=True):
        return FakeQueryResult(self.next_query_points[:limit])
