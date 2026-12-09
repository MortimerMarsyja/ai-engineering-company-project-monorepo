"""Configuration for the company-knowledge-base RAG pipeline.

Reads from the repo-root `.env` (same file docker-compose and the other
top-level services use — see QDRANT_URL already defined there), falling
back to already-exported environment variables when no `.env` file is
present (e.g. in CI or a container). Importing this module never makes a
network call or touches Qdrant; it only resolves configuration values.

Required values (LLM_GATEWAY_BASE_URL, LLM_GATEWAY_API_KEY) are read lazily
via `require_llm_gateway_config()` rather than at import time, so importing
this module (or any module that imports it) never fails just because the
gateway isn't configured yet — only calling `embed()` or `generate_answer()`
without it does.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

_THIS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[2]
load_dotenv(_REPO_ROOT / ".env")

# ── Qdrant ────────────────────────────────────────────────────────────
QDRANT_URL: str = os.environ.get("QDRANT_URL", "http://localhost:6333")
# Collection name is fixed, not just a default: this pipeline owns exactly
# one Qdrant collection, and `setup()`'s idempotency/reconciliation and
# `rebuild_collection()`'s explicit wipe both operate on this name only,
# never on any other collection that happens to share this Qdrant instance.
QDRANT_COLLECTION: str = os.environ.get("RAG_QDRANT_COLLECTION", "brasaland_knowledge_base")

# ── Embedding / generation models (4Geeks LLM gateway, OpenAI-compatible) ─
# madrid-spain/openrouter/perplexity/pplx-embed-v1-0.6b — confirmed via
# GET /v1/models (mode="embedding") and a live POST /v1/embeddings call
# returning 1024-dimensional vectors.
EMBEDDING_MODEL: str = os.environ.get(
    "RAG_EMBEDDING_MODEL", "madrid-spain/openrouter/perplexity/pplx-embed-v1-0.6b"
)
EMBEDDING_DIM: int = int(os.environ.get("RAG_EMBEDDING_DIM", "1024"))
# madrid-spain/openrouter/openai/gpt-6-luna — confirmed via a live
# POST /v1/chat/completions call. Must stay a chat/completion model, never
# the embedding model above (an embedding model cannot generate text).
GENERATION_MODEL: str = os.environ.get(
    "RAG_GENERATION_MODEL", "madrid-spain/openrouter/openai/gpt-6-luna"
)

# ── Knowledge base identity (docs/company-knowledge-base/) ──────────────
KB_DIR: Path = Path(os.environ.get("RAG_KB_DIR", str(_REPO_ROOT / "docs" / "company-knowledge-base")))
COMPANY_NAME: str = os.environ.get("RAG_COMPANY_NAME", "Brasaland")
# Primary language for generated answers. The corpus itself is mixed
# (some docs .en.md, some .es.md, see chunking.py) — this only controls
# which language generate_answer() writes in and its "not enough info"
# fallback message, per company-briefing's Spanish/English bilingual scope.
PRIMARY_LANGUAGE: str = os.environ.get("RAG_PRIMARY_LANGUAGE", "es")

# ── Retrieval defaults ───────────────────────────────────────────────
# Qdrant's `score_threshold` with COSINE distance is a similarity score
# (higher = more relevant, not a distance), so "below min_score" means
# "less similar than this value" — see retrieval.py's docstring for the
# full explanation and how this default was chosen empirically.
DEFAULT_TOP_K: int = int(os.environ.get("RAG_RETRIEVAL_TOP_K", "5"))
DEFAULT_MIN_SCORE: float = float(os.environ.get("RAG_RETRIEVAL_MIN_SCORE", "0.45"))

# ── Chunking ─────────────────────────────────────────────────────────
# Character budget per chunk (not tokens — simpler, and this corpus is
# small prose, not code). See chunking.py for how oversized sections are
# split explicitly rather than truncated.
MAX_CHUNK_CHARS: int = int(os.environ.get("RAG_MAX_CHUNK_CHARS", "700"))
# Character budget for the assembled context passed to generate_answer();
# see generation.py's docstring for how this is enforced without cutting
# a chunk's text mid-sentence.
MAX_CONTEXT_CHARS: int = int(os.environ.get("RAG_MAX_CONTEXT_CHARS", "6000"))


@dataclass(frozen=True)
class LlmGatewayConfig:
    base_url: str
    api_key: str


def require_llm_gateway_config() -> LlmGatewayConfig:
    """Read the 4Geeks LLM gateway's base URL and API key, failing loudly.

    Raises RuntimeError naming the missing variable(s) if unset — never
    silently falls back to a guessed URL or an empty key, since that would
    turn a configuration error into a confusing runtime failure deep
    inside embed()/generate_answer() instead of here.
    """
    base_url = os.environ.get("LLM_GATEWAY_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("LLM_GATEWAY_API_KEY", "")
    missing = [
        name
        for name, value in (("LLM_GATEWAY_BASE_URL", base_url), ("LLM_GATEWAY_API_KEY", api_key))
        if not value
    ]
    if missing:
        raise RuntimeError(
            "Missing required LLM gateway configuration: "
            + ", ".join(missing)
            + ". Set these in the repo-root .env (see .env.example)."
        )
    return LlmGatewayConfig(base_url=base_url, api_key=api_key)
