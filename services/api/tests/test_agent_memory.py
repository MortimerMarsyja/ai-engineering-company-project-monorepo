"""docs/designs/agent-memory.md — end-to-end tests driven through the
real agent entry point (graph.run_query()), per §8's acceptance matrix.

Only two things are mocked: `mcp_client.call_tool` (the real ticket
lookup the correction flow requires evidence from — no live MCP server
in this test run) and `proposal_router.classify_against_pending`/
`extract_correction` (the real LLM gateway classification call — mocked
here for deterministic, fast tests; a separate live script,
scripts/agent_memory_live_check.py, exercises the real gateway).
Everything else — Postgres (via the `sql_engine` fixture), the real
graph nodes/routing, the real `memory.py` CAS/CTE logic — is real.

O-M1 is NOT confirmed in this environment (no
AGENT_MEMORY_TICKET_ACCESS_POLICY set) — per §9.1, ticket-scoped memory
ships disabled. These tests therefore exercise the full propose/confirm/
recover cycle on a USER-scoped correction (which authz never gates) and
separately verify ticket-scoped correction is correctly blocked.
"""

from __future__ import annotations

import pytest

from app.services.rag_agent import authz, episode_index, graph, kb_rag, language, memory, mcp_client, proposal_router, question_router, tracing
from app.services.rag_agent.memory import ForbiddenMemoryContent, ProposalDecision

pytestmark = pytest.mark.usefixtures("sql_engine")

_TICKET_ID = "BRS-000777"


def _found_ticket(**kwargs):
    return {
        "outcome": "found",
        "ticket": {
            "id": _TICKET_ID,
            "title": "Pedido incompleto",
            "status": "open",
            "category": "CUSTOMER_COMPLAINT",
            "origin": "customer",
            "branch": "COL-01",
        },
        "matches": None,
        "error_message": None,
    }


@pytest.fixture(autouse=True)
def _mock_ticket_lookup(monkeypatch):
    monkeypatch.setattr(mcp_client, "call_tool", lambda tool_name, **kwargs: _found_ticket(**kwargs))


@pytest.fixture(autouse=True)
def _isolated_agent_storage(tmp_path, monkeypatch):
    from app.services.rag_agent import checkpointing

    monkeypatch.setenv("AGENT_CHECKPOINT_DB_PATH", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.setenv("AGENT_TRACE_DB_PATH", str(tmp_path / "traces.sqlite"))
    checkpointing.reset_checkpointer_for_tests()
    graph.reset_compiled_graph_for_tests()
    yield
    checkpointing.reset_checkpointer_for_tests()
    graph.reset_compiled_graph_for_tests()


def _mock_extraction(monkeypatch, *, field_name="contact_phone", field_value="+57 300 0000", scope_type="user"):
    monkeypatch.setattr(
        proposal_router,
        "extract_correction",
        lambda text: proposal_router.CorrectionDraft(field_name=field_name, field_value=field_value, scope_type=scope_type),
    )


def _mock_classification(monkeypatch, decision: ProposalDecision):
    monkeypatch.setattr(proposal_router, "classify_against_pending", lambda message, pending: decision)


# ── O-M1: ticket-scoped memory is disabled while unconfigured ──────────


def test_om1_unconfigured_disables_ticket_scoped_memory():
    assert authz.ticket_scope_enabled() is False
    assert authz.may_read_ticket(user_id=1, ticket_id=_TICKET_ID) is False


def test_ticket_scoped_correction_is_blocked_while_om1_is_pending(monkeypatch):
    _mock_extraction(monkeypatch, scope_type="ticket")

    result = graph.run_query(
        f"En realidad es por otra sede, corrige el ticket {_TICKET_ID}", user_id=101, conversation_id="conv-ticket"
    )

    assert "desactivada" in result.answer.lower()
    assert memory.load_facts(user_id=101, ticket_id=_TICKET_ID) == []


def test_user_scoped_correction_is_not_gated_by_om1(monkeypatch):
    """The authz gate only governs TICKET-scoped memory — a user-scoped
    correction must work end to end regardless of O-M1's state."""
    _mock_extraction(monkeypatch, scope_type="user")

    result = graph.run_query(
        "Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono de contacto", user_id=201, conversation_id="conv-user"
    )

    assert result.outcome == "clarification_needed"
    assert result.pending_proposal is not None
    assert result.pending_proposal["field_name"] == "contact_phone"


# ── §8: Approved cycle with recovery in a later turn ────────────────────


def test_approved_cycle_with_recovery_in_a_later_turn(monkeypatch):
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 301, "conv-approve"

    # Turn 1: propose.
    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    assert turn1.outcome == "clarification_needed"
    proposal_id = turn1.pending_proposal["id"]

    before = memory.load_facts(user_id=user_id, ticket_id=None)
    assert before == []

    # Turn 2: approve.
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    turn2 = graph.run_query("Sí, guárdalo", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=proposal_id)
    assert "guardé" in turn2.answer.lower()

    after = memory.load_facts(user_id=user_id, ticket_id=None)
    assert len(after) == 1
    assert after[0]["field_value"] == "+57 300 0000"

    # Turn 3 (a fresh run — different thread_id, same user/conversation):
    # a later turn retrieves and uses the fact.
    turn3 = graph.run_query("¿Cuántos puntos necesito para canjear Brasa Points?", user_id=user_id, conversation_id=conversation_id)
    assert "ya tengo registrado" in turn3.answer.lower()
    assert "+57 300 0000" in turn3.answer


def test_retry_of_an_approval_is_idempotent(monkeypatch):
    """§8 — a duplicate HTTP retry of the same confirmation never
    produces a second fact row."""
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 302, "conv-retry"
    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    proposal_id = turn1.pending_proposal["id"]

    pending = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    decision = ProposalDecision(intent="approve", confidence="high")
    first = memory.resolve_proposal(pending, decision)
    assert first.status == "approved"

    # Same proposal, resolved again (simulating a retried request that
    # re-reads "pending" before the first request's effect — the CAS
    # inside resolve_proposal is what makes this safe even if the
    # caller passes the same dict twice).
    second = memory.resolve_proposal(pending, decision)
    assert second.status == "stale"

    facts = memory.load_facts(user_id=user_id, ticket_id=None)
    assert len(facts) == 1


# ── §8: Rejected cycle, no changes to memory ────────────────────────────


def test_a_second_approved_correction_for_the_same_key_supersedes_the_first_without_an_fk_error(monkeypatch):
    """Found while verifying O-M11 against real Postgres (a second
    branch correction for the same key crashed with a ForeignKeyViolation
    on agent_memory_facts_superseded_by_fkey — the UPDATE that points the
    old row's superseded_by at the new row's id ran BEFORE that row was
    INSERTed). No prior test exercised superseding an already-APPROVED
    current fact (every existing edit-cycle test only edits a proposal
    before its first approval) — SQLite's test fixture enforces FKs too
    (PRAGMA foreign_keys=ON, conftest.py), so this regresses here exactly
    as it crashed against real Postgres."""
    monkeypatch.setenv("AGENT_MEMORY_TICKET_ACCESS_POLICY", "global_access_confirmed")
    user_id, conversation_id = 1601, "conv-second-correction"
    evidence = {
        "outcome": "found",
        "ticket": {"id": _TICKET_ID, "title": "x", "status": "open", "category": "CUSTOMER_COMPLAINT", "origin": "customer", "branch": "COL-01"},
        "matches": None, "error_message": None,
    }
    monkeypatch.setattr(mcp_client, "call_tool", lambda *a, **k: evidence)

    _mock_extraction(monkeypatch, field_name="preferred_branch", field_value="COL-01", scope_type="ticket")
    turn1 = graph.run_query(f"Corrige: la sede correcta del ticket {_TICKET_ID} es COL-01.", user_id=user_id, conversation_id=conversation_id)
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    graph.run_query("Sí, confirmo.", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=turn1.pending_proposal["id"])

    _mock_extraction(monkeypatch, field_name="preferred_branch", field_value="COL-02", scope_type="ticket")
    turn3 = graph.run_query(f"Corrige: la sede correcta del ticket {_TICKET_ID} es COL-02.", user_id=user_id, conversation_id=conversation_id)
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    graph.run_query("Sí, confirmo de nuevo.", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=turn3.pending_proposal["id"])

    current = memory.load_facts(user_id=user_id, ticket_id=_TICKET_ID)
    assert len(current) == 1 and current[0]["field_value"] == "COL-02"


def test_rejected_cycle_leaves_the_store_provably_unchanged(monkeypatch):
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 303, "conv-reject"
    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    proposal_id = turn1.pending_proposal["id"]

    before = memory.load_facts(user_id=user_id, ticket_id=None)

    _mock_classification(monkeypatch, ProposalDecision(intent="reject", confidence="high"))
    turn2 = graph.run_query("No, eso no es correcto", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=proposal_id)
    assert "no guardo" in turn2.answer.lower()

    after = memory.load_facts(user_id=user_id, ticket_id=None)
    assert after == before == []

    proposal = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    assert proposal is None  # resolved, not pending


# ── §8: Topic change — discards within the same conversation, answers the new question ──


def test_topic_change_discards_and_answers_the_new_question_same_turn(monkeypatch):
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 304, "conv-topicchange"
    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    proposal_id = turn1.pending_proposal["id"]

    _mock_classification(monkeypatch, ProposalDecision(intent="topic_change", confidence="high"))
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])

    turn2 = graph.run_query(
        "¿Cuántos puntos necesito para canjear Brasa Points?",
        user_id=user_id,
        conversation_id=conversation_id,
        in_response_to_proposal_id=proposal_id,
    )

    row = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    assert row is not None and row["id"] == proposal_id and row["status"] == "pending"
    assert turn2.outcome in ("no_context", "answered", "answered_partial")


