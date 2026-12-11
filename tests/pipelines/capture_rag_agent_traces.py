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

These are REAL captured traces, not synthetic fixtures — the RAG-only
scenarios make real network calls (Qdrant + the LLM gateway) and fail
loudly (non-zero exit) if those aren't reachable, rather than writing a
placeholder.

Ticket-tool scenarios and `integration_mode` — read before trusting a
"tool_question"/"mixed_question" fixture as production evidence:
these two scenarios additionally need a real row in the `incidents`
table (app/services/incidents.py), via the real app database
(DATABASE_URL — normally Supabase/Postgres). This script tries that
database FIRST. Only if it is unreachable does it fall back to seeding
one real ticket into a throwaway local SQLite file through the actual
`create_incident()` function (never a hand-written fixture dict) and
running the real graph against that instead. Every captured fixture
records which happened as `"integration_mode": "production"` or
`"integration_mode": "local_sqlite_fallback"` — the evaluation suite
asserts on this field so a local-fallback capture can never be read as
production evidence by accident. See this script's own stdout, and
services/api/app/services/rag_agent/README.md's "Known limitations"
section, for when the fallback fires in practice.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_DIR = _REPO_ROOT / "services" / "api"
sys.path.insert(0, str(_API_DIR))

# Import app.core.config FIRST, before anything that imports
# app.services.rag_agent.graph. graph.py imports kb_rag before it imports
# the ticket/inventory tools, and kb_rag's import triggers the
# knowledge-base-rag pipeline's own `load_dotenv(repo-root .env)` call.
# python-dotenv's load_dotenv() never overrides an already-set
# environment variable — so whichever of the two .env files
# (repo-root vs. services/api/.env) loads FIRST in this process "wins"
# for any key both happen to define (here: DATABASE_URL, where the
# repo-root .env carries an unrelated docker-test placeholder value).
# Forcing app.core.config's load_dotenv(services/api/.env) to run first
# makes the real Supabase DATABASE_URL win that race, exactly as it
# already does in the actual API process (app.main imports app.core.config
# long before anything touches kb_rag).
import app.core.config  # noqa: E402,F401

from app.services.rag_agent import tracing  # noqa: E402
from app.services.rag_agent.graph import run_query  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "rag_agent_traces"

RAG_SCENARIOS = {
    "supported_question": "¿Cuántos puntos necesito acumular en Brasa Points antes de poder canjearlos?",
    "unsupported_question": "¿Cuál es la política de vacaciones para empleados de Brasaland?",
    "empty_question": "   ",
}


def _production_db_is_reachable() -> bool:
    from sqlalchemy import select

    from app.models.incident_storage import incidents_table
    from app.services.incidents import engine as incidents_engine

    try:
        with incidents_engine.connect() as conn:
            conn.execute(select(incidents_table).limit(1))
        return True
    except Exception as exc:  # the real cause goes to stdout, not into the fixture
        print(f"    production incidents DB unreachable ({type(exc).__name__}) — falling back to local SQLite")
        return False


def _seed_local_fallback_ticket() -> str:
    """Create one real incident row (via the real create_incident(), not
    a hand-written dict) in a throwaway local SQLite file, and point
    app.services.incidents at it for the rest of this process. Returns
    the new ticket's id."""
    import app.services.incidents as incidents_service
    from app.models import incident_storage
    from app.models.schemas import IncidentCreate, IncidentOrigin, IncidentStatus
    from sqlmodel import create_engine

    local_db_path = _REPO_ROOT / "data" / "process" / "rag-agent" / "capture-local-fallback.sqlite"
    local_db_path.parent.mkdir(parents=True, exist_ok=True)
    local_engine = create_engine(f"sqlite:///{local_db_path}")
    incident_storage.metadata.create_all(local_engine)
    incidents_service.engine = local_engine

    incident = incidents_service.create_incident(
        IncidentCreate(
            title="Fridge compressor failure",
            description="Walk-in fridge stopped cooling overnight",
            category="EQUIPMENT",
            status=IncidentStatus.OPEN,
            origin=IncidentOrigin.BRANCH,
            branch="COL-03",
        )
    )
    return incident["id"]


def _capture(name: str, question: str, *, integration_mode: str) -> None:
    print(f"--- capturing '{name}' [{integration_mode}]: {question!r}")
    result = run_query(question)
    trace = tracing.get_trace(result.run_id)
    assert trace is not None, f"trace for run_id={result.run_id} was not persisted"
    trace["integration_mode"] = integration_mode

    out_path = FIXTURES_DIR / f"{name}.json"
    out_path.write_text(json.dumps(trace, indent=2, ensure_ascii=False) + "\n")
    print(f"    outcome={trace['outcome']!r} -> {out_path.relative_to(_REPO_ROOT)}")


def main() -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)

    for name, question in RAG_SCENARIOS.items():
        _capture(name, question, integration_mode="production")

    if _production_db_is_reachable():
        from app.services.incidents import list_incidents

        rows, total = list_incidents(limit=1)
        if total == 0:
            print("    production incidents table is reachable but empty — falling back to local SQLite")
            ticket_id = _seed_local_fallback_ticket()
            integration_mode = "local_sqlite_fallback"
        else:
            ticket_id = rows[0]["id"]
            integration_mode = "production"
    else:
        ticket_id = _seed_local_fallback_ticket()
        integration_mode = "local_sqlite_fallback"

    _capture(
        "tool_question",
        f"¿En qué estado está el ticket {ticket_id}?",
        integration_mode=integration_mode,
    )
    _capture(
        "mixed_question",
        f"El ticket {ticket_id}, ¿cumple con la política de resolución de incidentes?",
        integration_mode=integration_mode,
    )

    print("\nDone. Commit the updated fixtures/rag_agent_traces/*.json files.")
    print(
        "NOTE: tool_question/mixed_question were captured in "
        f"'{integration_mode}' mode — see this script's module docstring."
    )


if __name__ == "__main__":
    main()
