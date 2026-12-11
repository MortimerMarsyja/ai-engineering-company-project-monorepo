"""Unit tests for the LangGraph RAG agent (app/services/rag_agent/).

Every test here mocks `kb_rag.retrieve`/`kb_rag.generate_answer` — no
network, no Qdrant, no LLM gateway. The real, end-to-end behavior against
live infrastructure is captured separately by
tests/pipelines/capture_rag_agent_traces.py and verified (not mocked) by
tests/pipelines/test_rag_agent_evaluations.py.
"""

from __future__ import annotations

import pytest

from app.services.rag_agent import checkpointing, graph, kb_rag, tracing


@pytest.fixture(autouse=True)
def _isolated_agent_storage(tmp_path, monkeypatch):
    """Fresh checkpoint + trace SQLite files per test, and fresh compiled
    graph / checkpointer singletons so tests never share state or a
    stale compiled graph from a previous test."""
    monkeypatch.setenv("AGENT_CHECKPOINT_DB_PATH", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.setenv("AGENT_TRACE_DB_PATH", str(tmp_path / "traces.sqlite"))
    checkpointing.reset_checkpointer_for_tests()
    graph.reset_compiled_graph_for_tests()
    yield
    checkpointing.reset_checkpointer_for_tests()
    graph.reset_compiled_graph_for_tests()


SAMPLE_CONTEXT = [
    {
        "source_document": "brasaland-loyalty-program.en.md",
        "section": "Program tiers",
        "chunk_index": 2,
        "text": "Members need at least 15 points, in increments of 5, to redeem Brasa Points.",
        "score": 0.65,
    }
]


def test_graph_compiles_without_structural_errors():
    # LangGraph's own validation (invalid node references, unreachable
    # nodes) runs at compile() time — a non-wired node or a dangling edge
    # target would raise here.
    graph.build_graph().compile()


def test_empty_question_short_circuits_without_retrieval_or_generation(monkeypatch):
    calls = {"retrieve": 0, "generate": 0}
    monkeypatch.setattr(kb_rag, "retrieve", lambda *a, **k: calls.__setitem__("retrieve", calls["retrieve"] + 1))
    monkeypatch.setattr(kb_rag, "generate_answer", lambda *a, **k: calls.__setitem__("generate", calls["generate"] + 1))

    result = graph.run_query("   ")

    assert result.outcome == "validation_error"
    assert result.validation_error == "Question must not be empty."
    assert result.answer is None
    assert calls == {"retrieve": 0, "generate": 0}


def test_supported_question_calls_retrieve_then_generate_exactly_once(monkeypatch):
    retrieve_calls = []
    generate_calls = []

    def fake_retrieve(question, *, k, min_score):
        retrieve_calls.append((question, k, min_score))
        return SAMPLE_CONTEXT

    def fake_generate_answer(question, context):
        generate_calls.append((question, context))
        return "You need at least 15 points to redeem Brasa Points."

    monkeypatch.setattr(kb_rag, "retrieve", fake_retrieve)
    monkeypatch.setattr(kb_rag, "generate_answer", fake_generate_answer)

    result = graph.run_query("How many points do I need to redeem Brasa Points?")

    assert result.outcome == "answered"
    assert result.answer == "You need at least 15 points to redeem Brasa Points."
    assert len(retrieve_calls) == 1
    assert len(generate_calls) == 1
    assert generate_calls[0][1] == SAMPLE_CONTEXT


def test_no_context_routes_to_no_info_without_calling_generation(monkeypatch):
    generate_calls = []
    monkeypatch.setattr(kb_rag, "retrieve", lambda question, *, k, min_score: [])
    monkeypatch.setattr(
        kb_rag, "generate_answer", lambda *a, **k: generate_calls.append(1) or "SHOULD NOT BE CALLED"
    )

    result = graph.run_query("What is the vacation policy for employees?")

    assert result.outcome == "no_context"
    assert result.answer == kb_rag.NO_CONTEXT_MESSAGE
    assert generate_calls == [], "the generation node/model must not run when there is no relevant context"


def test_retrieval_error_propagates_as_a_real_failure_not_as_no_context(monkeypatch):
    def boom(question, *, k, min_score):
        raise kb_rag.RetrievalServiceError("Qdrant unreachable")

    monkeypatch.setattr(kb_rag, "retrieve", boom)

    with pytest.raises(kb_rag.RetrievalServiceError):
        graph.run_query("Any question")


def test_generation_error_propagates_as_a_real_failure(monkeypatch):
    monkeypatch.setattr(kb_rag, "retrieve", lambda question, *, k, min_score: SAMPLE_CONTEXT)

    def boom(question, context):
        raise kb_rag.GenerationServiceError("Generation gateway down")

    monkeypatch.setattr(kb_rag, "generate_answer", boom)

    with pytest.raises(kb_rag.GenerationServiceError):
        graph.run_query("Any question")


def test_trace_records_node_order_routing_and_sources_for_a_supported_question(monkeypatch):
    monkeypatch.setattr(kb_rag, "retrieve", lambda question, *, k, min_score: SAMPLE_CONTEXT)
    monkeypatch.setattr(kb_rag, "generate_answer", lambda question, context: "answer text")

    result = graph.run_query("How many points do I need?")
    trace = tracing.get_trace(result.run_id)

    assert trace is not None
    assert trace["outcome"] == "answered"
    assert trace["final_answer"] == "answer text"

    node_events = [e for e in trace["events"] if e["type"] == "node"]
    assert [e["node"] for e in node_events] == ["validate_question", "classify_route", "retrieve", "generate"]

    retrieve_event = node_events[2]
    assert retrieve_event["output"]["context"][0]["source_document"] == "brasaland-loyalty-program.en.md"
    assert retrieve_event["output"]["context"][0]["score"] == 0.65

    routing_events = [e for e in trace["events"] if e["type"] == "routing"]
    assert [e["decision"] for e in routing_events] == ["classify_route", "retrieve", "generate"]


def test_trace_records_the_error_for_an_infrastructure_failure(monkeypatch):
    def boom(question, *, k, min_score):
        raise kb_rag.RetrievalServiceError("Qdrant unreachable")

    monkeypatch.setattr(kb_rag, "retrieve", boom)

    run_ids: list[str] = []
    original_start_run = tracing.start_run

    def capturing_start_run(question):
        run_id = original_start_run(question)
        run_ids.append(run_id)
        return run_id

    monkeypatch.setattr(tracing, "start_run", capturing_start_run)

    with pytest.raises(kb_rag.RetrievalServiceError):
        graph.run_query("Any question")

    trace = tracing.get_trace(run_ids[0])
    assert trace is not None
    assert trace["error"] is not None
    assert "RetrievalServiceError" in trace["error"]
    assert "Qdrant unreachable" in trace["error"]
    node_events = [e for e in trace["events"] if e["type"] == "node"]
    assert node_events[-1]["node"] == "retrieve"
    assert node_events[-1]["error"] is not None


def test_independent_runs_do_not_share_state(monkeypatch):
    monkeypatch.setattr(kb_rag, "retrieve", lambda question, *, k, min_score: SAMPLE_CONTEXT)
    monkeypatch.setattr(kb_rag, "generate_answer", lambda question, context: f"answer to: {question}")

    result_a = graph.run_query("Question A")
    result_b = graph.run_query("Question B")

    assert result_a.run_id != result_b.run_id
    assert result_a.answer == "answer to: Question A"
    assert result_b.answer == "answer to: Question B"

    trace_a = tracing.get_trace(result_a.run_id)
    trace_b = tracing.get_trace(result_b.run_id)
    assert trace_a["question"] == "Question A"
    assert trace_b["question"] == "Question B"


# ── Tool routing (incident_ticket) ──────────────────────────────────────
# These use `sql_engine` (tests/conftest.py) — a REAL in-memory SQLite
# round-trip through app.services.incidents, seeded via the real
# create_incident(), not a mocked/hardcoded ticket. This is still not the
# real production Supabase instance (see tests/pipelines/
# capture_rag_agent_traces.py's module docstring for that distinction and
# why it's currently blocked) but it is real application code reading
# and writing real rows, not a synthetic stand-in for the service layer.

from app.models.schemas import IncidentCreate, IncidentOrigin, IncidentStatus  # noqa: E402


def _seed_ticket(**overrides) -> dict:
    from app.services.incidents import create_incident

    defaults = dict(
        title="Fridge compressor failure",
        description="Walk-in fridge stopped cooling overnight",
        category="EQUIPMENT",
        status=IncidentStatus.OPEN,
        origin=IncidentOrigin.BRANCH,
        branch="COL-03",
    )
    defaults.update(overrides)
    return create_incident(IncidentCreate(**defaults))


def test_tool_only_question_calls_the_ticket_tool_and_not_rag(sql_engine, monkeypatch):
    ticket = _seed_ticket()
    retrieve_calls = []
    monkeypatch.setattr(kb_rag, "retrieve", lambda *a, **k: retrieve_calls.append(1))

    result = graph.run_query(f"¿En qué estado está el ticket {ticket['id']}?")

    assert result.outcome == "answered"
    assert ticket["status"] in result.answer
    assert ticket["id"] in result.answer
    assert retrieve_calls == [], "RAG must not run for a tool-only question"

    trace = tracing.get_trace(result.run_id)
    nodes = [e["node"] for e in trace["events"] if e["type"] == "node"]
    assert nodes == ["validate_question", "classify_route", "query_tool", "compose_tool_answer"]


def test_tool_question_for_a_nonexistent_ticket_reports_not_found_honestly(sql_engine):
    result = graph.run_query("¿En qué estado está el ticket BRS-999999?")

    assert result.outcome == "tool_not_found"
    assert "no encontré" in result.answer.lower()


def test_mixed_question_uses_both_the_ticket_tool_and_rag(sql_engine, monkeypatch):
    ticket = _seed_ticket()
    monkeypatch.setattr(kb_rag, "retrieve", lambda question, *, k, min_score: SAMPLE_CONTEXT)
    monkeypatch.setattr(kb_rag, "generate_answer", lambda question, context: "Policy says 15 points.")

    result = graph.run_query(f"El ticket {ticket['id']} ¿cumple la política de resolución?")

    assert result.outcome == "answered"
    assert ticket["id"] in result.answer
    assert "Policy says 15 points." in result.answer

    trace = tracing.get_trace(result.run_id)
    nodes = [e["node"] for e in trace["events"] if e["type"] == "node"]
    assert nodes == ["validate_question", "classify_route", "query_tool", "retrieve", "compose_mixed_answer"]


def test_mixed_question_degrades_gracefully_when_the_tool_fails(sql_engine, monkeypatch):
    """The ticket doesn't exist, but RAG still has a real policy answer —
    the final answer must say so honestly for each half, never fabricate
    the missing ticket status from the policy text."""
    monkeypatch.setattr(kb_rag, "retrieve", lambda question, *, k, min_score: SAMPLE_CONTEXT)
    monkeypatch.setattr(kb_rag, "generate_answer", lambda question, context: "Policy says 15 points.")

    result = graph.run_query("El ticket BRS-999999 ¿cumple la política de resolución?")

    assert result.outcome == "answered_partial"
    assert "no encontré" in result.answer.lower()
    assert "Policy says 15 points." in result.answer


def test_ambiguous_ticket_question_without_an_id_asks_for_clarification(monkeypatch):
    calls = {"retrieve": 0, "tool": 0}
    monkeypatch.setattr(kb_rag, "retrieve", lambda *a, **k: calls.__setitem__("retrieve", 1))

    result = graph.run_query("tengo un ticket, ¿cuál es su estado?")

    assert result.outcome == "clarification_needed"
    assert "identificador" in result.answer.lower()
    assert calls["retrieve"] == 0

    trace = tracing.get_trace(result.run_id)
    nodes = [e["node"] for e in trace["events"] if e["type"] == "node"]
    assert nodes == ["validate_question", "classify_route"]


def test_tool_timeout_produces_an_explicit_outcome_without_hanging(sql_engine, monkeypatch):
    import time

    from app.services.rag_agent.tools import contracts as tool_contracts

    def slow_get_incident_by_id(ticket_id):
        time.sleep(0.3)
        return None

    monkeypatch.setattr("app.services.rag_agent.tools.incident_ticket.get_incident_by_id", slow_get_incident_by_id)
    monkeypatch.setenv("AGENT_TOOL_TIMEOUT_SECONDS", "0.05")

    result = graph.run_query("¿En qué estado está el ticket BRS-000001?")

    assert result.outcome == "tool_timeout"
    assert "no respondió a tiempo" in result.answer.lower()
    assert tool_contracts.tool_timeout_seconds() == 0.05


def test_tool_service_error_is_reported_without_leaking_internal_detail(sql_engine, monkeypatch):
    def boom(ticket_id):
        raise RuntimeError("connection refused to 10.0.0.9:5432 user=prod_admin")

    monkeypatch.setattr("app.services.rag_agent.tools.incident_ticket.get_incident_by_id", boom)

    result = graph.run_query("¿En qué estado está el ticket BRS-000001?")

    assert result.outcome == "tool_error"
    assert "10.0.0.9" not in result.answer
    assert "prod_admin" not in result.answer


def test_invalid_tool_arguments_never_reach_the_tool(monkeypatch):
    """A question router bug that somehow produced a route="tool" with no
    usable ticket_id/filters must fail at argument validation, not run a
    guessed query — this directly exercises TicketQueryArgs' own
    validator through query_tool_node."""
    from app.services.rag_agent import question_router

    monkeypatch.setattr(
        question_router,
        "classify",
        lambda q: question_router.RouteDecision(
            route="tool", tool_name="incident_ticket", tool_args={}
        ),
    )

    with pytest.raises(Exception):
        graph.run_query("this will be routed with empty tool args")


def test_ticket_tool_never_writes_to_the_incidents_table(sql_engine):
    """Read-only guarantee: querying a ticket (found, not found, or via
    filters) never changes row count or content in the incidents table."""
    from sqlalchemy import select

    from app.models.incident_storage import incidents_table
    from app.services.rag_agent.tools.incident_ticket import TicketQueryArgs, query_ticket

    ticket = _seed_ticket()

    def _snapshot():
        with sql_engine.connect() as conn:
            rows = conn.execute(select(incidents_table)).all()
            return {row.id: dict(row._mapping) for row in rows}

    before = _snapshot()
    query_ticket(TicketQueryArgs(ticket_id=ticket["id"]))
    query_ticket(TicketQueryArgs(ticket_id="BRS-999999"))
    query_ticket(TicketQueryArgs(status=IncidentStatus.OPEN))
    after = _snapshot()

    assert before == after