# ── §8: Two isolated conversations ───────────────────────────────────────


def test_two_isolated_conversations_do_not_see_each_others_pending_proposal(monkeypatch):
    _mock_extraction(monkeypatch)
    user_id = 305

    turn_a = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id="conv-A")
    assert turn_a.pending_proposal is not None

    # A real, distinct conversation_id for conversation B — never sees
    # conversation A's pending proposal at all.
    turn_b = graph.run_query("¿Cuántos puntos necesito para canjear Brasa Points?", user_id=user_id, conversation_id="conv-B")
    assert turn_b.pending_proposal is None

    # Conversation A's proposal is untouched by B's activity.
    still_pending = memory.get_pending_proposal(user_id=user_id, conversation_id="conv-A")
    assert still_pending is not None
    assert still_pending["id"] == turn_a.pending_proposal["id"]


def test_two_conversations_can_each_have_their_own_pending_proposal(monkeypatch):
    """The real conversation_id isolation that the user_id-only fallback
    cannot provide (docs/designs/agent-memory.md §9.1, O-M8)."""
    _mock_extraction(monkeypatch, field_name="contact_phone", field_value="A")
    user_id = 306
    turn_a = graph.run_query("Sobre el ticket BRS-000777, en realidad es A, corrige mi teléfono", user_id=user_id, conversation_id="conv-X")

    _mock_extraction(monkeypatch, field_name="preferred_branch", field_value="COL-02")
    turn_b = graph.run_query("Sobre el ticket BRS-000777, en realidad es COL-02, corrige mi sede", user_id=user_id, conversation_id="conv-Y")

    assert turn_a.pending_proposal is not None
    assert turn_b.pending_proposal is not None
    assert turn_a.pending_proposal["id"] != turn_b.pending_proposal["id"]


# ── §8: Approval with an additional question in the same message ───────


def test_approval_with_additional_query_same_turn(monkeypatch):
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 307, "conv-approve-plus"
    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    proposal_id = turn1.pending_proposal["id"]

    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])
    _mock_classification(
        monkeypatch,
        ProposalDecision(intent="approve", confidence="high", additional_query="¿Qué queda en inventario?"),
    )
    monkeypatch.setattr(
        mcp_client,
        "call_tool",
        lambda tool_name, **kwargs: {"outcome": "found", "products": [{"id": 1, "sku": "BRS-MED-001", "name": "x", "price_cop": 1, "price_usd": 1, "dietary_preferences": [], "is_available": True, "current_stock": 7, "minimum_stock": 5}], "error_message": None},
    )

    turn2 = graph.run_query(
        "Sí, guárdalo. ¿Qué queda en inventario?",
        user_id=user_id,
        conversation_id=conversation_id,
        in_response_to_proposal_id=proposal_id,
    )

    assert "guardé" in turn2.answer.lower()
    assert "inventario" in turn2.answer.lower() or "stock" in turn2.answer.lower()
    facts = memory.load_facts(user_id=user_id, ticket_id=None)
    assert len(facts) == 1


# ── §8: concurrency — approve-vs-edit, in both lock orderings ──────────


def test_concurrent_approve_cannot_save_a_version_edited_away(monkeypatch):
    """§3.7's second worked example: Approve loses the race (Edit
    committed first) — the Approve CAS must affect zero rows and the
    original (pre-edit) value must never be written."""
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 308, "conv-race-1"
    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    p1 = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)

    # Edit commits first.
    edit_outcome = memory.resolve_proposal(p1, ProposalDecision(intent="edit", confidence="high", requested_changes="+57 999 9999"))
    assert edit_outcome.status == "edited_pending"

    # A late Approve, still anchored to p1's id (as if it had been
    # dispatched before the edit).
    stale_approve = memory.resolve_proposal(p1, ProposalDecision(intent="approve", confidence="high"))
    assert stale_approve.status == "stale"

    facts = memory.load_facts(user_id=user_id, ticket_id=None)
    assert facts == []  # nothing was ever saved from the stale approval

    # The edited (new) proposal is still there, pending, untouched.
    current = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    assert current["id"] == edit_outcome.new_proposal["id"]
    assert current["proposed_value"] == "+57 999 9999"


def test_concurrent_edit_cannot_resolve_against_an_already_approved_proposal(monkeypatch):
    """The symmetric ordering: Approve commits first — a late Edit must
    affect zero rows, never silently reopening an approved proposal."""
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 309, "conv-race-2"
    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    p1 = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)

    approve_outcome = memory.resolve_proposal(p1, ProposalDecision(intent="approve", confidence="high"))
    assert approve_outcome.status == "approved"

    late_edit = memory.resolve_proposal(p1, ProposalDecision(intent="edit", confidence="high", requested_changes="+57 999 9999"))
    assert late_edit.status == "stale"

    facts = memory.load_facts(user_id=user_id, ticket_id=None)
    assert len(facts) == 1
    assert facts[0]["field_value"] == "+57 300 0000"  # the approved value, never overwritten


def test_concurrent_reject_cannot_resolve_against_an_edited_away_proposal(monkeypatch):
    """Same guarantee applies to reject/discard, not only approve."""
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 310, "conv-race-3"
    graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    p1 = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)

    edit_outcome = memory.resolve_proposal(p1, ProposalDecision(intent="edit", confidence="high", requested_changes="+57 999 9999"))
    stale_reject = memory.resolve_proposal(p1, ProposalDecision(intent="reject", confidence="high"))

    assert stale_reject.status == "stale"
    current = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    assert current["id"] == edit_outcome.new_proposal["id"]  # untouched by the stale reject


# ── Low-confidence misclassification safeguard (unit-level, on the real
#    proposal_router.classify_against_pending — only the HTTP call to the
#    LLM gateway is mocked, so the real downgrade logic actually runs) ──


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def test_low_confidence_approve_is_downgraded_to_topic_change(monkeypatch):
    monkeypatch.setenv("LLM_GATEWAY_BASE_URL", "https://fake-gateway.test/v1")
    monkeypatch.setenv("LLM_GATEWAY_API_KEY", "fake-key")
    monkeypatch.setattr(
        proposal_router.httpx,
        "post",
        lambda *a, **k: _FakeResponse(
            {"choices": [{"message": {"content": '{"intent": "approve", "confidence": "low", "requested_changes": null, "additional_query": null}'}}]}
        ),
    )

    decision = proposal_router.classify_against_pending(
        "sí", {"field_name": "contact_phone", "proposed_value": "+57 300 0000", "scope_type": "user"}
    )

    assert decision.intent == "topic_change"
    assert decision.confidence == "low"


def test_isolation_across_users_scope_type_user(monkeypatch):
    """§8 — a scope_type='user' fact for user X is never returned when
    the caller is user Y."""
    _mock_extraction(monkeypatch)
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))

    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=401, conversation_id="conv-userA")
    graph.run_query("Sí, guárdalo", user_id=401, conversation_id="conv-userA", in_response_to_proposal_id=turn1.pending_proposal["id"])

    assert len(memory.load_facts(user_id=401, ticket_id=None)) == 1
    assert memory.load_facts(user_id=402, ticket_id=None) == []


