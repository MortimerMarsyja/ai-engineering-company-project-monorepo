"""Offline evaluations for the LangGraph RAG agent — read the REAL traces
frozen by tests/pipelines/capture_rag_agent_traces.py
(tests/pipelines/fixtures/rag_agent_traces/*.json). No network call, no
Qdrant, no LLM gateway, no fresh retrieval/generation here: every
assertion below is against bytes already captured from a real run.

These are NOT the mocked unit tests in
services/api/tests/test_rag_agent_graph.py — those are synthetic
fixtures covering graph wiring/routing/error-propagation with fake
retrieve()/generate_answer(). This file is the grounding evaluation: it
checks the actual recorded answer content and retrieved sources from a
genuine run, which a node-order check alone cannot prove.

Run from the repo root (no repo-root virtualenv — see
tests/pipelines/conftest.py for why services/api/.venv is used for every
Python test suite outside a pipeline's own venv):

    services/api/.venv/bin/python -m pytest tests/pipelines/test_rag_agent_evaluations.py -q

To refresh these fixtures against live infrastructure:

    services/api/.venv/bin/python tests/pipelines/capture_rag_agent_traces.py
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "rag_agent_traces"


def _load(name: str) -> dict:
    path = FIXTURES_DIR / f"{name}.json"
    if not path.exists():
        pytest.skip(
            f"{path} is missing — run "
            "`services/api/.venv/bin/python tests/pipelines/capture_rag_agent_traces.py` "
            "against live infrastructure first."
        )
    return json.loads(path.read_text())


def _node_events(trace: dict) -> list[dict]:
    return [e for e in trace["events"] if e["type"] == "node"]


class TestSupportedCompanyQuestion:
    """A. A real question the corpus actually supports (Brasa Points
    redemption threshold, docs/company-knowledge-base/
    brasaland-loyalty-program.en.md's "Program tiers" section)."""

    @pytest.fixture(autouse=True)
    def _trace(self):
        self.trace = _load("supported_question")

    def test_retrieval_occurs_before_generation(self):
        nodes = [e["node"] for e in _node_events(self.trace)]
        assert nodes.index("retrieve") < nodes.index("generate")

    def test_retrieval_runs_exactly_once(self):
        nodes = [e["node"] for e in _node_events(self.trace)]
        assert nodes.count("retrieve") == 1

    def test_retrieved_context_contains_the_expected_supporting_source(self):
        retrieve_event = next(e for e in _node_events(self.trace) if e["node"] == "retrieve")
        sources = {c["source_document"] for c in retrieve_event["output"]["context"]}
        assert "brasaland-loyalty-program.en.md" in sources

    def test_answer_contains_the_expected_fact_and_does_not_contradict_policy(self):
        # Independently specified expected fact (docs/company-knowledge-base/
        # brasaland-loyalty-program.en.md's "Program tiers" section: redeem
        # starting at 15 points, in increments of 5) — not merely "some
        # answer was produced."
        answer = self.trace["final_answer"]
        assert answer is not None
        assert "15" in answer
        assert "5" in answer
        # Would contradict policy if it quoted a different minimum.
        assert "10 puntos" not in answer and "20 puntos" not in answer

    def test_outcome_is_answered(self):
        assert self.trace["outcome"] == "answered"


class TestNoRelevantContext:
    """B. A real question the corpus does not cover (employee vacation
    policy — not part of any document under docs/company-knowledge-base/)."""

    @pytest.fixture(autouse=True)
    def _trace(self):
        self.trace = _load("unsupported_question")

    def test_routing_reaches_the_no_info_node(self):
        nodes = [e["node"] for e in _node_events(self.trace)]
        assert "no_info" in nodes

    def test_generation_node_does_not_run(self):
        nodes = [e["node"] for e in _node_events(self.trace)]
        assert "generate" not in nodes

    def test_answer_honestly_communicates_insufficient_information(self):
        answer = self.trace["final_answer"]
        assert answer is not None
        # The fixed fallback text (generation.py's _NO_CONTEXT_MESSAGE) —
        # never a guess at a vacation policy that doesn't exist in the
        # corpus.
        assert "no encuentro información suficiente" in answer.lower()

    def test_outcome_is_no_context(self):
        assert self.trace["outcome"] == "no_context"


class TestEmptyQuestion:
    """C. A blank/whitespace-only question."""

    @pytest.fixture(autouse=True)
    def _trace(self):
        self.trace = _load("empty_question")

    def test_validation_outcome_is_clear(self):
        assert self.trace["outcome"] == "validation_error"

    def test_neither_retrieval_nor_generation_runs(self):
        nodes = [e["node"] for e in _node_events(self.trace)]
        assert "retrieve" not in nodes
        assert "generate" not in nodes
        assert "no_info" not in nodes

    def test_no_answer_is_produced(self):
        assert self.trace["final_answer"] is None
