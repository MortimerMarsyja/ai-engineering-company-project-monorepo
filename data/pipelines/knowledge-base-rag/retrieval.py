"""retrieve(): top-k nearest chunks for a query, independent of generation.

Kept separate from generate_answer() on purpose — a later LangGraph
project should be able to call retrieve() on its own (e.g. to show
sources, re-rank, or feed a different generator) without going through
query() or re-implementing the search.

Score semantics: the collection uses COSINE distance (see indexing.py),
and for similarity-based metrics (cosine, dot product) Qdrant's returned
`score` is a similarity — higher is better — not a distance, so
`score_threshold`/`min_score` means "keep hits at least this similar",
i.e. drop hits with score < min_score. (For a distance-based metric like
Euclidean this would be inverted — lower is better — which is exactly
why this module hardcodes the assumption that the collection is COSINE
and documents it here rather than letting it be silently wrong if the
collection's metric ever changes.)

`DEFAULT_MIN_SCORE` (0.45) was chosen empirically against this corpus:
sweeping the threshold against one supported and one unsupported real
question showed 0.30-0.40 still let 1-4 off-topic chunks through (shared
domain vocabulary like "Brasaland" inflates cosine similarity even for
irrelevant chunks), while 0.45 cleanly kept all 5 chunks for the
supported question and dropped to 0 for the unsupported one — see
README.md's "Real end-to-end check" section for the actual numbers.
"""

from __future__ import annotations

import logging

from embeddings import embed
from indexing import get_qdrant_client

import config

logger = logging.getLogger(__name__)


class RetrievalServiceError(RuntimeError):
    """A real infrastructure failure while searching Qdrant — never raised
    for "no hits above threshold", which is a normal, valid outcome that
    retrieve() reports as an empty list instead."""


def retrieve(query: str, *, k: int = config.DEFAULT_TOP_K, min_score: float = config.DEFAULT_MIN_SCORE) -> list[dict]:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("retrieve() requires a non-empty query string")
    if not isinstance(k, int) or k < 1:
        raise ValueError(f"retrieve() requires k >= 1, got {k!r}")
    if not isinstance(min_score, (int, float)) or not (-1.0 <= min_score <= 1.0):
        raise ValueError(f"retrieve() requires -1.0 <= min_score <= 1.0 (cosine similarity), got {min_score!r}")

    vector = embed(query)
    client = get_qdrant_client()

    try:
        result = client.query_points(
            collection_name=config.QDRANT_COLLECTION,
            query=vector,
            limit=k,
            score_threshold=min_score,
            with_payload=True,
        )
    except Exception as exc:  # qdrant_client raises its own exception types for connection/HTTP errors
        logger.error("Qdrant search failed: %s", type(exc).__name__)
        raise RetrievalServiceError("Could not search the knowledge-base collection") from exc

    # Belt-and-suspenders: score_threshold already asks Qdrant to filter
    # server-side, but "remove any hits below min_score" is this
    # function's own contract, so it isn't silently dependent on the
    # server behaving as documented.
    hits = [hit for hit in result.points if hit.score >= min_score]
    hits.sort(key=lambda hit: hit.score, reverse=True)

    return [{**hit.payload, "score": hit.score} for hit in hits]