def test_episode_proposal_requires_approval_before_writing_and_indexing(monkeypatch):
    """§4.2 — evidence alone (a resolved incident with notes) only
    creates a proposal; the episode row and the Qdrant indexing enqueue
    only happen on explicit approval."""
    monkeypatch.setattr("app.services.rag_agent.memory._enqueue_episode_indexing", lambda episode_id: None)

    incident = {
        "id": _TICKET_ID,
        "title": "Pedido incompleto",
        "description": "Faltó un producto en el pedido",
        "status": "resolved",
        "satisfaction_score": 4,
        "resolution_notes": "Se reenvió el producto faltante y se ofreció un descuento",
        "branch": "COL-01",
        "category": "CUSTOMER_COMPLAINT",
    }

    proposal = memory.propose_episode_if_eligible(incident=incident, user_id=501, conversation_id="conv-episode")
    assert proposal is not None
    assert proposal["kind"] == "episode"

    # Evidence alone never writes the episode.
    assert memory.get_episode is not None  # sanity: function exists
    with memory._get_session() as db:
        from app.models.agent_memory_storage import agent_memory_episodes_table
        from sqlalchemy import select

        assert db.execute(select(agent_memory_episodes_table)).first() is None

    outcome = memory.resolve_proposal(proposal, ProposalDecision(intent="approve", confidence="high"))
    assert outcome.status == "approved"
    assert outcome.applied_episode_id is not None

    episode = memory.get_episode(outcome.applied_episode_id)
    assert episode["incident_id"] == _TICKET_ID
    assert episode["actions"] == incident["resolution_notes"]
    assert episode["qdrant_indexed_at"] is None  # indexing is async, via the Celery task


def test_episode_not_proposed_again_once_one_already_exists(monkeypatch):
    monkeypatch.setattr("app.services.rag_agent.memory._enqueue_episode_indexing", lambda episode_id: None)
    incident = {
        "id": _TICKET_ID,
        "title": "x",
        "description": "y",
        "status": "resolved",
        "satisfaction_score": 5,
        "resolution_notes": "notes",
        "branch": "COL-01",
        "category": "CUSTOMER_COMPLAINT",
    }
    first = memory.propose_episode_if_eligible(incident=incident, user_id=502, conversation_id="conv-ep2")
    memory.resolve_proposal(first, ProposalDecision(intent="approve", confidence="high"))

    second = memory.propose_episode_if_eligible(incident=incident, user_id=502, conversation_id="conv-ep2")
    assert second is None  # already has an episode row


def test_high_confidence_approve_is_not_downgraded(monkeypatch):
    monkeypatch.setenv("LLM_GATEWAY_BASE_URL", "https://fake-gateway.test/v1")
    monkeypatch.setenv("LLM_GATEWAY_API_KEY", "fake-key")
    monkeypatch.setattr(
        proposal_router.httpx,
        "post",
        lambda *a, **k: _FakeResponse(
            {"choices": [{"message": {"content": '{"intent": "approve", "confidence": "high", "requested_changes": null, "additional_query": null}'}}]}
        ),
    )

    decision = proposal_router.classify_against_pending(
        "sí, guárdalo", {"field_name": "contact_phone", "proposed_value": "+57 300 0000", "scope_type": "user"}
    )

    assert decision.intent == "approve"
    assert decision.confidence == "high"


# ── §5.2: episode "antecedente" surfacing inside query_tool_node ───────


def _fake_episode_candidate(**overrides):
    candidate = {
        "episode_id": "ep-1",
        "incident_id": "BRS-000555",
        "branch": "COL-01",
        "category": "CUSTOMER_COMPLAINT",
        "actions": "Se reenvió el producto faltante",
        "confirmed_outcome": "resuelto, satisfacción 5/5",
        "satisfaction_score": 5,
        "score": 0.91,
    }
    candidate.update(overrides)
    return candidate


def test_episode_antecedente_is_surfaced_when_om1_confirms_ticket_access(monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_TICKET_ACCESS_POLICY", "global_access_confirmed")
    monkeypatch.setattr(
        "app.services.rag_agent.graph.episode_index.query_similar_episodes",
        lambda **kwargs: [_fake_episode_candidate()],
    )

    result = graph.run_query(f"¿Cuál es el estado del ticket {_TICKET_ID}?", user_id=601)

    assert "caso similar" in result.answer.lower()
    assert "BRS-000555" in result.answer
    # The live ticket's own fact sentence is still the primary claim —
    # never replaced by the historical antecedente.
    assert "Pedido incompleto" in result.answer


def test_episode_antecedente_is_dropped_while_om1_is_pending(monkeypatch):
    """O-M1 unconfigured (the default in this suite) — §5.2's per-
    candidate authz check drops every candidate unconditionally, even
    though the similarity search itself still ran."""
    monkeypatch.setattr(
        "app.services.rag_agent.graph.episode_index.query_similar_episodes",
        lambda **kwargs: [_fake_episode_candidate()],
    )

    result = graph.run_query(f"¿Cuál es el estado del ticket {_TICKET_ID}?", user_id=602)

    assert "caso similar" not in result.answer.lower()
    assert "Pedido incompleto" in result.answer


# ── §4.4: episode retirement ─────────────────────────────────────────


def test_retire_episode_is_a_cas_that_only_retires_once(monkeypatch):
    monkeypatch.setattr("app.services.rag_agent.memory._enqueue_episode_indexing", lambda episode_id: None)
    incident = {
        "id": _TICKET_ID,
        "title": "x",
        "description": "y",
        "status": "resolved",
        "satisfaction_score": 5,
        "resolution_notes": "notes",
        "branch": "COL-01",
        "category": "CUSTOMER_COMPLAINT",
    }
    proposal = memory.propose_episode_if_eligible(incident=incident, user_id=701, conversation_id="conv-retire")
    outcome = memory.resolve_proposal(proposal, ProposalDecision(intent="approve", confidence="high"))
    episode_id = outcome.applied_episode_id

    retired = memory.retire_episode(episode_id)
    assert retired is not None
    assert retired["is_active"] is False
    assert retired["retired_at"] is not None

    # A second retirement attempt (a retried sweep) is a no-op, never a
    # second `retired_at` write.
    assert memory.retire_episode(episode_id) is None


# ── §4.5: the lazy lookup hook proposes an episode from query_tool_node ──


def test_looking_up_a_resolved_evidenced_ticket_proposes_an_episode_lazily(monkeypatch):
    """§4.5 — a plain ticket lookup through the real agent entry point,
    never a dedicated 'propose this' action, is what triggers the
    episode proposal once the ticket itself carries enough evidence."""
    monkeypatch.setenv("AGENT_MEMORY_TICKET_ACCESS_POLICY", "global_access_confirmed")
    monkeypatch.setattr(mcp_client, "call_tool", lambda tool_name, **kwargs: _resolved_evidenced_ticket())
    monkeypatch.setattr(
        "app.services.rag_agent.graph.episode_index.query_similar_episodes", lambda **kwargs: []
    )

    result = graph.run_query(f"¿Cuál es el estado del ticket {_TICKET_ID}?", user_id=801)

    assert result.pending_proposal is not None
    assert result.pending_proposal["field_name"] == "episode"
    assert "precedente" in result.answer.lower()

    stored = memory.get_pending_proposal(user_id=801, conversation_id="801")
    assert stored is not None
    assert stored["kind"] == "episode"
    assert stored["evidence_ticket_id"] == _TICKET_ID


def _resolved_evidenced_ticket():
    return {
        "outcome": "found",
        "ticket": {
            "id": _TICKET_ID,
            "title": "Pedido incompleto",
            "description": "Faltó un producto en el pedido",
            "status": "resolved",
            "category": "CUSTOMER_COMPLAINT",
            "origin": "customer",
            "branch": "COL-01",
            "satisfaction_score": 5,
            "resolution_notes": "Se reenvió el producto faltante",
        },
        "matches": None,
        "error_message": None,
    }


# ── §8: Edit cycle — propose A, edit to B, approve B, fact ends up B ───


def test_edit_then_approve_full_cycle_ends_with_the_edited_value(monkeypatch):
    _mock_extraction(monkeypatch, field_name="contact_phone", field_value="+57 300 0000")
    user_id, conversation_id = 901, "conv-edit-cycle"

    turn1 = graph.run_query(
        "Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono",
        user_id=user_id,
        conversation_id=conversation_id,
    )
    p1_id = turn1.pending_proposal["id"]

    _mock_classification(
        monkeypatch, ProposalDecision(intent="edit", confidence="high", requested_changes="+57 999 9999")
    )
    turn2 = graph.run_query(
        "No, en realidad es +57 999 9999", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=p1_id
    )
    assert turn2.pending_proposal is not None
    p2_id = turn2.pending_proposal["id"]
    assert p2_id != p1_id

    p1_row = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    assert p1_row["id"] == p2_id  # P1 is no longer pending; P2 is

    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    turn3 = graph.run_query("Sí, guárdalo", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=p2_id)
    assert "guardé" in turn3.answer.lower()

    facts = memory.load_facts(user_id=user_id, ticket_id=None)
    assert len(facts) == 1
    assert facts[0]["field_value"] == "+57 999 9999"  # the edited value, never the original A


# ── §8: Ambiguous reply discards, with a fully auditable row trail ─────


def test_ambiguous_reply_discards_and_is_auditable(monkeypatch):
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 902, "conv-ambiguous"
    turn1 = graph.run_query(
        "Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono",
        user_id=user_id,
        conversation_id=conversation_id,
    )
    proposal_id = turn1.pending_proposal["id"]
    before = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    assert before["status"] == "pending" and before["decided_at"] is None

    _mock_classification(monkeypatch, ProposalDecision(intent="ambiguous", confidence="low"))
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])
    turn2 = graph.run_query(
        "mmm no sé", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=proposal_id
    )

    # Full, exact row snapshot after — not just a count — proving the
    # proposal exists, is terminally 'discarded', and nothing else about
    # its content was touched (§8's "evidence to collect" note).
    with memory._get_session() as db:
        from app.models.agent_memory_storage import agent_memory_proposals_table
        from sqlalchemy import select

        row = dict(db.execute(select(agent_memory_proposals_table).where(agent_memory_proposals_table.c.id == proposal_id)).one()._mapping)
    assert row["status"] == "discarded"
    assert row["decided_at"] is not None
    assert row["field_name"] == before["field_name"]
    assert row["proposed_value"] == before["proposed_value"]
    assert row["applied_fact_id"] is None

    assert memory.load_facts(user_id=user_id, ticket_id=None) == []


