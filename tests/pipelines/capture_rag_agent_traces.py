"""Capture REAL RAG-agent traces against live infrastructure and freeze
them as evaluation fixtures.

Run from the repo root, with Qdrant up (`docker compose up -d qdrant`)
and the LLM gateway credentials set in the repo-root `.env` (see
data/pipelines/knowledge-base-rag/README.md and
services/api/app/services/rag_agent/README section in services/api's
own README for the required variables):

    services/api/.venv/bin/python tests/pipelines/capture_rag_agent_traces.py

This is the "explicit command to generate or refresh real evaluation
traces" — it makes real embedding/Qdrant/generation calls through the
compiled LangGraph agent (app/services/rag_agent/graph.run_query) and
writes each scenario's full trace (from app/services/rag_agent/tracing's
own SQLite store) to tests/pipelines/fixtures/rag_agent_traces/*.json.

tests/pipelines/test_rag_agent_evaluations.py reads only these frozen
JSON files — it never calls run_query() or touches the network, so the
same evaluation suite runs offline, deterministically, from whatever was
last captured here. Re-run this script to refresh them against a new
corpus or a prompt/threshold change; the evaluation suite will then
assert against the newly captured content.

These are REAL captured traces, not synthetic fixtures — this script
makes real network calls and will fail loudly (non-zero exit) if Qdrant
or the LLM gateway isn't reachable, rather than writing a placeholder.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_DIR = _REPO_ROOT / "services" / "api"
sys.path.insert(0, str(_API_DIR))

from app.services.rag_agent import tracing  # noqa: E402
from app.services.rag_agent.graph import run_query  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "rag_agent_traces"

SCENARIOS = {
    "supported_question": "¿Cuántos puntos necesito acumular en Brasa Points antes de poder canjearlos?",
    "unsupported_question": "¿Cuál es la política de vacaciones para empleados de Brasaland?",
    "empty_question": "   ",
}


def main() -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    for name, question in SCENARIOS.items():
        print(f"--- capturing '{name}': {question!r}")
        result = run_query(question)
        trace = tracing.get_trace(result.run_id)
        assert trace is not None, f"trace for run_id={result.run_id} was not persisted"

        out_path = FIXTURES_DIR / f"{name}.json"
        out_path.write_text(json.dumps(trace, indent=2, ensure_ascii=False) + "\n")
        print(f"    outcome={trace['outcome']!r} -> {out_path.relative_to(_REPO_ROOT)}")

    print("\nDone. Commit the updated fixtures/rag_agent_traces/*.json files.")


if __name__ == "__main__":
    main()
