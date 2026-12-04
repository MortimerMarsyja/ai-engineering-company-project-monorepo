"""query(): the normal external entry point — a thin orchestrator only.

Intentionally does nothing retrieve()/generate_answer() don't already do
on their own: it calls retrieve() exactly once, hands its result straight
to generate_answer(), and returns that string. A later LangGraph project
that needs retrieval and generation as separate steps should import
retrieval.retrieve and generation.generate_answer directly instead of
wrapping or duplicating this function.
"""

from __future__ import annotations

from generation import generate_answer
from retrieval import retrieve

import config


def query(question: str) -> str:
    context = retrieve(question, k=config.DEFAULT_TOP_K, min_score=config.DEFAULT_MIN_SCORE)
    return generate_answer(question, context)
