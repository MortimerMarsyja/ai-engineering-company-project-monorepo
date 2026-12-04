"""setup(): idempotent indexing of docs/company-knowledge-base/ into Qdrant.

Idempotency strategy — deterministic point IDs + reconciliation, not a
collection-scoped clear-and-reload:

- Each chunk's point ID is `uuid5(NAMESPACE, "<collection>:<source_document>:<chunk_index>")`
  — stable across runs, so re-upserting the same chunk overwrites the same
  point instead of creating a duplicate.
- For every document currently in the corpus, setup() diffs the new set
  of chunk IDs against whatever IDs already exist in Qdrant for that
  `source_document` and deletes the ones no longer produced — this is how
  a document that shrank (or was re-chunked differently) doesn't leave
  orphaned tail chunks searchable.
- For a document removed from the corpus entirely, setup() diffs the set
  of `source_document` values present in the collection against the
  current corpus filenames and deletes every point for a filename that's
  gone.
- All deletes are scoped to `config.QDRANT_COLLECTION` by construction
  (every query/delete call names that collection explicitly) — setup()
  never touches any other collection that happens to share the same
  Qdrant instance.

This was chosen over clear-and-reload because the corpus is read from
disk on every call anyway (no separate change-tracking state to keep in
sync), and reconciliation is strictly more surgical: a transient failure
partway through only affects the documents already processed, not the
whole collection.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointIdsList,
    PointStruct,
    VectorParams,
)

import chunking
import config
from embeddings import embed

logger = logging.getLogger(__name__)

# Fixed, arbitrary namespace for deterministic point IDs — stable across
# processes/machines because it's a constant, not uuid4()-random.
_ID_NAMESPACE = uuid.UUID("f47ac10b-58cc-4372-a567-0e02b2c3d479")

_SCROLL_PAGE_SIZE = 256


class CollectionMismatchError(RuntimeError):
    """Raised when an existing Qdrant collection's vector config doesn't
    match what this pipeline expects — never silently deleted; the caller
    must opt in via setup(rebuild=True)."""


@dataclass(frozen=True)
class SetupReport:
    collection: str
    documents_processed: int
    chunks_indexed: int
    stale_points_removed: int
    documents_removed: list[str] = field(default_factory=list)
    oversized_sections_split: int = 0


def get_qdrant_client() -> QdrantClient:
    return QdrantClient(url=config.QDRANT_URL)


def _deterministic_id(source_document: str, chunk_index: int) -> str:
    seed = f"{config.QDRANT_COLLECTION}:{source_document}:{chunk_index}"
    return str(uuid.uuid5(_ID_NAMESPACE, seed))


def _ensure_collection(client: QdrantClient, *, rebuild: bool) -> None:
    exists = client.collection_exists(config.QDRANT_COLLECTION)

    if rebuild:
        if exists:
            client.delete_collection(config.QDRANT_COLLECTION)
        client.create_collection(
            config.QDRANT_COLLECTION,
            vectors_config=VectorParams(size=config.EMBEDDING_DIM, distance=Distance.COSINE),
        )
        return

    if not exists:
        client.create_collection(
            config.QDRANT_COLLECTION,
            vectors_config=VectorParams(size=config.EMBEDDING_DIM, distance=Distance.COSINE),
        )
        return

    info = client.get_collection(config.QDRANT_COLLECTION)
    vectors = info.config.params.vectors
    if not isinstance(vectors, VectorParams):
        raise CollectionMismatchError(
            f"Existing collection '{config.QDRANT_COLLECTION}' uses named/multi-vectors, "
            f"but this pipeline expects a single unnamed vector. Call setup(rebuild=True) "
            f"to explicitly wipe and recreate only this collection."
        )
    if vectors.size != config.EMBEDDING_DIM or vectors.distance != Distance.COSINE:
        raise CollectionMismatchError(
            f"Existing collection '{config.QDRANT_COLLECTION}' has vectors("
            f"size={vectors.size}, distance={vectors.distance}), but this pipeline expects "
            f"(size={config.EMBEDDING_DIM}, distance={Distance.COSINE}). Call "
            f"setup(rebuild=True) to explicitly wipe and recreate only this collection — "
            f"it will never be deleted silently."
        )


def _fetch_point_ids_by_source(client: QdrantClient, source_document: str) -> set[str]:
    ids: set[str] = set()
    offset = None
    flt = Filter(must=[FieldCondition(key="source_document", match=MatchValue(value=source_document))])
    while True:
        points, offset = client.scroll(
            collection_name=config.QDRANT_COLLECTION,
            scroll_filter=flt,
            limit=_SCROLL_PAGE_SIZE,
            offset=offset,
            with_payload=False,
            with_vectors=False,
        )
        ids.update(str(p.id) for p in points)
        if offset is None:
            break
    return ids


def _fetch_all_source_documents(client: QdrantClient) -> set[str]:
    sources: set[str] = set()
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=config.QDRANT_COLLECTION,
            limit=_SCROLL_PAGE_SIZE,
            offset=offset,
            with_payload=["source_document"],
            with_vectors=False,
        )
        sources.update(p.payload["source_document"] for p in points if p.payload)
        if offset is None:
            break
    return sources


def setup(*, rebuild: bool = False) -> SetupReport:
    """Index every document in config.KB_DIR into Qdrant, idempotently.

    `rebuild=True` is the explicit, opt-in path for an incompatible
    existing collection (or any other reason to start clean): it deletes
    and recreates ONLY `config.QDRANT_COLLECTION`, never any other
    collection, and never happens as a side effect of a plain setup()
    call.
    """
    client = get_qdrant_client()
    _ensure_collection(client, rebuild=rebuild)

    chunks_by_doc = chunking.chunk_all_documents(config.KB_DIR, max_chunk_chars=config.MAX_CHUNK_CHARS)
    current_filenames = set(chunks_by_doc.keys())

    chunks_indexed = 0
    stale_points_removed = 0
    oversized_sections_split = 0

    for filename, chunks in chunks_by_doc.items():
        existing_ids = _fetch_point_ids_by_source(client, filename)
        points: list[PointStruct] = []
        new_ids: set[str] = set()

        for chunk in chunks:
            point_id = _deterministic_id(filename, chunk.chunk_index)
            new_ids.add(point_id)
            if chunk.was_split_oversized:
                oversized_sections_split += 1
            points.append(
                PointStruct(
                    id=point_id,
                    vector=embed(chunk.text),
                    payload={
                        "source_document": chunk.source_document,
                        "section": chunk.section,
                        "company": config.COMPANY_NAME,
                        "language": chunk.language,
                        "chunk_index": chunk.chunk_index,
                        "text": chunk.text,
                    },
                )
            )

        stale_ids = existing_ids - new_ids
        if stale_ids:
            client.delete(
                collection_name=config.QDRANT_COLLECTION,
                points_selector=PointIdsList(points=list(stale_ids)),
            )
            stale_points_removed += len(stale_ids)

        client.upsert(collection_name=config.QDRANT_COLLECTION, points=points)
        chunks_indexed += len(points)

    all_sources = _fetch_all_source_documents(client)
    removed_documents = sorted(all_sources - current_filenames)
    for filename in removed_documents:
        ids = _fetch_point_ids_by_source(client, filename)
        if ids:
            client.delete(
                collection_name=config.QDRANT_COLLECTION,
                points_selector=PointIdsList(points=list(ids)),
            )
            stale_points_removed += len(ids)

    report = SetupReport(
        collection=config.QDRANT_COLLECTION,
        documents_processed=len(chunks_by_doc),
        chunks_indexed=chunks_indexed,
        stale_points_removed=stale_points_removed,
        documents_removed=removed_documents,
        oversized_sections_split=oversized_sections_split,
    )
    logger.info(
        "setup() done: %d documents, %d chunks indexed, %d stale points removed (collection=%s)",
        report.documents_processed,
        report.chunks_indexed,
        report.stale_points_removed,
        report.collection,
    )
    return report