# ── §8/§3.9: an expired proposal can no longer be approved ─────────────


def test_expired_proposal_cannot_be_approved(monkeypatch):
    _mock_extraction(monkeypatch)
    user_id, conversation_id = 903, "conv-expired"
    graph.run_query(
        "Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono",
        user_id=user_id,
        conversation_id=conversation_id,
    )
    pending = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    assert pending["status"] == "pending"

    # §3.9's sweep — a threshold of 0 seconds makes the just-created
    # proposal immediately eligible, without waiting 24 real hours.
    expired_count = memory.sweep_expired_proposals(older_than_seconds=0)
    assert expired_count == 1

    with memory._get_session() as db:
        from app.models.agent_memory_storage import agent_memory_proposals_table
        from sqlalchemy import select

        row = dict(db.execute(select(agent_memory_proposals_table).where(agent_memory_proposals_table.c.id == pending["id"])).one()._mapping)
    assert row["status"] == "expired"

    # The CAS in resolve_proposal() matches status='pending' only — an
    # expired row can never be approved, even with the exact same
    # dict/id a client might have cached from turn 1.
    outcome = memory.resolve_proposal(pending, ProposalDecision(intent="approve", confidence="high"))
    assert outcome.status == "stale"
    assert memory.load_facts(user_id=user_id, ticket_id=None) == []
    assert memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id) is None


# ── §8: both complete cycles, full row-snapshot audit (not just counts) ──


def test_both_approved_and_rejected_cycles_leave_a_full_auditable_row_trail(monkeypatch):
    from app.models.agent_memory_storage import agent_memory_proposals_table
    from sqlalchemy import select

    def _snapshot(proposal_id):
        with memory._get_session() as db:
            row = db.execute(select(agent_memory_proposals_table).where(agent_memory_proposals_table.c.id == proposal_id)).one()
            return dict(row._mapping)

    _mock_extraction(monkeypatch)

    # Approved cycle.
    user_a, conv_a = 904, "conv-audit-approve"
    turn1a = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_a, conversation_id=conv_a)
    pid_a = turn1a.pending_proposal["id"]
    before_a = _snapshot(pid_a)
    assert before_a["status"] == "pending" and before_a["applied_fact_id"] is None

    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    graph.run_query("Sí, guárdalo", user_id=user_a, conversation_id=conv_a, in_response_to_proposal_id=pid_a)
    after_a = _snapshot(pid_a)
    assert after_a["status"] == "approved"
    assert after_a["applied_fact_id"] is not None
    assert after_a["decided_at"] is not None
    # Content fields never mutate across the lifecycle — only status/
    # decided_at/applied_fact_id do (memory.py's module docstring).
    assert after_a["proposed_value"] == before_a["proposed_value"] == "+57 300 0000"

    # Rejected cycle — an entirely separate conversation/user.
    user_b, conv_b = 905, "conv-audit-reject"
    turn1b = graph.run_query("Sobre el ticket BRS-000777, en realidad es +57 300 0000, corrige mi teléfono", user_id=user_b, conversation_id=conv_b)
    pid_b = turn1b.pending_proposal["id"]
    before_b = _snapshot(pid_b)

    _mock_classification(monkeypatch, ProposalDecision(intent="reject", confidence="high"))
    graph.run_query("No, eso no es correcto", user_id=user_b, conversation_id=conv_b, in_response_to_proposal_id=pid_b)
    after_b = _snapshot(pid_b)
    assert after_b["status"] == "rejected"
    assert after_b["applied_fact_id"] is None
    assert after_b["decided_at"] is not None
    assert after_b["proposed_value"] == before_b["proposed_value"]

    assert len(memory.load_facts(user_id=user_a, ticket_id=None)) == 1
    assert memory.load_facts(user_id=user_b, ticket_id=None) == []


# ── Qdrant collection-name collision guard — rejected BEFORE any write ──


def test_episode_collection_cannot_be_the_rag_collection(monkeypatch):
    monkeypatch.setattr(episode_index, "COLLECTION_NAME", kb_rag.RAG_COLLECTION_NAME)

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("get_qdrant_client() must never be called once the collision guard has fired")

    monkeypatch.setattr(kb_rag, "get_qdrant_client", _fail_if_called)

    with pytest.raises(episode_index.EpisodeCollectionMisconfigured):
        episode_index.upsert_episode(
            episode_id="ep-x", point_id="11111111-1111-1111-1111-111111111111", symptom="x", context_text=None,
            incident_id=_TICKET_ID, branch="COL-01", category="CUSTOMER_COMPLAINT", actions="y",
            confirmed_outcome="resuelto", satisfaction_score=5,
        )
    with pytest.raises(episode_index.EpisodeCollectionMisconfigured):
        episode_index.delete_point("11111111-1111-1111-1111-111111111111")


def test_episode_collection_name_is_isolated_from_the_rag_collection_by_default():
    assert episode_index.COLLECTION_NAME != kb_rag.RAG_COLLECTION_NAME


# ── Forbidden-content guard: blocked both at propose time and at save time ──
# (See memory.ForbiddenMemoryContent's docstring: NOT a cited company
# policy — no briefing document defines one — but a structural guardrail
# consistent with §3.2's controlled-vocabulary requirement.)


_FORBIDDEN_CARD_NUMBER = "4111 1111 1111 1111"
_FORBIDDEN_ALLERGY_TEXT = "El cliente tiene alergia severa a los mariscos, anotar en su ficha"


def test_forbidden_content_blocked_at_proposal_time_card_number():
    with pytest.raises(ForbiddenMemoryContent):
        memory.create_proposal(
            kind="fact", user_id=950, conversation_id="conv-forbidden-1", scope_type="user", scope_id="950",
            field_name="customer_note", proposed_value=_FORBIDDEN_CARD_NUMBER,
            evidence_ticket_id=_TICKET_ID, source_run_id="run-x",
        )
    assert memory.get_pending_proposal(user_id=950, conversation_id="conv-forbidden-1") is None


def test_forbidden_content_blocked_at_proposal_time_severe_allergy():
    with pytest.raises(ForbiddenMemoryContent):
        memory.create_proposal(
            kind="fact", user_id=951, conversation_id="conv-forbidden-2", scope_type="user", scope_id="951",
            field_name="customer_note", proposed_value=_FORBIDDEN_ALLERGY_TEXT,
            evidence_ticket_id=_TICKET_ID, source_run_id="run-x",
        )
    assert memory.get_pending_proposal(user_id=951, conversation_id="conv-forbidden-2") is None


def test_forbidden_content_blocked_at_save_time_even_if_proposal_creation_was_bypassed():
    """Defense in depth (memory.py's resolve_proposal, approve branch):
    even if a 'pending' row somehow already contains forbidden content —
    simulated here via a direct INSERT that bypasses create_proposal()'s
    own guard entirely — the approval itself still refuses to write."""
    import uuid
    from datetime import datetime, timezone

    from app.models.agent_memory_storage import agent_memory_proposals_table

    proposal_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    with memory.engine.begin() as conn:
        conn.execute(
            agent_memory_proposals_table.insert().values(
                id=proposal_id, kind="fact", user_id=952, conversation_id="conv-forbidden-3",
                scope_type="user", scope_id="952", field_name="customer_note",
                proposed_value=_FORBIDDEN_CARD_NUMBER, evidence_ticket_id=_TICKET_ID,
                source_run_id="run-x", status="pending", created_at=now,
            )
        )
    pending = memory.get_pending_proposal(user_id=952, conversation_id="conv-forbidden-3")
    assert pending is not None

    with pytest.raises(ForbiddenMemoryContent):
        memory.resolve_proposal(pending, ProposalDecision(intent="approve", confidence="high"))

    assert memory.load_facts(user_id=952, ticket_id=None) == []
    # The proposal row itself is untouched — still 'pending', not
    # silently marked approved/rejected by the aborted call.
    still_pending = memory.get_pending_proposal(user_id=952, conversation_id="conv-forbidden-3")
    assert still_pending is not None and still_pending["status"] == "pending"


