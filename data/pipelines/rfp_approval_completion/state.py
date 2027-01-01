"""Graph state for a single department's Part 3 approval thread.

One of these per (ticket_id, department_id) — see department_graph.py
and pipeline.py for how thread_id scopes it.
"""

from __future__ import annotations

from typing import Literal, TypedDict


class DraftDict(TypedDict):
    body: str
    confirmed_items: list[str]
    pending_validation: list[str]


class EvaluationDict(TypedDict):
    readability: dict
    relevance: dict
    compliance: dict
    overall_pass: bool
    feedback_for_generator: str | None


class DecisionDict(TypedDict):
    decision: Literal["approve", "reject", "request_changes"]
    approver: str
    notes: str | None
    reviewed_attempt_number: int


class DepartmentApprovalState(TypedDict):
    ticket_id: str
    department_id: str
    key_aspects: list[str]
    open_questions: list[str]
    attempt_number: int
    draft: DraftDict
    evaluation: EvaluationDict
    approval_status: Literal["pendiente", "aprobado", "rechazado"]
    request_changes_count: int
    last_decision: DecisionDict | None
