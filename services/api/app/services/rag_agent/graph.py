"""The LangGraph agent itself: state, nodes, conditional routing.

Milestone 8 Part 2 (docs/brasaland-BRIEFING.es.md) added two nodes not
shown in the diagram below (unchanged from before that pass): a new
`guardrail_input` node runs between `resolve_pending_proposal` and
`classify_route` (guardrails.py:classify_input — in-domain/casual/
personal-task/instruction-override; only a non-"brasaland_operation"
decision ends the turn), and `run_query()` itself now calls
`guardrails.validate_output()` on the fully-assembled answer right
before returning it, regardless of which path below produced it.

    validate_question
        -> [blank/whitespace-only]           -> END (outcome="validation_error")
        -> [valid question]                  -> classify_route

    classify_route (app/services/rag_agent/question_router.py — deterministic,
                     not an LLM call; see that module's docstring for why)
        -> [route="clarify"]  -> END (outcome="clarification_needed")
        -> [route="rag"]      -> retrieve
        -> [route="tool"]     -> query_tool
        -> [route="both"]     -> query_tool

    query_tool (calls mcp_client.call_tool() against the remote
                incidents-inventory-mcp server — exactly once, never
                raises; always an explicit tool outcome, see mcp_client.py)
        -> [route="tool"]  -> compose_tool_answer -> END
        -> [route="both"]  -> retrieve

    retrieve (calls kb_rag.retrieve() — exactly once per run, regardless of route)
        -> [route="both"]                              -> compose_mixed_answer -> END
        -> [route="rag", context above threshold]      -> generate -> END
        -> [route="rag", no context above threshold]   -> no_info -> END

A retrieval or generation infrastructure failure (Qdrant unreachable, the
embedding/generation gateway down or returning garbage) is never turned
into the no-info/partial answer for the "rag"/"both" routes — `retrieve_node`/
`generate_node`/`compose_mixed_answer_node` let
`kb_rag.RetrievalServiceError`/`GenerationServiceError` propagate out of
`run_query()` as real exceptions, after recording them in the trace
(unchanged from before this task — see this package's README's "Mixing
sources" section for why a *tool* failure, unlike a RAG infra failure, is
instead captured as an explicit, non-raising `ToolOutcome`).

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

from app.services.rag_agent import authz, compose, episode_index, guardrails, kb_rag, language as language_mod, mcp_client, memory, proposal_router, question_router, tracing
from app.services.rag_agent.checkpointing import get_checkpointer
from app.services.rag_agent.memory import ForbiddenMemoryContent, ProposalAlreadyPending
from app.services.rag_agent.state import AgentState
from app.services.rag_agent.tools.incident_ticket import TicketQueryArgs
from app.services.rag_agent.tools.inventory import InventoryQueryArgs, filter_products

_lock = threading.Lock()
_compiled: CompiledStateGraph | None = None


def _run_id(config: RunnableConfig) -> str:
    return config["configurable"]["thread_id"]


def _identity(config: RunnableConfig) -> tuple[int, str]:
    configurable = config["configurable"]
    return configurable["user_id"], configurable["conversation_id"]


def _proposal_summary(proposal: dict) -> dict:
    return {
        "id": proposal["id"],
        "field_name": proposal["field_name"],
        "proposed_value": proposal["proposed_value"],
    }


def validate_question_node(state: AgentState, config: RunnableConfig) -> dict:
    """O-M11 — this is also where the turn's language is resolved, once,
    before any user-facing text gets composed anywhere downstream
    (resolve_pending_proposal_node runs immediately after this one and
    already needs it for a stale-proposal message)."""
    run_id = _run_id(config)
    started_at = tracing.now()
    question = state.get("question", "")
    is_blank = not isinstance(question, str) or not question.strip()
    output: dict = (
        {"validation_error": "Question must not be empty.", "outcome": "validation_error"}
        if is_blank
        else {"validation_error": None}
    )
    if not is_blank:
        _user_id, conversation_id = _identity(config)
        previous_language = tracing.get_conversation_language(conversation_id)
        resolved_language = language_mod.resolve_language(question, previous_language=previous_language)
        tracing.record_conversation_language(conversation_id, resolved_language)
        output["language"] = resolved_language
    tracing.record_node(run_id, "validate_question", started_at=started_at, output=output)
    return output


def _route_after_validation(state: AgentState, config: RunnableConfig) -> str:
    decision = END if state.get("validation_error") else "resolve_pending_proposal"
    tracing.record_routing(_run_id(config), "validate_question", str(decision))
    if decision == END:
        tracing.finish_run(_run_id(config), outcome="validation_error", final_answer=None)
    return decision


def resolve_pending_proposal_node(state: AgentState, config: RunnableConfig) -> dict:
    """docs/designs/agent-memory.md §3.6 — the first thing every
    authenticated turn does: evaluate the incoming message against
    whatever proposal is pending for this (user_id, conversation_id), if
    any. A missing pending proposal is a no-op passthrough — this never
    blocks the rest of the turn."""
    run_id = _run_id(config)
    started_at = tracing.now()
    user_id, conversation_id = _identity(config)
    pinned_id = state.get("in_response_to_proposal_id")
    lang = state.get("language", "es")

    pending = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
    if pending is None:
        tracing.record_node(run_id, "resolve_pending_proposal", started_at=started_at, output={})
        return {}

    if pinned_id is not None and pending["id"] != pinned_id:
        # §3.7's staleness check — runs BEFORE classification, for every
        # intent (approve/reject/edit/topic_change/ambiguous alike).
        answer = compose.proposal_decision_sentence("stale", pending["field_name"], pending["proposed_value"], language=lang)
        tracing.record_node(run_id, "resolve_pending_proposal", started_at=started_at, output={"status": "stale"})
        tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
        return {"answer": answer, "outcome": "clarification_needed", "pending_proposal": pending, "end_turn": True}

    decision = proposal_router.classify_against_pending(state["question"], pending)

    if decision.intent == "topic_change":
        # §3.6 (corrected) — a message that doesn't reference the
        # proposal at all leaves it COMPLETELY untouched: no write, no
        # status change, no resolve_proposal() call. The incoming
        # message IS the next real question.
        tracing.record_node(run_id, "resolve_pending_proposal", started_at=started_at, output={"intent": "topic_change", "status": "untouched"})
        return {"remaining_question": decision.additional_query or state["question"]}

    resolution = memory.resolve_proposal(pending, decision)

    tracing.record_node(
        run_id, "resolve_pending_proposal", started_at=started_at, output={"intent": decision.intent, "status": resolution.status}
    )

    if resolution.status == "stale":
        answer = compose.proposal_decision_sentence("stale", resolution.current_proposal["field_name"], resolution.current_proposal["proposed_value"], language=lang)
        tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
        return {"answer": answer, "outcome": "clarification_needed", "pending_proposal": resolution.current_proposal, "end_turn": True}

    if resolution.status == "edited_pending":
        new_proposal = resolution.new_proposal
        answer = compose.proposal_confirmation_prompt(new_proposal["field_name"], new_proposal["proposed_value"], language=lang)
        tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
        return {"answer": answer, "outcome": "clarification_needed", "pending_proposal": new_proposal, "end_turn": True}

    # approved / rejected / discarded
    proposal_message = compose.proposal_decision_sentence(resolution.status, pending["field_name"], pending["proposed_value"], language=lang)
    remaining_question = decision.additional_query
    if remaining_question:
        return {"proposal_message": proposal_message, "remaining_question": remaining_question}

    tracing.finish_run(run_id, outcome="answered", final_answer=proposal_message)
    return {"answer": proposal_message, "outcome": "answered", "end_turn": True}


def _route_after_resolve_proposal(state: AgentState, config: RunnableConfig) -> str:
    decision = END if state.get("end_turn") else "guardrail_input"
    tracing.record_routing(_run_id(config), "resolve_pending_proposal", str(decision))
    return decision


def guardrail_input_node(state: AgentState, config: RunnableConfig) -> dict:
    """Milestone 8 Part 2 (docs/brasaland-BRIEFING.es.md §2) — runs on
    whatever text is actually the NEXT question this turn
    (`remaining_question` when a memory decision already consumed part
    of the message, e.g. "Yes, save it. What's in stock?" — the
    guardrail only ever sees "What's in stock?", never the confirmation
    text, so a legitimate memory confirmation with a trailing question
    can never be mistaken for an off-domain request).

    `brasaland_operation` is a silent pass-through — nothing is logged
    for the normal case, only for an actual block/redirect (see
    tracing.record_guardrail_event's docstring on why no raw text is
    ever stored)."""
    run_id = _run_id(config)
    started_at = tracing.now()
    _user_id, conversation_id = _identity(config)
    lang = state.get("language", "es")
    text_to_check = state.get("remaining_question") or state["question"]

    decision = guardrails.classify_input(text_to_check, language=lang)
    output = {"category": decision.category}

    if decision.category == "brasaland_operation":
        tracing.record_node(run_id, "guardrail_input", started_at=started_at, output=output)
        return {}

    tracing.record_guardrail_event(
        session_id=conversation_id, guardrail="input_guardrail", decision=decision.category, guardrail_type=decision.guardrail_type
    )
    answer = compose.guardrail_redirect(decision.category, language=lang)
    tracing.record_node(run_id, "guardrail_input", started_at=started_at, output=output)
    tracing.finish_run(run_id, outcome="guardrail_blocked", final_answer=answer)
    return {"answer": answer, "outcome": "guardrail_blocked", "end_turn": True}


def _route_after_guardrail_input(state: AgentState, config: RunnableConfig) -> str:
    # `guardrail_input_node` already calls `tracing.finish_run` itself
    # when it blocks (same pattern as `resolve_pending_proposal_node`/
    # `_route_after_resolve_proposal` above) — this only records the edge.
    decision = END if state.get("end_turn") else "classify_route"
    tracing.record_routing(_run_id(config), "guardrail_input", str(decision))
    return decision


def classify_route_node(state: AgentState, config: RunnableConfig) -> dict:
    run_id = _run_id(config)
    started_at = tracing.now()
    text_to_classify = state.get("remaining_question") or state["question"]
    decision = question_router.classify(text_to_classify, language=state.get("language", "es"))

    output: dict = {"route": decision.route, "tool_name": decision.tool_name, "tool_args": decision.tool_args}
    if decision.route == "clarify":
        output["answer"] = decision.clarification
        output["outcome"] = "clarification_needed"
    tracing.record_node(run_id, "classify_route", started_at=started_at, output=output)
    return output


def _route_after_classification(state: AgentState, config: RunnableConfig) -> str:
    route = state["route"]
    decision = {
        "rag": "load_memory",
        "tool": "load_memory",
        "both": "load_memory",
        "clarify": END,
        "correct": "handle_correction",
    }[route]
    tracing.record_routing(_run_id(config), "classify_route", str(decision))
    if decision == END:
        tracing.finish_run(run_id=_run_id(config), outcome="clarification_needed", final_answer=state.get("answer"))
    return decision


def load_memory_node(state: AgentState, config: RunnableConfig) -> dict:
    """docs/designs/agent-memory.md §5.1 — runs for every route except
    `clarify`/`correct`. Never blocks the rest of the turn: an
    unauthorized or disabled ticket scope just means no ticket-scoped
    facts are returned, not an error."""
    run_id = _run_id(config)
    started_at = tracing.now()
    user_id, _conversation_id = _identity(config)
    tool_args = state.get("tool_args") or {}
    ticket_id = tool_args.get("ticket_id")

    ticket_authorized = authz.may_read_ticket(user_id, ticket_id) if ticket_id else None
    # §3.1/§3.3 (revised) — branch-scoped recall is NOT gated by O-M1
    # (there is no ticket to authorize access to): any question that
    # happens to name a real, known Brasaland location recalls that
    # branch's recurring-operational facts, same mechanism as ticket/user
    # facts, exact-match on scope_id so a Medellín correction never
    # surfaces for a Bogotá question.
    branch_hint = question_router.find_branch_mention(state["question"])
    facts = memory.load_facts(
        user_id=user_id, ticket_id=ticket_id if ticket_authorized else None, branch=branch_hint
    )

    tracing.record_node(run_id, "load_memory", started_at=started_at, output={"fact_count": len(facts)})
    return {"memory_facts": facts}


def _route_after_load_memory(state: AgentState, config: RunnableConfig) -> str:
    decision = "retrieve" if state["route"] == "rag" else "query_tool"
    tracing.record_routing(_run_id(config), "load_memory", decision)
    return decision


def handle_correction_node(state: AgentState, config: RunnableConfig) -> dict:
    """docs/designs/agent-memory.md §3.4 — a correction never writes
    `agent_memory_facts` directly. It must: (1) resolve against a real,
    successful `query_incident` call, (2) respect §1.7's authz gate for
    a ticket-scoped correction, then (3) create a *pending proposal*,
    never a fact.

    §3.1/§3.3 (revised, Milestone 8 Part 1 briefing audit) — a
    scope_type='branch' correction (tool_args carries `branch`, never
    `ticket_id`) takes a structurally different path: no ticket lookup,
    no §1.7/O-M1 authz check (there is no ticket to gate access to),
    `evidence_ticket_id=None`. Dispatched to `_handle_branch_correction`
    below."""
    run_id = _run_id(config)
    started_at = tracing.now()
    user_id, conversation_id = _identity(config)
    tool_args = state["tool_args"] or {}
    lang = state.get("language", "es")

    if "branch" in tool_args:
        return _handle_branch_correction(tool_args["branch"], tool_args["correction_text"], user_id, conversation_id, run_id, started_at, lang)

    ticket_id = tool_args["ticket_id"]
    correction_text = tool_args["correction_text"]

    try:
        ticket_result = mcp_client.call_tool("query_incident", ticket_id=ticket_id)
    except Exception:
        ticket_result = {"outcome": "error"}

    if ticket_result.get("outcome") != "found":
        answer = compose.ticket_not_found_for_correction(language=lang)
        tracing.record_node(run_id, "handle_correction", started_at=started_at, output={"outcome": "not_found"})
        tracing.finish_run(run_id, outcome="tool_not_found", final_answer=answer)
        return {"answer": answer, "outcome": "tool_not_found"}

    draft = proposal_router.extract_correction(correction_text)

    if draft.scope_type == "ticket" and not authz.may_read_ticket(user_id, ticket_id):
        answer = compose.ticket_scope_disabled(language=lang)
        tracing.record_node(run_id, "handle_correction", started_at=started_at, output={"outcome": "ticket_scope_disabled"})
        tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
        return {"answer": answer, "outcome": "clarification_needed"}

    scope_id = ticket_id if draft.scope_type == "ticket" else str(user_id)
    try:
        proposal = memory.create_proposal(
            kind="fact",
            user_id=user_id,
            conversation_id=conversation_id,
            scope_type=draft.scope_type,
            scope_id=scope_id,
            field_name=draft.field_name,
            proposed_value=draft.field_value,
            evidence_ticket_id=ticket_id,
            source_run_id=run_id,
        )
    except ForbiddenMemoryContent:
        answer = compose.forbidden_content(language=lang)
        tracing.record_node(run_id, "handle_correction", started_at=started_at, output={"outcome": "forbidden_content"})
        tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
        return {"answer": answer, "outcome": "clarification_needed"}
    except ProposalAlreadyPending:
        existing = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
        answer = compose.already_pending(existing["field_name"], existing["proposed_value"], language=lang)
        tracing.record_node(run_id, "handle_correction", started_at=started_at, output={"outcome": "already_pending"})
        tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
        return {"answer": answer, "outcome": "clarification_needed", "pending_proposal": existing}

    answer = compose.proposal_confirmation_prompt(proposal["field_name"], proposal["proposed_value"], language=lang)
    tracing.record_node(run_id, "handle_correction", started_at=started_at, output={"outcome": "proposed", "proposal_id": proposal["id"]})
    tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
    return {"answer": answer, "outcome": "clarification_needed", "pending_proposal": proposal}


def _handle_branch_correction(
    branch: str, correction_text: str, user_id: int, conversation_id: str, run_id: str, started_at, language: str = "es"
) -> dict:
    """§3.1/§3.3 (revised) — no ticket lookup, no O-M1 gate: `branch` is
    already a real, validated Brasaland location
    (question_router.find_branch_mention() only matches known
    locations), which is this scope type's own evidence bar in place of
    "a resolved ticket exists" (§3.4 point 1, which does not apply here)."""
    draft = proposal_router.extract_branch_correction(correction_text, branch)

    try:
        proposal = memory.create_proposal(
            kind="fact",
            user_id=user_id,
            conversation_id=conversation_id,
            scope_type="branch",
            scope_id=branch,
            field_name=draft.field_name,
            proposed_value=draft.field_value,
            evidence_ticket_id=None,
            source_run_id=run_id,
        )
    except ForbiddenMemoryContent:
        answer = compose.forbidden_content(language=language)
        tracing.record_node(run_id, "handle_correction", started_at=started_at, output={"outcome": "forbidden_content"})
        tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
        return {"answer": answer, "outcome": "clarification_needed"}
    except ProposalAlreadyPending:
        existing = memory.get_pending_proposal(user_id=user_id, conversation_id=conversation_id)
        answer = compose.already_pending(existing["field_name"], existing["proposed_value"], language=language)
        tracing.record_node(run_id, "handle_correction", started_at=started_at, output={"outcome": "already_pending"})
        tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
        return {"answer": answer, "outcome": "clarification_needed", "pending_proposal": existing}

    answer = compose.proposal_confirmation_prompt(proposal["field_name"], proposal["proposed_value"], language=language)
    tracing.record_node(run_id, "handle_correction", started_at=started_at, output={"outcome": "proposed", "proposal_id": proposal["id"]})
    tracing.finish_run(run_id, outcome="clarification_needed", final_answer=answer)
    return {"answer": answer, "outcome": "clarification_needed", "pending_proposal": proposal}


def query_tool_node(state: AgentState, config: RunnableConfig) -> dict:
    """Calls Incidents Manager / Inventory ONLY through mcp_client.py —
    the remote incidents-inventory-mcp server (docs/designs/
    mcp-server.md §4). There is no in-process fallback: a transport-level
    failure (the MCP server unreachable, a connection reset) is caught
    here and mapped to the same explicit, non-raising tool-outcome
    vocabulary the MCP server's own backend_client already uses for its
    own internal timeouts/errors — never propagated as a raw exception,
    and never allowed to leak connection/credential detail into the
    answer (see compose.py's fixed failure sentences).
    """
    run_id = _run_id(config)
    started_at = tracing.now()
    tool_name = state["tool_name"]
    raw_args = state["tool_args"] or {}
    episodes: list[dict] = []
    new_episode_proposal: dict | None = None
    proposal_message: str | None = None

    if tool_name == "incident_ticket":
        validated = TicketQueryArgs.model_validate(raw_args)
        try:
            tool_result = mcp_client.call_tool("query_incident", **validated.model_dump(exclude_none=True))
        except TimeoutError:
            tool_result = {"outcome": "timeout", "ticket": None, "matches": None, "error_message": "Ticket lookup timed out"}
        except Exception:
            tool_result = {
                "outcome": "error",
                "ticket": None,
                "matches": None,
                "error_message": "The ticket system could not be reached right now",
            }
        else:
            if tool_result.get("outcome") == "found":
                episodes = _antecedent_episodes(tool_result, config)
                new_episode_proposal = _propose_episode_if_looked_up_eligible(tool_result, config)
                if new_episode_proposal is not None:
                    proposal_message = compose.episode_proposal_prompt(
                        new_episode_proposal["evidence_ticket_id"], language=state.get("language", "es")
                    )
    else:
        validated = InventoryQueryArgs.model_validate(raw_args)
        try:
            catalog_result = mcp_client.call_tool("list_inventory_products")
        except TimeoutError:
            tool_result = {"outcome": "timeout", "product": None, "matches": None, "error_message": "Inventory lookup timed out"}
        except Exception:
            tool_result = {
                "outcome": "error",
                "product": None,
                "matches": None,
                "error_message": "The inventory system could not be reached right now",
            }
        else:
            if catalog_result["outcome"] == "found":
                # O-8: list_inventory_products returns the full,
                # unfiltered catalog (the real REST endpoint has no
                # query params) — the router's own filter criteria are
                # applied here, agent-side, before compose.py ever sees
                # a result. External MCP clients never see this filter.
                tool_result = filter_products(catalog_result["products"], validated)
            else:
                tool_result = {
                    "outcome": catalog_result["outcome"],
                    "product": None,
                    "matches": None,
                    "error_message": catalog_result.get("error_message"),
                }

    output = {
        "tool": tool_name,
        "args": raw_args,
        "outcome": tool_result["outcome"],
        "found": tool_result["outcome"] == "found",
    }
    tracing.record_node(run_id, "query_tool", started_at=started_at, output=output)
    result: dict = {"tool_result": tool_result, "memory_episodes": episodes}
    if new_episode_proposal is not None:
        result["pending_proposal"] = new_episode_proposal
        result["proposal_message"] = proposal_message
    return result


def _propose_episode_if_looked_up_eligible(ticket_tool_result: dict, config: RunnableConfig) -> dict | None:
    """docs/designs/agent-memory.md §4.5 — the lazy-lookup hook: a
    resolved, sufficiently-evidenced incident (§4.2's evidence bar) is
    proposed as an episode the moment it's looked up through the agent,
    never in bulk/unattended. Gated by the same §1.7 authz check as
    every other ticket-scoped memory write; `propose_episode_if_eligible`
    itself already no-ops (returns None) when ineligible, already
    covered, or a proposal is already pending — this call is purely
    best-effort and never blocks or changes the turn's own answer."""
    user_id, conversation_id = _identity(config)
    ticket = ticket_tool_result.get("ticket") or (ticket_tool_result.get("matches") or [None])[0]
    if ticket is None or not authz.may_read_ticket(user_id, ticket["id"]):
        return None
    try:
        return memory.propose_episode_if_eligible(incident=ticket, user_id=user_id, conversation_id=conversation_id)
    except ForbiddenMemoryContent:
        # Best-effort, same as every other no-op branch above — a
        # resolution_notes value containing forbidden content (§3.2's
        # controlled-vocabulary guard, memory.py) silently skips the
        # episode proposal rather than ever blocking the ticket answer.
        return None


def _antecedent_episodes(ticket_tool_result: dict, config: RunnableConfig) -> list[dict]:
    """docs/designs/agent-memory.md §5.2 — a sub-step inside
    `query_tool_node`, not a separate node. `branch` is a relevance
    pre-filter (never a security control, §5.2's own correction); the
    authz check runs per-candidate, against each hit's OWN
    `incident_id` — a branch match never implies the caller may see
    that specific past ticket under §1.7's confirmed policy."""
    user_id, _conversation_id = _identity(config)
    ticket = ticket_tool_result.get("ticket") or (ticket_tool_result.get("matches") or [None])[0]
    if ticket is None:
        return []
    query_text = f"{ticket['title']} — {ticket.get('description', '')}"
    candidates = episode_index.query_similar_episodes(query_text=query_text, branch=ticket.get("branch"))
    return [c for c in candidates if authz.may_read_ticket(user_id, c["incident_id"])]


def _route_after_tool(state: AgentState, config: RunnableConfig) -> str:
    decision = "retrieve" if state["route"] == "both" else "compose_tool_answer"
    tracing.record_routing(_run_id(config), "query_tool", decision)
    return decision


def compose_tool_answer_node(state: AgentState, config: RunnableConfig) -> dict:
    run_id = _run_id(config)
    started_at = tracing.now()
    answer, outcome = compose.compose_tool_only_answer(
        state["tool_name"], state["tool_result"], state.get("memory_episodes"), language=state.get("language", "es")
    )
    output = {"answer": answer, "outcome": outcome}
    tracing.record_node(run_id, "compose_tool_answer", started_at=started_at, output=output)
    tracing.finish_run(run_id, outcome=outcome, final_answer=answer)
    return output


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
    if state["route"] == "both":
        decision = "compose_mixed_answer"
    else:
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


def compose_mixed_answer_node(state: AgentState, config: RunnableConfig) -> dict:
    run_id = _run_id(config)
    started_at = tracing.now()
    try:
        answer, outcome = compose.compose_mixed_answer(
            state["question"],
            state["tool_name"],
            state["tool_result"],
            state.get("context") or [],
            state.get("memory_episodes"),
            language=state.get("language", "es"),
        )
    except kb_rag.GenerationServiceError as exc:
        tracing.record_node(run_id, "compose_mixed_answer", started_at=started_at, output={}, error=exc)
        tracing.finish_run(run_id, outcome=None, final_answer=None, error=exc)
        raise
    output = {"answer": answer, "outcome": outcome}
    tracing.record_node(run_id, "compose_mixed_answer", started_at=started_at, output=output)
    tracing.finish_run(run_id, outcome=outcome, final_answer=answer)
    return output


def build_graph() -> StateGraph:
    """Builds (but does not compile) the graph — exposed separately from
    `_compiled_graph()` so tests can validate structure (e.g. LangGraph's
    own compile-time checks for invalid node references or unreachable
    nodes) without going through the process-wide singleton.
    """
    graph = StateGraph(AgentState)
    graph.add_node("validate_question", validate_question_node)
    graph.add_node("resolve_pending_proposal", resolve_pending_proposal_node)
    graph.add_node("guardrail_input", guardrail_input_node)
    graph.add_node("classify_route", classify_route_node)
    graph.add_node("handle_correction", handle_correction_node)
    graph.add_node("load_memory", load_memory_node)
    graph.add_node("query_tool", query_tool_node)
    graph.add_node("compose_tool_answer", compose_tool_answer_node)
    graph.add_node("retrieve", retrieve_node)
    graph.add_node("generate", generate_node)
    graph.add_node("no_info", no_info_node)
    graph.add_node("compose_mixed_answer", compose_mixed_answer_node)

    graph.set_entry_point("validate_question")
    graph.add_conditional_edges(
        "validate_question", _route_after_validation, {END: END, "resolve_pending_proposal": "resolve_pending_proposal"}
    )
    graph.add_conditional_edges(
        "resolve_pending_proposal",
        _route_after_resolve_proposal,
        {END: END, "guardrail_input": "guardrail_input"},
    )
    graph.add_conditional_edges(
        "guardrail_input",
        _route_after_guardrail_input,
        {END: END, "classify_route": "classify_route"},
    )
    graph.add_conditional_edges(
        "classify_route",
        _route_after_classification,
        {END: END, "load_memory": "load_memory", "handle_correction": "handle_correction"},
    )
    graph.add_conditional_edges(
        "load_memory", _route_after_load_memory, {"retrieve": "retrieve", "query_tool": "query_tool"}
    )
    graph.add_conditional_edges(
        "query_tool", _route_after_tool, {"retrieve": "retrieve", "compose_tool_answer": "compose_tool_answer"}
    )
    graph.add_conditional_edges(
        "retrieve",
        _route_after_retrieval,
        {"generate": "generate", "no_info": "no_info", "compose_mixed_answer": "compose_mixed_answer"},
    )
    graph.add_edge("generate", END)
    graph.add_edge("no_info", END)
    graph.add_edge("compose_tool_answer", END)
    graph.add_edge("compose_mixed_answer", END)
    graph.add_edge("handle_correction", END)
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

    __slots__ = ("run_id", "answer", "outcome", "validation_error", "pending_proposal")

    def __init__(
        self,
        run_id: str,
        answer: str | None,
        outcome: str | None,
        validation_error: str | None,
        pending_proposal: dict | None = None,
    ):
        self.run_id = run_id
        self.answer = answer
        self.outcome = outcome
        self.validation_error = validation_error
        self.pending_proposal = pending_proposal


def run_query(
    question: str,
    *,
    user_id: int,
    conversation_id: str | None = None,
    in_response_to_proposal_id: str | None = None,
) -> AgentRunResult:
    """Compiles (once) and invokes the graph for one question. Raises
    `kb_rag.RetrievalServiceError`/`GenerationServiceError` straight
    through on a RAG infrastructure failure — the caller (the API
    router) decides how to turn that into an HTTP response; this
    function never swallows it into a misleading "no relevant
    information" result. A *tool* failure (timeout/error/not found/
    access denied) never raises — it is already captured as an explicit
    outcome by the time this function returns (see query_tool_node).

    `conversation_id` (docs/designs/agent-memory.md §3.5/§9.1, O-M8):
    when the caller supplies a real, stable one, it is used as-is. When
    omitted, this falls back to `str(user_id)` — valid ONLY for a
    single-conversation client; a client that supports multiple
    concurrent conversations per user must always send a real one (O-M8
    is a condition for GO, not a default this function silently
    chooses for the caller).
    """
    run_id = tracing.start_run(question)
    effective_conversation_id = conversation_id or str(user_id)
    graph = _compiled_graph()
    final_state = graph.invoke(
        {"question": question, "in_response_to_proposal_id": in_response_to_proposal_id},
        config={
            "configurable": {
                "thread_id": run_id,
                "user_id": user_id,
                "conversation_id": effective_conversation_id,
            }
        },
    )

    answer = final_state.get("answer")
    outcome = final_state.get("outcome")
    pending_proposal = final_state.get("pending_proposal")
    resolved_language = final_state.get("language", "es")
    prefixes = [
        p
        for p in (
            final_state.get("proposal_message"),
            compose.memory_facts_sentence(final_state.get("memory_facts") or [], language=resolved_language),
        )
        if p
    ]
    if prefixes and answer:
        answer = "\n\n".join([*prefixes, answer])
    elif prefixes:
        answer = "\n\n".join(prefixes)

    # Milestone 8 Part 2 (docs/brasaland-BRIEFING.es.md §3/§4) — the one
    # choke point every answer passes through right before leaving this
    # function, regardless of which route produced it: tool-only,
    # mixed, RAG-only, a guardrail redirect, or a memory
    # proposal/confirmation prefix already joined in above. A failure
    # here never raises and never echoes back what was wrong — see
    # compose.safe_fallback_response's docstring.
    if answer is not None:
        validation = guardrails.validate_output(answer)
        if not validation.ok:
            tracing.record_guardrail_event(
                session_id=effective_conversation_id,
                guardrail=f"output_validation:{validation.reason}",
                decision="blocked",
                guardrail_type=validation.guardrail_type,
            )
            answer = compose.safe_fallback_response(language=resolved_language)
            outcome = "guardrail_blocked"
            # A blocked answer is a fresh, generic fallback — it no
            # longer mentions any proposal, so the client must not be
            # told one is still pending from this response.
            pending_proposal = None
            tracing.finish_run(run_id, outcome=outcome, final_answer=answer)

    return AgentRunResult(
        run_id=run_id,
        answer=answer,
        outcome=outcome,
        validation_error=final_state.get("validation_error"),
        pending_proposal=pending_proposal,
    )