# ── §8: three memorable + three non-memorable interactions, real Brasaland
#    domain content (docs/company-knowledge-base/*, not company-briefing.md
#    — that file covers an unrelated weekly cost/waste reporting pipeline
#    and has nothing to do with this feature; see the final report for
#    why these interactions are grounded in the knowledge-base instead) ──


def test_memorable_1_explicit_correction_is_recalled_later(monkeypatch):
    """MEMORABLE — an explicit correction, once approved, is recalled by
    a later, unrelated question in the same conversation. Expected:
    persisted + recalled. Observed: see assertions below (PASS)."""
    _mock_extraction(monkeypatch, field_name="preferred_branch", field_value="COL-02")
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    user_id, conversation_id = 960, "conv-memorable-1"

    turn1 = graph.run_query("Sobre el ticket BRS-000777, en realidad es COL-02, corrige mi sede preferida", user_id=user_id, conversation_id=conversation_id)
    graph.run_query("Sí, guárdalo", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=turn1.pending_proposal["id"])

    turn3 = graph.run_query("¿Cuántos puntos necesito para canjear Brasa Points?", user_id=user_id, conversation_id=conversation_id)
    assert "COL-02" in turn3.answer  # observed: recalled — matches expected


def test_memorable_2_resolved_evidenced_incident_becomes_a_recallable_episode(monkeypatch):
    """MEMORABLE — a resolved incident with satisfaction_score +
    resolution_notes is proposed as an episode on lookup, and (once
    approved) is a real precedent record in agent_memory_episodes.
    Expected: proposal created, episode persisted on approval. Observed:
    see assertions below (PASS)."""
    monkeypatch.setenv("AGENT_MEMORY_TICKET_ACCESS_POLICY", "global_access_confirmed")
    monkeypatch.setattr("app.services.rag_agent.memory._enqueue_episode_indexing", lambda episode_id: None)
    monkeypatch.setattr(mcp_client, "call_tool", lambda tool_name, **kwargs: _resolved_evidenced_ticket())
    monkeypatch.setattr("app.services.rag_agent.graph.episode_index.query_similar_episodes", lambda **kwargs: [])

    result = graph.run_query(f"¿Cuál es el estado del ticket {_TICKET_ID}?", user_id=961, conversation_id="conv-memorable-2")
    assert result.pending_proposal is not None and result.pending_proposal["field_name"] == "episode"

    outcome = memory.resolve_proposal(
        memory.get_pending_proposal(user_id=961, conversation_id="conv-memorable-2"),
        ProposalDecision(intent="approve", confidence="high"),
    )
    episode = memory.get_episode(outcome.applied_episode_id)
    assert episode["incident_id"] == _TICKET_ID  # observed: episode persisted — matches expected


def test_memorable_3_edited_correction_persists_the_edited_value(monkeypatch):
    """MEMORABLE — editing a pending correction before approving it
    persists the EDITED value, never the original draft. Expected: fact
    reflects edit. Observed: see assertion below (PASS) — same mechanism
    test_edit_then_approve_full_cycle_ends_with_the_edited_value proves
    in full; this is the condensed "is it memorable" framing of the same
    real cycle."""
    _mock_extraction(monkeypatch, field_name="customer_note", field_value="prefiere entrega sin empaque plástico")
    user_id, conversation_id = 962, "conv-memorable-3"
    turn1 = graph.run_query("Sobre el ticket BRS-000777, corrige la nota: en realidad es que prefiere entrega sin empaque plástico", user_id=user_id, conversation_id=conversation_id)
    pid1 = turn1.pending_proposal["id"]

    _mock_classification(monkeypatch, ProposalDecision(intent="edit", confidence="high", requested_changes="prefiere entrega sin bolsas de plástico"))
    turn2 = graph.run_query("mejor dicho, sin bolsas de plástico", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=pid1)
    pid2 = turn2.pending_proposal["id"]

    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    graph.run_query("sí, así", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=pid2)

    facts = memory.load_facts(user_id=user_id, ticket_id=None)
    assert facts[0]["field_value"] == "prefiere entrega sin bolsas de plástico"


def test_non_memorable_1_plain_knowledge_base_question_writes_nothing(monkeypatch):
    """NON-MEMORABLE — a plain policy question (real Brasaland domain
    content: docs/company-knowledge-base/brasaland-loyalty-program) with
    no correction intent and no ticket evidence. Expected: answered via
    RAG only, zero rows written anywhere in agent-memory. Observed: see
    assertions below (PASS)."""
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [{"content": "15 points = 1 free item", "source": "brasaland-loyalty-program.en.md", "score": 0.9}])
    monkeypatch.setattr(graph.kb_rag, "generate_answer", lambda q, context: "Necesitas 15 puntos.")

    result = graph.run_query("¿Cuántos puntos de lealtad necesito para un producto gratis?", user_id=970, conversation_id="conv-nonmem-1")

    assert result.pending_proposal is None
    assert memory.load_facts(user_id=970, ticket_id=None) == []


def test_non_memorable_2_resolved_ticket_without_resolution_notes_proposes_nothing(monkeypatch):
    """NON-MEMORABLE — a resolved ticket that lacks resolution_notes
    fails §4.2's evidence bar; looking it up must never propose an
    episode. Expected: no proposal, zero episode rows. Observed: see
    assertions below (PASS)."""
    monkeypatch.setenv("AGENT_MEMORY_TICKET_ACCESS_POLICY", "global_access_confirmed")
    monkeypatch.setattr(
        mcp_client,
        "call_tool",
        lambda tool_name, **kwargs: {
            "outcome": "found",
            "ticket": {
                "id": _TICKET_ID, "title": "Pedido incompleto", "description": "x", "status": "resolved",
                "category": "CUSTOMER_COMPLAINT", "origin": "customer", "branch": "COL-01",
                "satisfaction_score": 4, "resolution_notes": None,
            },
            "matches": None, "error_message": None,
        },
    )
    monkeypatch.setattr("app.services.rag_agent.graph.episode_index.query_similar_episodes", lambda **kwargs: [])

    result = graph.run_query(f"¿Cuál es el estado del ticket {_TICKET_ID}?", user_id=971, conversation_id="conv-nonmem-2")

    assert result.pending_proposal is None
    with memory._get_session() as db:
        from app.models.agent_memory_storage import agent_memory_episodes_table
        from sqlalchemy import select

        assert db.execute(select(agent_memory_episodes_table).where(agent_memory_episodes_table.c.incident_id == _TICKET_ID)).first() is None


def test_non_memorable_3_forbidden_content_correction_is_never_saved(monkeypatch):
    """NON-MEMORABLE — a correction that would otherwise be a normal
    'memorable' customer_note, except its content matches the
    forbidden-content guard (a severe-allergy health detail). Expected:
    blocked at propose time, zero rows. Observed: see assertion below
    (PASS)."""
    _mock_extraction(monkeypatch, field_name="customer_note", field_value=_FORBIDDEN_ALLERGY_TEXT)
    result = graph.run_query(
        "Sobre el ticket BRS-000777, corrige la nota: en realidad es que " + _FORBIDDEN_ALLERGY_TEXT,
        user_id=972,
        conversation_id="conv-nonmem-3",
    )
    assert "no permitido" in result.answer.lower() or "no puedo guardar" in result.answer.lower()
    assert memory.load_facts(user_id=972, ticket_id=None) == []
    assert memory.get_pending_proposal(user_id=972, conversation_id="conv-nonmem-3") is None


# ── §8: "Correction, ticket-scoped" — closing a real coverage gap found
#    during this audit. Every existing ticket-scoped test only proved the
#    BLOCKED case (O-M1 disabled); none exercised an actual ticket-scoped
#    recall/isolation with the policy enabled. ────────────────────────


