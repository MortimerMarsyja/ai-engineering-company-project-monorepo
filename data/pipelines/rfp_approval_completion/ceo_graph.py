"""CEO approval gate — §6/§7 `ceo-threshold`.

One thread per ticket (`<ticket_id>:ceo`, see pipeline.py), entirely
separate from every department's own thread — so the CEO gate pausing
never blocks a department from reaching its own `aprobado`/`rechazado`,
and vice versa. Simpler than department_graph.py: the CEO only ever
approves or rejects, no `request_changes` loop (§6 names no such option
for the CEO).
"""

from __future__ import annotations

from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt


class CeoDecisionDict(TypedDict):
    decision: Literal["approve", "reject"]
    approver: str


class CeoApprovalState(TypedDict):
    ticket_id: str
    estimated_annual_value: float | None
    approval_status: Literal["pendiente", "aprobado", "rechazado"]
    last_decision: CeoDecisionDict | None


def await_decision(state: CeoApprovalState) -> dict:
    decision = interrupt(
        {
            "ticket_id": state["ticket_id"],
            "estimated_annual_value": state["estimated_annual_value"],
        }
    )
    return {"last_decision": decision}


def apply_decision(state: CeoApprovalState) -> dict:
    decision = state["last_decision"]
    assert decision is not None
    return {"approval_status": "aprobado" if decision["decision"] == "approve" else "rechazado"}


def build_ceo_graph() -> StateGraph:
    graph = StateGraph(CeoApprovalState)
    graph.add_node("await_decision", await_decision)
    graph.add_node("apply_decision", apply_decision)
    graph.add_edge(START, "await_decision")
    graph.add_edge("await_decision", "apply_decision")
    graph.add_edge("apply_decision", END)
    return graph
