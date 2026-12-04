"""Shared embedding function for both document chunks and user queries.

Calling the same `embed()` for indexing (indexing.py) and for a user's
question (retrieval.py) is what makes the vectors comparable at all — a
different embedding model or prompt format on either side would make
cosine similarity meaningless. Tests assert both modules import this same
function rather than each rolling their own HTTP call.

Uses the 4Geeks LLM gateway (OpenAI-compatible `/v1/embeddings`), via
plain httpx — matching `services/api/requirements.txt`'s own comment
earmarking httpx for "external calls / AI services" rather than adding a
second HTTP client dependency.
"""

from __future__ import annotations

import logging

import httpx

import config

logger = logging.getLogger(__name__)


class EmbeddingServiceError(RuntimeError):
    """A real infrastructure/API failure while embedding — never raised
    for "no results", since embedding happens before any search; callers
    must not catch this and treat it as an empty result."""


def embed(text: str) -> list[float]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("embed() requires a non-empty string")

    gateway = config.require_llm_gateway_config()
    url = f"{gateway.base_url}/embeddings"
    try:
        response = httpx.post(
            url,
            headers={"Authorization": f"Bearer {gateway.api_key}"},
            json={"model": config.EMBEDDING_MODEL, "input": text},
            timeout=30.0,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.error("Embedding request failed with HTTP %s", exc.response.status_code)
        raise EmbeddingServiceError(f"Embedding gateway returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        logger.error("Embedding request could not reach the gateway: %s", type(exc).__name__)
        raise EmbeddingServiceError("Could not reach the embedding gateway") from exc

    try:
        data = response.json()
        vector = data["data"][0]["embedding"]
    except (KeyError, IndexError, ValueError) as exc:
        raise EmbeddingServiceError("Embedding gateway returned an unexpected response shape") from exc

    if not isinstance(vector, list) or not vector:
        raise EmbeddingServiceError("Embedding gateway returned an empty or invalid vector")
    if len(vector) != config.EMBEDDING_DIM:
        raise EmbeddingServiceError(
            f"Embedding vector has {len(vector)} dimensions, expected {config.EMBEDDING_DIM} "
            f"(RAG_EMBEDDING_DIM) — the configured model may have changed."
        )
    return vector
