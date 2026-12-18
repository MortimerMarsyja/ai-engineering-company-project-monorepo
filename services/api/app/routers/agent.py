"""POST /agent/query — the LangGraph RAG agent (app/services/rag_agent/)
built on top of the standalone knowledge-base-rag pipeline. Coexists with
that pipeline's own query() (not exposed over HTTP itself, only used
directly by data/pipelines/knowledge-base-rag's own callers/tests) —
this endpoint is the new, graph-routed entry point.

Kept thin on purpose: validate the transport-level input, invoke the
compiled graph, serialize its result. All retrieval/generation/routing
logic lives in app/services/rag_agent/graph.py.

GET /agent/traces/{run_id} is the HTTP-reachable way to inspect a run's
trace (see app/services/rag_agent/tracing.py's get_trace() docstring for
the direct Python alternative) — staff-only, since a trace includes the
retrieved knowledge-base chunks and the exact prompt context, which is
more internal detail than the plain answer.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from app.core.deps import require_any_user, require_staff
from app.models.schemas import (
    AgentQueryRequest,
    AgentQueryResponse,
    AgentTraceResponse,
    GuardrailStatsResponse,
    PendingProposalSummary,
)
from app.services.rag_agent import kb_rag, tracing
from app.services.rag_agent.graph import run_query

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["agent"])


@router.post("/query", response_model=AgentQueryResponse)
async def query_agent(
    payload: AgentQueryRequest, current_user: dict = Depends(require_any_user)
) -> AgentQueryResponse:
    if not payload.question or not payload.question.strip():
        raise HTTPException(status_code=400, detail="question must not be empty")

    try:
        # `run_query` does blocking network I/O (the embedding, Qdrant,
        # and generation calls the knowledge-base-rag pipeline makes with
        # plain `httpx.post`, not an async client) — running it directly
        # here would block this process's single asyncio event loop for
        # every concurrent request. `run_in_threadpool` is Starlette's
        # (and so FastAPI's) own supported pattern for exactly this: it
        # hands the call to a worker thread and awaits the result.
        result = await run_in_threadpool(
            run_query,
            payload.question,
            user_id=current_user["id"],
            conversation_id=payload.conversation_id,
            in_response_to_proposal_id=payload.in_response_to_proposal_id,
        )
    except (kb_rag.RetrievalServiceError, kb_rag.GenerationServiceError) as exc:
        # A real infrastructure failure (Qdrant/embedding/generation
        # gateway unreachable or broken) — never reported as "no relevant
        # information", and never the raw exception message to the
        # client (it could embed a gateway URL or HTTP status detail);
        # the full exception is already in the server log and the trace.
        logger.exception("RAG agent run failed")
        raise HTTPException(
            status_code=502,
            detail="The knowledge-base agent is temporarily unavailable. Please try again shortly.",
        ) from exc

    # validation_error is already rejected above (blank question), so by
    # the time a graph run completes, outcome is always one of the other
    # AgentQueryResponse.outcome values — never left as None, and every
    # one of those paths (clarify/tool/both/rag) always sets an answer.
    assert result.outcome != "validation_error"
    assert result.answer is not None
    proposal = (
        PendingProposalSummary(
            id=result.pending_proposal["id"],
            field_name=result.pending_proposal["field_name"],
            proposed_value=result.pending_proposal["proposed_value"],
        )
        if result.pending_proposal
        else None
    )
    return AgentQueryResponse(run_id=result.run_id, answer=result.answer, outcome=result.outcome, proposal=proposal)


@router.get("/traces/{run_id}", response_model=AgentTraceResponse)
async def get_agent_trace(run_id: str, current_user: dict = Depends(require_staff)) -> AgentTraceResponse:
    trace = tracing.get_trace(run_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="No trace found for this run_id")
    return AgentTraceResponse.model_validate(trace)


@router.get("/guardrail-stats", response_model=GuardrailStatsResponse)
async def get_guardrail_stats(
    session_id: str | None = None, current_user: dict = Depends(require_staff)
) -> GuardrailStatsResponse:
    """Milestone 8 Part 2 — aggregated counts per guardrail (and per
    structural/content/security type), optionally scoped to one
    `session_id` (the conversation_id a caller passed to POST
    /agent/query). Staff-only, same as /traces/{run_id}: this is an
    operational/security view, not something a regular manager user
    needs."""
    return GuardrailStatsResponse.model_validate(tracing.get_guardrail_stats(session_id))
