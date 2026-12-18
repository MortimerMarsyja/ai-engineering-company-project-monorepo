"""Bridge to the standalone `knowledge-base-rag` pipeline
(data/pipelines/knowledge-base-rag/) — the only place in `services/api`
that imports it.

The graph (graph.py) calls `retrieve()` and `generate_answer()` straight
from that pipeline. Neither function's business logic is duplicated here;
this module only makes the hyphenated pipeline directory importable.

Why the import is unusual: `data/pipelines/knowledge-base-rag/retrieval.py`
and `generation.py` import their sibling modules with bare names
(`import config`, `from embeddings import embed`, `from indexing import
get_qdrant_client`) rather than a package-relative import, because a
hyphenated directory name can't be a real Python package (see that
pipeline's own `_pathsetup.py`, used the same way by its own scripts and
tests). The only way to reuse those functions without copying their code
is to let Python's normal import machinery resolve those bare names —
which means putting the pipeline directory on `sys.path` for the moment
those imports actually execute.

This module does that import exactly once per process and then removes
the directory from `sys.path` immediately afterward. The imported
modules stay cached in `sys.modules` under their bare names ("config",
"chunking", "embeddings", "indexing", "retrieval", "generation") for the
rest of the process — `sys.path` itself is only polluted for the
duration of this one import, not for the process's lifetime.

Residual risk: once cached, a later bare `import config` (or
`retrieval`/`generation`/...) anywhere else in this process would resolve
to the *pipeline's* module, not whatever it might otherwise have meant.
Checked at implementation time: nothing else in `services/api`, nor any
of its direct dependencies (FastAPI, Starlette, SQLModel, Celery,
LangGraph), imports a bare top-level module with any of these names. This
module must stay the *only* place `services/api` imports the
knowledge-base-rag pipeline, so that assumption only needs checking once.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType

_KB_RAG_DIR = Path(__file__).resolve().parents[5] / "data" / "pipelines" / "knowledge-base-rag"


def _import_kb_rag_module(name: str) -> ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    if not _KB_RAG_DIR.is_dir():
        raise RuntimeError(
            f"knowledge-base-rag pipeline not found at {_KB_RAG_DIR} — the RAG "
            "agent reuses its retrieve()/generate_answer() directly, so that "
            "pipeline must exist in this checkout (see its own README.md)."
        )
    sys.path.insert(0, str(_KB_RAG_DIR))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(_KB_RAG_DIR))


_retrieval = _import_kb_rag_module("retrieval")
_generation = _import_kb_rag_module("generation")
_kb_config = _import_kb_rag_module("config")
_embeddings = _import_kb_rag_module("embeddings")
_indexing = _import_kb_rag_module("indexing")

# Re-exported, not re-implemented — the agent graph calls these two
# functions exactly as the standalone pipeline's own query() does.
retrieve = _retrieval.retrieve
generate_answer = _generation.generate_answer
RetrievalServiceError = _retrieval.RetrievalServiceError
GenerationServiceError = _generation.GenerationServiceError

# docs/designs/agent-memory.md §4.3 — the agent-memory episode indexer
# (app/services/rag_agent/episode_index.py) reuses this SAME embed()
# function and the SAME get_qdrant_client(), rather than a second
# sys.path shim — see this module's own docstring for why there must be
# only one.
embed = _embeddings.embed
EmbeddingServiceError = _embeddings.EmbeddingServiceError
get_qdrant_client = _indexing.get_qdrant_client
EMBEDDING_DIM: int = _kb_config.EMBEDDING_DIM

# docs/designs/agent-memory.md §4.3 — episode_index.py checks its own
# configured collection name against this one before ever writing, so a
# misconfigured AGENT_MEMORY_QDRANT_COLLECTION can never silently upsert
# agent-memory episode points into the knowledge-base's own collection.
RAG_COLLECTION_NAME: str = _kb_config.QDRANT_COLLECTION

DEFAULT_TOP_K: int = _kb_config.DEFAULT_TOP_K
DEFAULT_MIN_SCORE: float = _kb_config.DEFAULT_MIN_SCORE
PRIMARY_LANGUAGE: str = _kb_config.PRIMARY_LANGUAGE

# The exact same fixed, honest "not enough information" message
# generate_answer() itself returns for empty context (generation.py) —
# read directly off that module rather than re-typing company voice/
# policy text a second time, so the two can never drift apart.
NO_CONTEXT_MESSAGE: str = _generation._NO_CONTEXT_MESSAGE.get(
    PRIMARY_LANGUAGE, _generation._NO_CONTEXT_MESSAGE["en"]
)
