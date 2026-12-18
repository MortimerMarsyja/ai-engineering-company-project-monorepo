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

from typing import Any, Literal, TypedDict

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
    "guardrail_blocked",
]

Route = Literal["rag", "tool", "both", "clarify", "correct"]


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
    # docs/designs/agent-memory.md — additive only, never replacing the
    # fields above (§5.3).
    user_id: int | None
    conversation_id: str | None
    in_response_to_proposal_id: str | None
    memory_facts: list[dict]
    memory_episodes: list[dict]
    proposal_decision: Any
    proposal_resolution: Any
    remaining_question: str | None
    pending_proposal: dict | None
    proposal_message: str | None
    end_turn: bool
    # O-M11 (docs/designs/agent-memory.md §9) — resolved once, in
    # validate_question_node, by language.py; threaded unchanged into
    # every node that produces user-facing text (compose.py,
    # question_router.classify()).
    language: str