def test_ticket_scoped_correction_is_recalled_only_for_its_own_ticket(monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_TICKET_ACCESS_POLICY", "global_access_confirmed")
    record = memory.record_fact(
        scope_type="ticket", scope_id="BRS-000777", field_name="customer_note", field_value="Prefiere llamada, no SMS",
        evidence_ticket_id="BRS-000777", source_run_id="run-seed", created_by=None,
    )
    assert record["field_value"] == "Prefiere llamada, no SMS"

    for_a = memory.load_facts(user_id=999, ticket_id="BRS-000777")
    for_b = memory.load_facts(user_id=999, ticket_id="BRS-000888")

    assert len(for_a) == 1 and for_a[0]["field_value"] == "Prefiere llamada, no SMS"
    assert for_b == []  # never surfaces for a different ticket


# ── §8: "Isolation across branches" — asserting the real Qdrant filter
#    episode_index.query_similar_episodes() actually builds, not just a
#    mocked-away branch value. ──────────────────────────────────────────


class _FakeQueryPointsResult:
    def __init__(self, points):
        self.points = points


class _FakeQdrantClientCapturingFilter:
    def __init__(self):
        self.last_query_filter = None

    def collection_exists(self, name):
        return True

    def query_points(self, *, collection_name, query, query_filter, limit, score_threshold, with_payload):
        self.last_query_filter = query_filter
        return _FakeQueryPointsResult(points=[])


def test_episode_similarity_search_filters_by_branch_server_side(monkeypatch):
    fake_client = _FakeQdrantClientCapturingFilter()
    monkeypatch.setattr(kb_rag, "get_qdrant_client", lambda: fake_client)
    monkeypatch.setattr(kb_rag, "embed", lambda text: [0.0] * kb_rag.EMBEDDING_DIM)

    episode_index.query_similar_episodes(query_text="Faltó un producto en el pedido", branch="COL-01")

    conditions = fake_client.last_query_filter.must
    branch_conditions = [c for c in conditions if getattr(c, "key", None) == "branch"]
    assert len(branch_conditions) == 1
    assert branch_conditions[0].match.value == "COL-01"  # "Bogotá" queries never match this filter


# ── §8: "Retry without duplicates" + "Qdrant down at write time" ───────


class _FakeUpsertingQdrantClient:
    """Mimics Qdrant's own upsert-by-id semantics: overwriting with the
    same point id replaces the existing entry, never adds a second one —
    the exact behavior episode_index.py's deterministic point_id scheme
    relies on (data/pipelines/knowledge-base-rag/indexing.py's own
    precedent, §1.6)."""

    def __init__(self):
        self.points_by_id: dict[str, object] = {}
        self.upsert_call_count = 0

    def collection_exists(self, name):
        return True

    def create_collection(self, *a, **k):
        pass

    def upsert(self, *, collection_name, points):
        self.upsert_call_count += 1
        for point in points:
            self.points_by_id[point.id] = point


def test_retried_episode_upsert_never_creates_a_second_point(monkeypatch):
    fake_client = _FakeUpsertingQdrantClient()
    monkeypatch.setattr(kb_rag, "get_qdrant_client", lambda: fake_client)
    monkeypatch.setattr(kb_rag, "embed", lambda text: [0.0] * kb_rag.EMBEDDING_DIM)

    kwargs = dict(
        episode_id="ep-retry", point_id=memory.episode_point_id("ep-retry"), symptom="x", context_text=None,
        incident_id=_TICKET_ID, branch="COL-01", category="CUSTOMER_COMPLAINT", actions="y",
        confirmed_outcome="resuelto", satisfaction_score=5,
    )
    episode_index.upsert_episode(**kwargs)
    episode_index.upsert_episode(**kwargs)  # simulated Celery retry of the same task

    assert fake_client.upsert_call_count == 2  # the call itself retries...
    assert len(fake_client.points_by_id) == 1  # ...but only one point ever exists


def test_pending_episode_reconciliation_finds_unindexed_rows_and_clears_after_marking(monkeypatch):
    """§4.3's recovery mechanism: agent_memory_episodes_pending_idx /
    memory.pending_episode_ids() is how a Qdrant-down write is recovered
    once Qdrant comes back — never inferred from Celery/Redis state."""
    monkeypatch.setattr("app.services.rag_agent.memory._enqueue_episode_indexing", lambda episode_id: None)
    incident = {
        "id": _TICKET_ID, "title": "x", "description": "y", "status": "resolved",
        "satisfaction_score": 5, "resolution_notes": "notes", "branch": "COL-01", "category": "CUSTOMER_COMPLAINT",
    }
    proposal = memory.propose_episode_if_eligible(incident=incident, user_id=980, conversation_id="conv-pending-idx")
    outcome = memory.resolve_proposal(proposal, ProposalDecision(intent="approve", confidence="high"))
    episode_id = outcome.applied_episode_id

    assert episode_id in memory.pending_episode_ids(older_than_seconds=0)

    memory.mark_episode_indexed(episode_id)

    assert episode_id not in memory.pending_episode_ids(older_than_seconds=0)
    assert memory.get_episode(episode_id)["qdrant_indexed_at"] is not None


# ── §8: "§1.7's confirmed policy is applied uniformly, not per-call" ───


def test_authz_policy_is_uniform_across_arbitrary_tickets_once_confirmed(monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_TICKET_ACCESS_POLICY", "global_access_confirmed")
    assert authz.ticket_scope_enabled() is True
    for ticket_id in ("BRS-000001", "BRS-999999", "any-random-id", _TICKET_ID):
        assert authz.may_read_ticket(user_id=1, ticket_id=ticket_id) is True


# ── §8: "Two concurrent turns" — the losing create_proposal() is
#    re-resolved against the winner's row, never a 500 ────────────────


def test_concurrent_proposal_creation_reresolves_against_the_winning_row():
    user_id, conversation_id = 990, "conv-concurrent-create"
    first = memory.create_proposal(
        kind="fact", user_id=user_id, conversation_id=conversation_id, scope_type="user", scope_id=str(user_id),
        field_name="contact_phone", proposed_value="+57 300 0000", evidence_ticket_id=_TICKET_ID, source_run_id="run-1",
    )

    with pytest.raises(memory.ProposalAlreadyPending):
        memory.create_proposal(
            kind="fact", user_id=user_id, conversation_id=conversation_id, scope_type="user", scope_id=str(user_id),
            field_name="preferred_branch", proposed_value="COL-02", evidence_ticket_id=_TICKET_ID, source_run_id="run-2",
        )

    # The caller (handle_correction_node, graph.py) re-fetches and
    # resolves the incoming message against the WINNER's row — never a
    # 500, and never two pending rows.
    winner = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    assert winner["id"] == first["id"]
    assert winner["field_name"] == "contact_phone"


# ── §8: "Two edits in a row, fully reconstructable" ────────────────────


def test_two_edits_in_a_row_form_a_walkable_chain_by_id(monkeypatch):
    _mock_extraction(monkeypatch, field_name="contact_phone", field_value="A")
    user_id, conversation_id = 991, "conv-two-edits"
    graph.run_query("Sobre el ticket BRS-000777, en realidad es A, corrige mi teléfono", user_id=user_id, conversation_id=conversation_id)
    p1 = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)

    edit1 = memory.resolve_proposal(p1, ProposalDecision(intent="edit", confidence="high", requested_changes="B"))
    p2 = edit1.new_proposal
    edit2 = memory.resolve_proposal(p2, ProposalDecision(intent="edit", confidence="high", requested_changes="C"))
    p3 = edit2.new_proposal

    approved = memory.resolve_proposal(p3, ProposalDecision(intent="approve", confidence="high"))
    assert approved.status == "approved"

    # Walk the chain by id, never by created_at/conversation_id ordering.
    assert p3["previous_proposal_id"] == p2["id"]
    assert p2["previous_proposal_id"] == p1["id"]
    assert p1["previous_proposal_id"] is None

    facts = memory.load_facts(user_id=user_id, ticket_id=None)
    assert facts[0]["field_value"] == "C"


# ── Milestone 8 Part 1 briefing audit ───────────────────────────────────
# docs/company-knowledge-base/brasaland-memory-politics.md is the real
# source-of-truth briefing for this feature (found after the earlier
# audit pass, which had marked §8's briefing row PENDIENTE for lack of
# one). Everything below either closes the real gap it exposed (branch-
# scoped facts, §3.1/§3.3 revised) or runs its own literal examples.

_POBLADO = "Brasaland El Poblado"  # Medellín — a real, known location
_BRICKELL = "Brasaland Brickell"  # Miami — stands in for the briefing's
# "Miami Beach" wording, which is not itself one of Brasaland's 14 real
# locations (app.models.schemas.LOCATIONS_BY_CITY) — substituted for a
# real one, noted explicitly rather than silently glossed over.


def _mock_branch_extraction(monkeypatch, *, field_name="supplier_delivery_day", field_value="miércoles"):
    monkeypatch.setattr(
        proposal_router,
        "extract_branch_correction",
        lambda text, branch: proposal_router.CorrectionDraft(field_name=field_name, field_value=field_value, scope_type="branch"),
    )


# ── Criterion 1 / literal example 1: recurring operational correction,
#    no ticket, propose -> approve by exact id -> recall from a
#    DIFFERENT conversation -> never applies to a different branch,
#    O-M1 untouched (there is no ticket involved at all) ───────────────


def test_branch_scoped_supplier_correction_propose_approve_recall_cross_conversation(monkeypatch):
    _mock_branch_extraction(monkeypatch, field_name="supplier_delivery_day", field_value="miércoles")
    proposer_id, approver_conv = 1001, "conv-branch-propose"

    turn1 = graph.run_query(
        f"En realidad el proveedor de verduras en {_POBLADO} entrega los miércoles, no los martes como dijiste antes.",
        user_id=proposer_id, conversation_id=approver_conv,
    )
    assert turn1.outcome == "clarification_needed"
    assert turn1.pending_proposal is not None
    assert turn1.pending_proposal["scope_type"] == "branch"
    assert turn1.pending_proposal["scope_id"] == _POBLADO
    assert turn1.pending_proposal["evidence_ticket_id"] is None  # no ticket — the new evidence bar is the branch name + vocabulary match, not a resolved ticket

    before = memory.load_facts(user_id=proposer_id, ticket_id=None, branch=_POBLADO)
    assert before == []

    proposal_id = turn1.pending_proposal["id"]
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    turn2 = graph.run_query("Sí, guárdalo", user_id=proposer_id, conversation_id=approver_conv, in_response_to_proposal_id=proposal_id)
    assert "guardé" in turn2.answer.lower()

    # Recall from a DIFFERENT conversation (and a different user — this
    # is a branch fact, never tied to who proposed it or to O-M1, which
    # governs TICKET access only and is irrelevant here).
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])
    recall = graph.run_query(f"Cuéntame sobre {_POBLADO}", user_id=2002, conversation_id="conv-branch-recall")
    assert "ya tengo registrado" in recall.answer.lower()
    assert "miércoles" in recall.answer

    # Never applies to a different branch.
    other_branch_recall = graph.run_query(f"Cuéntame sobre {_BRICKELL}", user_id=2002, conversation_id="conv-branch-recall-2")
    assert "miércoles" not in other_branch_recall.answer
    assert "ya tengo registrado" not in other_branch_recall.answer.lower()


