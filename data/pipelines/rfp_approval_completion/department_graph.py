"""Per-department approval LangGraph — criteria 1/2/3/4/7 of the user's
message.

Every active department's section — including one Part 2 handed over as
`needs_human_review` — must pass a human `interrupt()` before it can be
considered `aprobado`. Each department gets its OWN thread (see
pipeline.py's `thread_id = f"{ticket_id}:{department_id}"`), so
interrupting one department's graph never touches another's: LangGraph
scopes every checkpoint read/write by `thread_id` (verified directly
against this repo's installed langgraph==1.2.25 before writing this
module — two threads interrupt completely independently, and resuming
one never re-runs or re-interrupts the other). A department whose thread
already reached `aprobado`/`rechazado` (END) is never re-executed by a
later `pipeline.py` call for a DIFFERENT department — see pipeline.py's
`get_or_start` idempotency guard, which checks `get_state()` before ever
calling `.invoke()` with a fresh seed state again.

Reuses Part 2's own generator/evaluator (data/pipelines/
rfp_response_generation/generator.py, evaluators.py) for the
`request_changes` loop — regenerating a section because a human reviewer
asked for a change is the same operation as regenerating it because an
evaluator did, just with a different feedback source. This is a
deliberate, documented exception to "pipelines don't cross-import each
other's internals": Part 3 cannot reasonably reimplement its own LLM
drafting path. See config.py's MAX_REQUEST_CHANGES_ITERATIONS for this
loop's own (separate from Part 2's) attempt budget.
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from .config import MAX_REQUEST_CHANGES_ITERATIONS
from .state import DepartmentApprovalState


def _evaluation_to_dict(evaluation) -> dict:
    return {
        "readability": {
            "pass": evaluation.readability.passed,
            "score": evaluation.readability.score,
            "details": evaluation.readability.details,
        },
        "relevance": {
            "pass": evaluation.relevance.passed,
            "missing_aspects": evaluation.relevance.missing_aspects,
        },
        "compliance": {
            "pass": evaluation.compliance.passed,
            "rule_ids": evaluation.compliance.rule_ids,
            "violations": [
                {"rule_id": v.rule_id, "reason": v.reason, "excerpt": v.excerpt}
                for v in evaluation.compliance.violations
            ],
        },
        "overall_pass": evaluation.overall_pass,
        "feedback_for_generator": evaluation.feedback_for_generator,
    }


def await_decision(state: DepartmentApprovalState) -> dict:
    """Pauses THIS department's branch only — §1/§2. The payload is
    everything a reviewer needs to decide without a second round-trip."""
    request_changes_remaining = max(0, MAX_REQUEST_CHANGES_ITERATIONS - state["request_changes_count"])
    decision = interrupt(
        {
            "ticket_id": state["ticket_id"],
            "department_id": state["department_id"],
            "attempt_number": state["attempt_number"],
            "draft": state["draft"],
            "evaluation": state["evaluation"],
            "request_changes_remaining": request_changes_remaining,
        }
    )
    return {"last_decision": decision}


def apply_decision(state: DepartmentApprovalState) -> dict:
    """§7: applies the resumed decision. `request_changes` regenerates
    the section (Part 2's own generator+evaluator, fed the reviewer's
    notes as feedback) up to MAX_REQUEST_CHANGES_ITERATIONS; once
    exhausted, a further `request_changes` is a no-op that keeps
    `pendiente` and leaves `request_changes_remaining=0` in the NEXT
    `await_decision` payload — the API/service layer is expected to
    reject a `request_changes` call once that reaches 0 (see
    app/services/rfp_approval_completion.py), so reaching this branch at
    all would only happen if that guard were bypassed; it degrades safely
    either way."""
    decision = state["last_decision"]
    assert decision is not None  # always set by await_decision before this node runs

    if decision["decision"] == "approve":
        return {"approval_status": "aprobado"}
    if decision["decision"] == "reject":
        return {"approval_status": "rechazado"}

    # request_changes
    if state["request_changes_count"] >= MAX_REQUEST_CHANGES_ITERATIONS:
        return {"approval_status": "pendiente"}

    import rfp_response_generation.evaluators as evaluators
    import rfp_response_generation.generator as generator

    notes = decision.get("notes") or ""
    new_draft = generator.generate_section_draft(
        state["department_id"],
        key_aspects=state["key_aspects"],
        open_questions=state["open_questions"],
        feedback=notes,
        previous_body=state["draft"]["body"],
    )
    new_evaluation = evaluators.evaluate_section(new_draft.body, state["key_aspects"])

    return {
        "draft": {
            "body": new_draft.body,
            "confirmed_items": new_draft.confirmed_items,
            "pending_validation": new_draft.pending_validation,
        },
        "evaluation": _evaluation_to_dict(new_evaluation),
        "attempt_number": state["attempt_number"] + 1,
        "request_changes_count": state["request_changes_count"] + 1,
        "approval_status": "pendiente",
    }


def _route_after_apply(state: DepartmentApprovalState) -> str:
    if state["approval_status"] in ("aprobado", "rechazado"):
        return END
    return "await_decision"


def build_department_graph() -> StateGraph:
    graph = StateGraph(DepartmentApprovalState)
    graph.add_node("await_decision", await_decision)
    graph.add_node("apply_decision", apply_decision)
    graph.add_edge(START, "await_decision")
    graph.add_edge("await_decision", "apply_decision")
    graph.add_conditional_edges("apply_decision", _route_after_apply, {"await_decision": "await_decision", END: END})
    return graph
