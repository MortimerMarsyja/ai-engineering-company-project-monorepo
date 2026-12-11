"""Minimal graph state for the RAG agent.

Only what a node actually reads or writes: the question, the selected
route and its validated tool arguments, the RAG context, the tool
result, the final answer, and `outcome`/`error` (routing, validation and
error information the API response and the trace both need). No
conversation history is kept — this graph answers one question per run,
and a prior turn's state is never a dependency of the next node run
under a different `thread_id` (see graph.py's module docstring on
checkpointing).
"""

from __future__ import annotations

from typing import Literal, TypedDict

Outcome = Literal[
    "validation_error",
    "clarification_needed",
    "answered",
    "answered_partial",
    "no_context",
    "tool_not_found",
    "tool_timeout",
    "tool_error",
    "tool_access_denied",
]

Route = Literal["rag", "tool", "both", "clarify"]


class AgentState(TypedDict, total=False):
    question: str
    validation_error: str | None
    route: Route
    tool_name: str | None
    tool_args: dict | None
    context: list[dict]
    tool_result: dict | None
    answer: str | None
    outcome: Outcome
    error: str | None
