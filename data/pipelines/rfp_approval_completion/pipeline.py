"""Single entry point module for Part 3's two LangGraph graphs
(department approval, CEO approval) — same "one pipeline.py per
package, Celery tasks import only this" convention as Parts 1/2's own
pipeline.py.

Criterion 10: `thread_id` is derived from `ticket_id` here, in the
server (never accepted from a caller) — `department_thread_id` adds the
department because department branches have SEPARATE checkpoints
(criterion 2); `ceo_thread_id` is its own, ticket-scoped thread, never
shared with any department's.
"""

from __future__ import annotations

from langgraph.types import Command

from .ceo_graph import build_ceo_graph
from .checkpointer import get_checkpointer
from .department_graph import build_department_graph
from .state import DepartmentApprovalState

_department_compiled = None
_ceo_compiled = None


def _department_graph():
    global _department_compiled
    if _department_compiled is None:
        _department_compiled = build_department_graph().compile(checkpointer=get_checkpointer())
    return _department_compiled


def _ceo_graph():
    global _ceo_compiled
    if _ceo_compiled is None:
        _ceo_compiled = build_ceo_graph().compile(checkpointer=get_checkpointer())
    return _ceo_compiled


def reset_compiled_graphs_for_tests() -> None:
    """Test-only: forces the next call to rebuild against whatever
    checkpointer `get_checkpointer()` now resolves to (e.g. after
    `checkpointer.reset_checkpointer_for_tests()` + a monkeypatched DB
    path)."""
    global _department_compiled, _ceo_compiled
    _department_compiled = None
    _ceo_compiled = None


def department_thread_id(ticket_id: str, department_id: str) -> str:
    return f"{ticket_id}:{department_id}"


def ceo_thread_id(ticket_id: str) -> str:
    return f"{ticket_id}:ceo"


def _department_config(ticket_id: str, department_id: str) -> dict:
    return {"configurable": {"thread_id": department_thread_id(ticket_id, department_id)}}


def _ceo_config(ticket_id: str) -> dict:
    return {"configurable": {"thread_id": ceo_thread_id(ticket_id)}}


def _snapshot_dict(values: dict, interrupts: tuple) -> dict:
    pending = interrupts[0].value if interrupts else None
    return {
        "attempt_number": values.get("attempt_number"),
        "draft": values.get("draft"),
        "evaluation": values.get("evaluation"),
        "approval_status": values.get("approval_status"),
        "request_changes_count": values.get("request_changes_count"),
        "request_changes_remaining": (pending or {}).get("request_changes_remaining"),
        "is_pending_decision": pending is not None,
    }


def _ceo_snapshot_dict(values: dict, interrupts: tuple) -> dict:
    return {
        "estimated_annual_value": values.get("estimated_annual_value"),
        "approval_status": values.get("approval_status"),
        "is_pending_decision": bool(interrupts),
    }


def get_department_snapshot(ticket_id: str, department_id: str) -> dict | None:
    graph = _department_graph()
    snapshot = graph.get_state(_department_config(ticket_id, department_id))
    if not snapshot.values:
        return None
    return _snapshot_dict(snapshot.values, snapshot.interrupts)


def get_ceo_snapshot(ticket_id: str) -> dict | None:
    graph = _ceo_graph()
    snapshot = graph.get_state(_ceo_config(ticket_id))
    if not snapshot.values:
        return None
    return _ceo_snapshot_dict(snapshot.values, snapshot.interrupts)


def start_department_approval(
    ticket_id: str,
    department_id: str,
    *,
    key_aspects: list[str],
    open_questions: list[str],
    draft: dict,
    evaluation: dict,
    attempt_number: int,
) -> dict:
    """Idempotent (criterion 2): if this department's thread already
    exists, returns its CURRENT snapshot without touching it — never
    re-seeds/re-runs an already-started (let alone already-approved)
    department just because the ticket-level orchestration asks again."""
    graph = _department_graph()
    config = _department_config(ticket_id, department_id)
    existing = graph.get_state(config)
    if existing.values:
        return _snapshot_dict(existing.values, existing.interrupts)

    initial: DepartmentApprovalState = {
        "ticket_id": ticket_id,
        "department_id": department_id,
        "key_aspects": key_aspects,
        "open_questions": open_questions,
        "attempt_number": attempt_number,
        "draft": draft,
        "evaluation": evaluation,
        "approval_status": "pendiente",
        "request_changes_count": 0,
        "last_decision": None,
    }
    result = graph.invoke(initial, config=config)
    interrupts = result.get("__interrupt__", ())
    return _snapshot_dict(result, interrupts)


def resume_department_approval(
    ticket_id: str,
    department_id: str,
    *,
    decision: str,
    approver: str,
    notes: str | None,
    reviewed_attempt_number: int,
) -> dict:
    graph = _department_graph()
    config = _department_config(ticket_id, department_id)
    payload = {
        "decision": decision,
        "approver": approver,
        "notes": notes,
        "reviewed_attempt_number": reviewed_attempt_number,
    }
    result = graph.invoke(Command(resume=payload), config=config)
    interrupts = result.get("__interrupt__", ())
    return _snapshot_dict(result, interrupts)


def start_ceo_approval(ticket_id: str, *, estimated_annual_value: float | None) -> dict:
    graph = _ceo_graph()
    config = _ceo_config(ticket_id)
    existing = graph.get_state(config)
    if existing.values:
        return _ceo_snapshot_dict(existing.values, existing.interrupts)

    initial = {
        "ticket_id": ticket_id,
        "estimated_annual_value": estimated_annual_value,
        "approval_status": "pendiente",
        "last_decision": None,
    }
    result = graph.invoke(initial, config=config)
    interrupts = result.get("__interrupt__", ())
    return _ceo_snapshot_dict(result, interrupts)


def resume_ceo_approval(ticket_id: str, *, decision: str, approver: str) -> dict:
    graph = _ceo_graph()
    config = _ceo_config(ticket_id)
    result = graph.invoke(Command(resume={"decision": decision, "approver": approver}), config=config)
    interrupts = result.get("__interrupt__", ())
    return _ceo_snapshot_dict(result, interrupts)