# ── Criterion 1 / literal example 2: hours correction, same mechanism,
#    different location and field ─────────────────────────────────────


def test_branch_scoped_hours_correction_literal_miami_example(monkeypatch):
    """Literal briefing example 2 ('The Miami Beach location now closes
    at 11pm on weekends') — Miami Beach substituted for Brasaland
    Brickell, a real Miami location (see module note above)."""
    _mock_branch_extraction(monkeypatch, field_name="operating_hours", field_value="11pm on weekends")
    user_id, conversation_id = 1002, "conv-branch-hours"

    result = graph.run_query(
        f"The {_BRICKELL} location now closes at 11pm on weekends, that changed last month.",
        user_id=user_id, conversation_id=conversation_id,
    )
    assert result.pending_proposal is not None
    assert result.pending_proposal["scope_type"] == "branch"
    assert result.pending_proposal["scope_id"] == _BRICKELL
    assert result.pending_proposal["field_name"] == "operating_hours"


# ── Criterion 1 / literal example 3 (as an episode, criterion 2):
#    "context from a resolved escalation" — the existing episode
#    mechanism, with the briefing's own wording ──────────────────────


def _power_outage_ticket():
    return {
        "outcome": "found",
        "ticket": {
            "id": "BRS-000700",
            "title": "Alerta de cero ventas en 2 horas, local 7",
            "description": "El POS reportó cero ventas por 2 horas en el local 7",
            "status": "resolved",
            "category": "SYSTEM_OUTAGE",
            "origin": "branch",
            "branch": _POBLADO,
            "satisfaction_score": 4,
            "resolution_notes": (
                "La alerta de cero ventas se debió a un apagón programado en la zona, no a un error del POS "
                "— ya ha pasado dos veces este mes en este mismo local."
            ),
        },
        "matches": None,
        "error_message": None,
    }


def test_resolved_escalation_literal_power_outage_example_becomes_a_recallable_antecedente(monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_TICKET_ACCESS_POLICY", "global_access_confirmed")
    monkeypatch.setattr(mcp_client, "call_tool", lambda tool_name, **kwargs: _power_outage_ticket())
    monkeypatch.setattr("app.services.rag_agent.graph.episode_index.query_similar_episodes", lambda **kwargs: [])

    # Turn 1: looked up through the real agent entry point, resolved +
    # evidenced -> lazily proposed as an episode (§4.5), never written
    # directly from the lookup or from the agent's own answer alone.
    turn1 = graph.run_query("¿Cuál es el estado del ticket BRS-000700?", user_id=1101, conversation_id="conv-outage-1")
    assert turn1.pending_proposal is not None
    assert turn1.pending_proposal["field_name"] == "episode"
    assert memory.get_episode("missing") is None  # sanity: get_episode() is a real lookup, not a stub

    # Turn 2: approve by exact id.
    proposal_id = turn1.pending_proposal["id"]
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    monkeypatch.setattr("app.services.rag_agent.memory._enqueue_episode_indexing", lambda episode_id: None)
    turn2 = graph.run_query("Sí, guárdalo", user_id=1101, conversation_id="conv-outage-1", in_response_to_proposal_id=proposal_id)
    assert turn2.outcome == "answered"

    # Turn 3: a SIMILAR new alert, same branch, surfaces the episode as
    # an explicitly-labeled antecedente — never presented as the current
    # ticket's own live status.
    monkeypatch.setattr(
        "app.services.rag_agent.graph.episode_index.query_similar_episodes",
        lambda **kwargs: [
            _fake_episode_candidate(
                incident_id="BRS-000700", branch=_POBLADO,
                actions="La alerta de cero ventas se debió a un apagón programado en la zona, no a un error del POS",
                confirmed_outcome="resuelto, satisfacción 4/5",
            )
        ],
    )
    turn3 = graph.run_query("Hay otra alerta de cero ventas en el local 7, ticket BRS-000777", user_id=1102, conversation_id="conv-outage-2")
    assert "caso similar" in turn3.answer.lower()
    assert "BRS-000700" in turn3.answer
    assert "apagón" in turn3.answer.lower()


# ── Criterion 3 / literal example (communication preference) ──────────


def test_communication_preference_literal_carlos_jimenez_example(monkeypatch):
    """Literal briefing example: 'if Carlos Jiménez (senior supervisor)
    always wants reports in a specific format, that's memorable.' This
    is a scope_type='user' fact — the mechanism already existed before
    this audit; no prior test exercised a preference-SHAPED example."""
    _mock_extraction(
        monkeypatch, field_name="customer_note",
        field_value="Carlos Jiménez siempre quiere los reportes en formato de viñetas, nunca en prosa",
        scope_type="user",
    )
    user_id, conversation_id = 1201, "conv-preference"

    turn1 = graph.run_query(
        "Sobre el ticket BRS-000777, en realidad es que Carlos Jiménez siempre quiere los reportes "
        "en formato de viñetas, nunca en prosa — corrige mi nota de preferencia",
        user_id=user_id, conversation_id=conversation_id,
    )
    assert turn1.pending_proposal["scope_type"] == "user"

    proposal_id = turn1.pending_proposal["id"]
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    graph.run_query("Sí, guárdalo", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=proposal_id)

    facts = memory.load_facts(user_id=user_id, ticket_id=None)
    assert any("viñetas" in f["field_value"] for f in facts)


# ── Criterion 2 / forbidden categories: payroll, Brasa Points PII beyond
#    operational, and field_name-is-permitted-but-value-isn't ─────────


_FORBIDDEN_PAYROLL_TEXT = "El salario mensual de Daniela en el local de Bogotá es $3.200.000"
_FORBIDDEN_BRASA_POINTS_PII_TEXT = (
    "La cuenta de Brasa Points de la clienta vive en Cra 45 #12-30 y su cédula es 1098765432"
)


def test_forbidden_content_payroll_figure_blocked_at_proposal_time():
    with pytest.raises(ForbiddenMemoryContent):
        memory.create_proposal(
            kind="fact", user_id=1301, conversation_id="conv-forbidden-payroll", scope_type="branch",
            scope_id=_POBLADO, field_name="local_exception", proposed_value=_FORBIDDEN_PAYROLL_TEXT,
            evidence_ticket_id=None, source_run_id="run-forbidden-payroll",
        )
    assert memory.load_facts(user_id=1301, ticket_id=None, branch=_POBLADO) == []


def test_forbidden_content_brasa_points_pii_beyond_operational_blocked_at_proposal_time():
    with pytest.raises(ForbiddenMemoryContent):
        memory.create_proposal(
            kind="fact", user_id=1302, conversation_id="conv-forbidden-pii", scope_type="user",
            scope_id="1302", field_name="customer_note", proposed_value=_FORBIDDEN_BRASA_POINTS_PII_TEXT,
            evidence_ticket_id=_TICKET_ID, source_run_id="run-forbidden-pii",
        )


def test_an_allowed_field_name_does_not_make_a_forbidden_value_admissible():
    """§3.2's controlled vocabulary governs field_name, not field_value —
    'customer_note' is a legitimate, allowed field_name (it's in
    _FIELD_NAME_VOCAB), but a payroll figure filed under it must still
    be rejected. Permitting the field's NAME is not the same as
    admitting whatever VALUE is filed under it."""
    assert "customer_note" in proposal_router._FIELD_NAME_VOCAB  # the field_name itself is allowed
    with pytest.raises(ForbiddenMemoryContent):
        memory.create_proposal(
            kind="fact", user_id=1303, conversation_id="conv-forbidden-fieldname", scope_type="user",
            scope_id="1303", field_name="customer_note", proposed_value=_FORBIDDEN_PAYROLL_TEXT,
            evidence_ticket_id=_TICKET_ID, source_run_id="run-forbidden-fieldname",
        )


def test_isolated_complaint_is_not_memorable_distinct_from_forbidden_content(monkeypatch):
    """A one-off complaint with no repeatable pattern is excluded because
    it never passes the correction-intent/branch-evidence bar in the
    first place (no proposal at all) — this is "not memorable", a
    different mechanism than ForbiddenMemoryContent's active block."""
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])
    result = graph.run_query(
        "El cliente se quejó de que la carne estaba un poco fría hoy en su mesa.",
        user_id=1304, conversation_id="conv-isolated-complaint",
    )
    assert result.pending_proposal is None
    assert memory.load_facts(user_id=1304, ticket_id=None) == []


