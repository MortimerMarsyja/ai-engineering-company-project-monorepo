"""Persistent, inspectable traces for every RAG agent run — including
failed runs.

No LangSmith key is configured in this environment (see .env.example:
there is no LANGCHAIN_API_KEY/LANGSMITH_API_KEY here), so this module is
the "implement persistent structured traces using the repository's
existing storage conventions" path instead. The closest existing
convention for a self-contained, file-based artifact that isn't part of
the core relational business schema is `data/process/<name>/` (see
data/pipelines/sales-profit-forecast's output there, and
checkpointing.py's identical reasoning for not using Supabase/Postgres
here) — one gitignored SQLite file, independent of app/core/database.py.

Schema: one row per run in `agent_runs`, with an append-only JSON array
of events (`events_json`) recording, in order:
  - every node's start/end, a trimmed version of what it read and wrote,
    and the time it took;
  - every routing decision (which edge the graph took, and why);
  - any error, with its type and message — never a full stack trace or
    credentials (see _safe_error below).

A trace never stores the LLM gateway's API key, base URL, or any header —
nothing it ever reads from `data.pipelines.knowledge-base-rag.config`
flows into a traced event in the first place.

Known limitation: single SQLite file, same as checkpointing.py — fine for
local dev and one API process, not for multiple replicas writing
concurrently. Out of scope here for the same reason.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

_REPO_ROOT = Path(__file__).resolve().parents[5]
_DEFAULT_DB_PATH = _REPO_ROOT / "data" / "process" / "rag-agent" / "traces.sqlite"

_lock = threading.Lock()
_initialized_path: str | None = None

EventType = Literal["node", "routing", "error"]


def _db_path() -> Path:
    return Path(os.environ.get("AGENT_TRACE_DB_PATH", str(_DEFAULT_DB_PATH)))


def _connect() -> sqlite3.Connection:
    global _initialized_path
    db_path = _db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    with _lock:
        if _initialized_path != str(db_path):
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_runs (
                    run_id TEXT PRIMARY KEY,
                    question TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    outcome TEXT,
                    final_answer TEXT,
                    error TEXT,
                    events_json TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            # O-M11 (docs/designs/agent-memory.md §9) — the previous-turn
            # language fallback (language.py's step 3) needs somewhere
            # durable keyed by conversation_id, not run_id; this file is
            # the established place for exactly this kind of ephemeral,
            # non-relational per-conversation operational data (same
            # reasoning checkpointing.py already gives for not using
            # Supabase/Postgres here).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_language (
                    conversation_id TEXT PRIMARY KEY,
                    language TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Milestone 8 Part 2 (docs/brasaland-BRIEFING.es.md) — one row
            # per guardrail block/redirect. `session_id` is the caller's
            # conversation_id, reused as-is (not a new identifier) so a
            # test can group every guardrail event it triggered under the
            # one session_id it already passed to run_query(). Never
            # stores the triggering text itself — only which guardrail,
            # which decision, and which of the three types
            # (structural/content/security) — see record_guardrail_event.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS guardrail_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    guardrail TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    guardrail_type TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
            _initialized_path = str(db_path)
    return conn


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_error(exc: BaseException) -> str:
    """`type: message` only — never str(exc)'s full args if they happen to
    embed something larger, and never a traceback or credentials."""
    return f"{type(exc).__name__}: {exc}"[:2000]


def start_run(question: str) -> str:
    """Begin a new run and return its `run_id` (also used as the
    LangGraph `thread_id` — see checkpointing.py)."""
    run_id = str(uuid.uuid4())
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO agent_runs (run_id, question, created_at, events_json) VALUES (?, ?, ?, '[]')",
            (run_id, question, now()),
        )
        conn.commit()
    return run_id


def _append_event(run_id: str, event: dict[str, Any]) -> None:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT events_json FROM agent_runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return
        events = json.loads(row[0])
        events.append(event)
        conn.execute(
            "UPDATE agent_runs SET events_json = ? WHERE run_id = ?",
            (json.dumps(events), run_id),
        )
        conn.commit()


def record_node(
    run_id: str,
    node: str,
    *,
    started_at: str,
    output: dict[str, Any],
    error: BaseException | None = None,
) -> None:
    """One event per node execution — `output` is the (already-trimmed)
    state fields that node wrote, e.g. `{"context": [...]}` for the
    retrieval node, which is also where retrieved source identifiers
    (source_document, section, chunk_index, score) end up recorded for
    grounding verification. Never the full raw context text need be
    excluded — these chunks are internal company documents, not
    credentials, and the point of a trace is to let a human verify what
    the model actually saw.
    """
    _append_event(
        run_id,
        {
            "type": "node",
            "node": node,
            "started_at": started_at,
            "ended_at": now(),
            "output": output,
            "error": _safe_error(error) if error else None,
        },
    )


def record_routing(run_id: str, from_node: str, decision: str) -> None:
    _append_event(
        run_id,
        {"type": "routing", "from": from_node, "decision": decision, "at": now()},
    )


def finish_run(
    run_id: str,
    *,
    outcome: str | None,
    final_answer: str | None,
    error: BaseException | None = None,
) -> None:
    with closing(_connect()) as conn:
        conn.execute(
            """
            UPDATE agent_runs
            SET completed_at = ?, outcome = ?, final_answer = ?, error = ?
            WHERE run_id = ?
            """,
            (now(), outcome, final_answer, _safe_error(error) if error else None, run_id),
        )
        conn.commit()


def record_conversation_language(conversation_id: str, language: str) -> None:
    """Persists THIS turn's resolved language as the fallback for the
    next ambiguous turn in the same conversation (language.py's step 3).
    Called unconditionally, every turn — even one whose language was
    itself resolved via this same fallback — so the fallback value never
    goes stale across a long run of short replies."""
    with closing(_connect()) as conn:
        conn.execute(
            """
            INSERT INTO conversation_language (conversation_id, language, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET language = excluded.language, updated_at = excluded.updated_at
            """,
            (conversation_id, language, now()),
        )
        conn.commit()


def get_conversation_language(conversation_id: str) -> str | None:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT language FROM conversation_language WHERE conversation_id = ?", (conversation_id,)
        ).fetchone()
    return row[0] if row else None


def record_guardrail_event(*, session_id: str, guardrail: str, decision: str, guardrail_type: str) -> None:
    """Logs one guardrail block/redirect. `guardrail`/`decision` are
    short labels (e.g. guardrail="input_guardrail", decision=
    "instruction_override", or guardrail="output_validation:forbidden_content",
    decision="blocked") — never the user's text or the model's rejected
    output, so this table is safe to inspect without ever exposing a
    secret or the sensitive content that was blocked."""
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO guardrail_events (session_id, guardrail, decision, guardrail_type, created_at) VALUES (?, ?, ?, ?, ?)",
            (session_id, guardrail, decision, guardrail_type, now()),
        )
        conn.commit()


def get_guardrail_stats(session_id: str | None = None) -> dict[str, Any]:
    """Aggregated counts per guardrail (and per type), optionally scoped
    to one `session_id`. The documented way to answer "how many times did
    each guardrail fire" — see GET /api/v1/agent/guardrail-stats."""
    query = "SELECT guardrail, decision, guardrail_type, COUNT(*) FROM guardrail_events"
    params: tuple[Any, ...] = ()
    if session_id is not None:
        query += " WHERE session_id = ?"
        params = (session_id,)
    query += " GROUP BY guardrail, decision, guardrail_type"
    with closing(_connect()) as conn:
        rows = conn.execute(query, params).fetchall()
    by_guardrail: dict[str, int] = {}
    by_type: dict[str, int] = {}
    breakdown: list[dict[str, Any]] = []
    for guardrail, decision, guardrail_type, count in rows:
        by_guardrail[guardrail] = by_guardrail.get(guardrail, 0) + count
        by_type[guardrail_type] = by_type.get(guardrail_type, 0) + count
        breakdown.append({"guardrail": guardrail, "decision": decision, "guardrail_type": guardrail_type, "count": count})
    return {
        "session_id": session_id,
        "total": sum(by_guardrail.values()),
        "by_guardrail": by_guardrail,
        "by_type": by_type,
        "breakdown": breakdown,
    }


def get_trace(run_id: str) -> dict[str, Any] | None:
    """The documented way to retrieve a trace by run ID — used directly
    by GET /api/v1/agent/traces/{run_id} (app/routers/agent.py) and by
    tests/pipelines/capture_rag_agent_traces.py to freeze real traces as
    evaluation fixtures.
    """
    with closing(_connect()) as conn:
        row = conn.execute(
            """
            SELECT run_id, question, created_at, completed_at, outcome, final_answer, error, events_json
            FROM agent_runs WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
    if row is None:
        return None
    run_id_, question, created_at, completed_at, outcome, final_answer, error, events_json = row
    return {
        "run_id": run_id_,
        "question": question,
        "created_at": created_at,
        "completed_at": completed_at,
        "outcome": outcome,
        "final_answer": final_answer,
        "error": error,
        "events": json.loads(events_json),
    }
