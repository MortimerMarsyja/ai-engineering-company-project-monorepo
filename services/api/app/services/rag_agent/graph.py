"""The LangGraph agent itself: state, nodes, conditional routing.

    validate_question
        -> [question blank/whitespace-only] -> END (outcome="validation_error")
        -> [valid question]                 -> retrieve

    retrieve (calls kb_rag.retrieve() — exactly once)
        -> [context above the configured threshold] -> generate
        -> [no context above the threshold]          -> no_info

    generate   (calls kb_rag.generate_answer() with retrieve's context) -> END
    no_info    (fixed honest fallback, kb_rag.NO_CONTEXT_MESSAGE)       -> END

A retrieval or generation infrastructure failure (Qdrant unreachable, the
embedding/generation gateway down or returning garbage) is never turned
into the no-info answer — `retrieve_node`/`generate_node` let
`kb_rag.RetrievalServiceError`/`GenerationServiceError` propagate out of
`run_query()` as real exceptions, after recording them in the trace, so
the API layer (app/routers/agent.py) can tell "the knowledge base
genuinely has nothing relevant" apart from "the knowledge base was
unreachable."

Checkpointing: `run_query()` is the only caller of `_compiled_graph()`,
and always invokes it with `thread_id = run_id` (see tracing.py for how
`run_id` is minted) — one thread per run, so concurrent requests never
share checkpointed state (see checkpointing.py's module docstring for
what "resuming" a checkpointed thread does and does not mean here).
"""

from __future__ import annotations

import threading

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.services.rag_agent import kb_rag, tracing
from app.services.rag_agent.checkpointing import get_checkpointer
from app.services.rag_agent.state import AgentState

_lock = threading.Lock()
_compiled: CompiledStateGraph | None = None


def _run_id(config: RunnableConfig) -> str:
    return config["configurable"]["thread_id"]


def validate_question_node(state: AgentState, config: RunnableConfig) -> dict:
    run_id = _run_id(config)
    started_at = tracing.now()
    question = state.get("question", "")
    is_blank = not isinstance(question, str) or not question.strip()
    output: dict = (
        {"validation_error": "Question must not be empty.", "outcome": "validation_error"}
        if is_blank
        else {"validation_error": None}
    )
    tracing.record_node(run_id, "validate_question", started_at=started_at, output=output)
    return output


def _route_after_validation(state: AgentState, config: RunnableConfig) -> str:
    decision = END if state.get("validation_error") else "retrieve"
    tracing.record_routing(_run_id(config), "validate_question", str(decision))
    if decision == END:
        tracing.finish_run(_run_id(config), outcome="validation_error", final_answer=None)
    return decision


def retrieve_node(state: AgentState, config: RunnableConfig) -> dict:
    run_id = _run_id(config)
    started_at = tracing.now()
    try:
        context = kb_rag.retrieve(
            state["question"],
            k=kb_rag.DEFAULT_TOP_K,
            min_score=kb_rag.DEFAULT_MIN_SCORE,
        )
    except kb_rag.RetrievalServiceError as exc:
        tracing.record_node(run_id, "retrieve", started_at=started_at, output={}, error=exc)
        tracing.finish_run(run_id, outcome=None, final_answer=None, error=exc)
        raise
    # Source identifiers + the context itself, for grounding verification
    # (see tracing.py's record_node docstring) — these are internal
    # company document chunks, not secrets.
    tracing.record_node(run_id, "retrieve", started_at=started_at, output={"context": context})
    return {"context": context}


def _route_after_retrieval(state: AgentState, config: RunnableConfig) -> str:
    decision = "generate" if state.get("context") else "no_info"
    tracing.record_routing(_run_id(config), "retrieve", decision)
    return decision


def generate_node(state: AgentState, config: RunnableConfig) -> dict:
    run_id = _run_id(config)
    started_at = tracing.now()
    try:
        answer = kb_rag.generate_answer(state["question"], state["context"])
    except kb_rag.GenerationServiceError as exc:
        tracing.record_node(run_id, "generate", started_at=started_at, output={}, error=exc)
        tracing.finish_run(run_id, outcome=None, final_answer=None, error=exc)
        raise
    output = {"answer": answer, "outcome": "answered"}
    tracing.record_node(run_id, "generate", started_at=started_at, output=output)
    tracing.finish_run(run_id, outcome="answered", final_answer=answer)
    return output


def no_info_node(state: AgentState, config: RunnableConfig) -> dict:
    run_id = _run_id(config)
    started_at = tracing.now()
    answer = kb_rag.NO_CONTEXT_MESSAGE
    output = {"answer": answer, "outcome": "no_context"}
    tracing.record_node(run_id, "no_info", started_at=started_at, output=output)
    tracing.finish_run(run_id, outcome="no_context", final_answer=answer)
    return output


def build_graph() -> StateGraph:
    """Builds (but does not compile) the graph — exposed separately from
    `_compiled_graph()` so tests can validate structure (e.g. LangGraph's
    own compile-time checks for invalid node references or unreachable
    nodes) without going through the process-wide singleton.
    """
    graph = StateGraph(AgentState)
    graph.add_node("validate_question", validate_question_node)
    graph.add_node("retrieve", retrieve_node)
    graph.add_node("generate", generate_node)
    graph.add_node("no_info", no_info_node)

    graph.set_entry_point("validate_question")
    graph.add_conditional_edges(
        "validate_question", _route_after_validation, {END: END, "retrieve": "retrieve"}
    )
    graph.add_conditional_edges(
        "retrieve", _route_after_retrieval, {"generate": "generate", "no_info": "no_info"}
    )
    graph.add_edge("generate", END)
    graph.add_edge("no_info", END)
    return graph


def _compiled_graph() -> CompiledStateGraph:
    """Compiled once per process (compilation runs LangGraph's own
    structural validation — invalid node references or unreachable nodes
    fail here, at import/first-use time, never per-request) and reused —
    same singleton pattern as checkpointing.get_checkpointer().
    """
    global _compiled
    if _compiled is not None:
        return _compiled
    with _lock:
        if _compiled is None:
            _compiled = build_graph().compile(checkpointer=get_checkpointer())
    return _compiled


def reset_compiled_graph_for_tests() -> None:
    global _compiled
    with _lock:
        _compiled = None


class AgentRunResult:
    """Plain return value for `run_query()` — never a LangGraph-internal
    object, so the router (app/routers/agent.py) only ever serializes
    known, stable fields."""

    __slots__ = ("run_id", "answer", "outcome", "validation_error")

    def __init__(self, run_id: str, answer: str | None, outcome: str | None, validation_error: str | None):
        self.run_id = run_id
        self.answer = answer
        self.outcome = outcome
        self.validation_error = validation_error


def run_query(question: str) -> AgentRunResult:
    """Compiles (once) and invokes the graph for one question. Raises
    `kb_rag.RetrievalServiceError`/`GenerationServiceError` straight
    through on an infrastructure failure — the caller (the API router)
    decides how to turn that into an HTTP response; this function never
    swallows it into a misleading "no relevant information" result.
    """
    run_id = tracing.start_run(question)
    graph = _compiled_graph()
    final_state = graph.invoke(
        {"question": question},
        config={"configurable": {"thread_id": run_id}},
    )
    return AgentRunResult(
        run_id=run_id,
        answer=final_state.get("answer"),
        outcome=final_state.get("outcome"),
        validation_error=final_state.get("validation_error"),
    )
