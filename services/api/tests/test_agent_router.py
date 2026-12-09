"""HTTP-contract tests for POST /agent/query and GET /agent/traces/{run_id}
(app/routers/agent.py). `graph.run_query` itself is mocked here — the
graph's own node/routing behavior is covered by test_rag_agent_graph.py,
and the real end-to-end integration is captured/evaluated under
tests/pipelines/ (see that folder's README).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert

from app.core.security import create_access_token
from app.main import app
from app.services.rag_agent import kb_rag
from app.services.rag_agent.graph import AgentRunResult

pytestmark = pytest.mark.usefixtures("sql_engine")


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_user(role: str, user_id: int) -> str:
    from app.models.user_storage import users_table
    from app.services.users import engine as users_engine

    with users_engine.connect() as conn:
        conn.execute(
            insert(users_table).values(
                id=user_id,
                email=f"{role}{user_id}@test.com",
                hashed_password="x",
                is_active=True,
                role=role,
                created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
        )
        conn.commit()
    return create_access_token(subject=str(user_id), role=role)


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


class TestQueryEndpoint:
    @pytest.mark.asyncio
    async def test_requires_authentication(self):
        async with await _client() as client:
            resp = await client.post("/api/v1/agent/query", json={"question": "hi"})
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_rejects_empty_question_without_starting_a_run(self, monkeypatch):
        calls = []
        monkeypatch.setattr("app.routers.agent.run_query", lambda q: calls.append(q))
        token = _seed_user("user", 1)

        async with await _client() as client:
            resp = await client.post(
                "/api/v1/agent/query", headers=_headers(token), json={"question": "   "}
            )

        assert resp.status_code == 400
        assert calls == []

    @pytest.mark.asyncio
    async def test_returns_answer_and_run_id_for_a_supported_question(self, monkeypatch):
        monkeypatch.setattr(
            "app.routers.agent.run_query",
            lambda q: AgentRunResult(run_id="run-123", answer="15 points", outcome="answered", validation_error=None),
        )
        token = _seed_user("user", 2)

        async with await _client() as client:
            resp = await client.post(
                "/api/v1/agent/query",
                headers=_headers(token),
                json={"question": "How many points do I need?"},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body == {"run_id": "run-123", "answer": "15 points", "outcome": "answered"}

    @pytest.mark.asyncio
    async def test_infrastructure_failure_returns_502_without_leaking_details(self, monkeypatch):
        def boom(question):
            raise kb_rag.RetrievalServiceError("connection refused to 10.0.0.9:6333")

        monkeypatch.setattr("app.routers.agent.run_query", boom)
        token = _seed_user("user", 3)

        async with await _client() as client:
            resp = await client.post(
                "/api/v1/agent/query", headers=_headers(token), json={"question": "Any question"}
            )

        assert resp.status_code == 502
        body_text = resp.text
        assert "10.0.0.9" not in body_text
        assert "connection refused" not in body_text.lower()


class TestTraceEndpoint:
    @pytest.mark.asyncio
    async def test_requires_authentication(self):
        async with await _client() as client:
            resp = await client.get("/api/v1/agent/traces/some-run-id")
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_non_staff_user_is_forbidden(self):
        token = _seed_user("user", 4)
        async with await _client() as client:
            resp = await client.get("/api/v1/agent/traces/some-run-id", headers=_headers(token))
        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_unknown_run_id_returns_404(self, monkeypatch):
        monkeypatch.setattr("app.routers.agent.tracing.get_trace", lambda run_id: None)
        token = _seed_user("manager", 5)

        async with await _client() as client:
            resp = await client.get("/api/v1/agent/traces/never-ran", headers=_headers(token))

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_staff_can_retrieve_a_trace_by_run_id(self, monkeypatch):
        fake_trace = {
            "run_id": "run-abc",
            "question": "How many points?",
            "created_at": "2026-12-07T10:00:00+00:00",
            "completed_at": "2026-12-07T10:00:01+00:00",
            "outcome": "answered",
            "final_answer": "15 points",
            "error": None,
            "events": [{"type": "node", "node": "validate_question"}],
        }
        monkeypatch.setattr("app.routers.agent.tracing.get_trace", lambda run_id: fake_trace)
        token = _seed_user("admin", 6)

        async with await _client() as client:
            resp = await client.get("/api/v1/agent/traces/run-abc", headers=_headers(token))

        assert resp.status_code == 200
        assert resp.json() == fake_trace
