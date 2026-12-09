"""Minimal graph state for the RAG agent.

Only what a node actually reads or writes: the question, the retrieved
context, the final answer, and `outcome` (routing/validation
information the API response and the trace both need). No conversation
history is kept — this graph answers one question per run, and a prior
turn's state is never a dependency of the next node run under a
different `thread_id` (see graph.py's module docstring on checkpointing).
"""

from __future__ import annotations

from typing import Literal, TypedDict

Outcome = Literal["validation_error", "no_context", "answered"]


class AgentState(TypedDict, total=False):
    question: str
    validation_error: str | None
    context: list[dict]
    answer: str | None
    outcome: Outcome