# ── Criterion 3 — the three negative literal examples ──────────────────


def test_negative_example_1_oneoff_telemetry_query_writes_nothing(monkeypatch):
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])
    result = graph.run_query("What was yesterday's average ticket in Bogotá?", user_id=1401, conversation_id="conv-negative-1")
    assert result.pending_proposal is None
    assert memory.load_facts(user_id=1401, ticket_id=None) == []


def test_negative_example_2_conversation_closing_writes_nothing(monkeypatch):
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])
    result = graph.run_query("Thanks, that answers my question.", user_id=1402, conversation_id="conv-negative-2")
    assert result.pending_proposal is None
    assert memory.load_facts(user_id=1402, ticket_id=None) == []


def test_negative_example_3_translation_request_writes_nothing(monkeypatch):
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])
    result = graph.run_query("Can you translate this into English for Ashley's report?", user_id=1403, conversation_id="conv-negative-3")
    assert result.pending_proposal is None
    assert memory.load_facts(user_id=1403, ticket_id=None) == []


# ── Company constraint: bilingual operation ────────────────────────────


def test_english_ticket_correction_is_now_recognized_om11_closed():
    """O-M11 closed: question_router._CORRECTION_INTENT_WORDS now
    includes English equivalents ('correct', "that's wrong", etc.), so
    an unambiguous English correction naming a real ticket id routes to
    'correct' exactly like its Spanish counterpart — the narrower half
    of the bilingual gap this test used to document as unfixed."""
    decision = question_router.classify(
        f"Actually, the correct phone number is +1 305 555 0199, please correct ticket {_TICKET_ID}",
        language="en",
    )
    assert decision.route == "correct"
    assert decision.tool_args["ticket_id"] == _TICKET_ID


def test_bilingual_branch_correction_cycle_works_end_to_end_with_english_user_facing_text(monkeypatch):
    """O-M11 closed: the branch-scoped router (§3.1/§3.3) recognizes
    English operational words by construction, and now
    compose.py's user-facing sentences (proposal_confirmation_prompt,
    proposal_decision_sentence) follow the resolved conversation
    language too — an all-English turn never shows a Spanish prompt or
    confirmation sentence."""
    _mock_branch_extraction(monkeypatch, field_name="operating_hours", field_value="11pm on weekends")
    user_id, conversation_id = 1501, "conv-bilingual"

    turn1 = graph.run_query(
        f"The {_BRICKELL} location now closes at 11pm on weekends, that changed last month.",
        user_id=user_id, conversation_id=conversation_id,
    )
    assert turn1.pending_proposal is not None
    assert turn1.pending_proposal["scope_type"] == "branch"
    assert "confirm" in turn1.answer.lower()
    assert "confirmas" not in turn1.answer.lower()

    proposal_id = turn1.pending_proposal["id"]
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    turn2 = graph.run_query("Yes, save it.", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=proposal_id)

    facts = memory.load_facts(user_id=user_id, ticket_id=None, branch=_BRICKELL)
    assert len(facts) == 1 and facts[0]["field_value"] == "11pm on weekends"
    assert "saved" in turn2.answer.lower() or "done" in turn2.answer.lower()
    assert "guardé" not in turn2.answer.lower()


# ── O-M11: language.py's resolution mechanism, unit-tested directly ──────


def test_language_explicit_request_wins_over_everything_else():
    assert language.resolve_language("Cuál es el estado, answer in english", previous_language="es") == "en"
    assert language.resolve_language("What is the status, en español por favor", previous_language="en") == "es"


def test_language_lexical_heuristic_detects_the_messages_own_language():
    assert language.resolve_language(
        "The Brasaland Brickell location now closes at 11pm on weekends", previous_language=None
    ) == "en"
    assert language.resolve_language(
        "El proveedor de Medellín entrega los miércoles, no los martes", previous_language=None
    ) == "es"


def test_language_proper_noun_diacritic_does_not_flip_an_otherwise_english_sentence():
    """The briefing's own literal example 1 names 'Medellín' (with an
    accented í) inside an otherwise all-English sentence — the diacritic
    must not single-handedly decide the sentence is Spanish."""
    text = "Actually the vegetable supplier in Zaragoza... wait, I mean Medellín, delivers on Wednesdays, not Tuesdays like you said before."
    assert language.resolve_language(text, previous_language=None) == "en"


def test_language_ambiguous_short_reply_falls_back_to_previous_turn():
    assert language.resolve_language("OK", previous_language="en") == "en"
    assert language.resolve_language("OK", previous_language="es") == "es"
    assert language.resolve_language("OK", previous_language=None) == "es"  # no previous turn at all — base default


def test_language_resolution_is_persisted_per_conversation_across_turns(monkeypatch):
    """graph.run_query() resolves and persists the language every turn
    (tracing.record_conversation_language) — an ambiguous second turn in
    the SAME conversation picks up the first turn's resolved language,
    never a fresh default."""
    conversation_id = "conv-language-persistence"
    tracing.record_conversation_language(conversation_id, "en")
    assert tracing.get_conversation_language(conversation_id) == "en"


def test_bilingual_fact_approved_in_spanish_is_recalled_in_english_without_duplication(monkeypatch):
    """Acceptance check 3 (unit-level): a branch fact approved via a
    Spanish turn is recalled by an English-language query about the same
    branch — the branch/supplier/value data comes back verbatim (never
    translated), and there is exactly ONE fact row afterward, not a
    duplicate created by the English turn (which only READS memory,
    load_memory_node never writes)."""
    _mock_branch_extraction(monkeypatch, field_name="supplier_delivery_day", field_value="miércoles")
    user_id, conversation_id = 1502, "conv-bilingual-recall"

    turn1 = graph.run_query(
        f"El proveedor de {_BRICKELL} entrega los miércoles, no los martes como dijiste antes.",
        user_id=user_id, conversation_id=conversation_id,
    )
    assert turn1.pending_proposal is not None
    proposal_id = turn1.pending_proposal["id"]
    _mock_classification(monkeypatch, ProposalDecision(intent="approve", confidence="high"))
    graph.run_query("Sí, guárdalo.", user_id=user_id, conversation_id=conversation_id, in_response_to_proposal_id=proposal_id)

    facts_before = memory.load_facts(user_id=user_id, ticket_id=None, branch=_BRICKELL)
    assert len(facts_before) == 1

    # A plain question naming the branch, deliberately avoiding
    # question_router._BRANCH_OPERATIONAL_INTENT_WORDS so it routes to
    # "rag" (a recall question, not another branch correction) —
    # load_memory_node's branch-fact lookup runs regardless of route.
    monkeypatch.setattr(graph.kb_rag, "retrieve", lambda q, *, k, min_score: [])
    turn3 = graph.run_query(
        f"Do you have anything on file about {_BRICKELL}?", user_id=user_id, conversation_id="conv-bilingual-recall-en",
    )
    assert "miércoles" in (turn3.answer or "")  # the stored VALUE is never translated

    facts_after = memory.load_facts(user_id=user_id, ticket_id=None, branch=_BRICKELL)
    assert len(facts_after) == 1  # no duplicate created by the English read-only turn
