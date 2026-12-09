"""Persistent LangGraph checkpointer for the RAG agent graph.

One SQLite file, written to at every node transition by LangGraph itself
(graph.py passes this as `compile(checkpointer=...)`). Each API run uses
its own `thread_id` (graph.py sets it to the run's `run_id`), so
concurrent requests never share checkpoint state — LangGraph scopes every
read/write by `thread_id`.

Why SQLite and not the main app database (Supabase/Postgres,
app/core/database.py): checkpoints are LangGraph's own binary-serialized
step-by-step state snapshots, not part of this app's relational business
schema — they don't need a migration, a foreign key to `users`, or
Postgres's concurrent-writer story. A single SQLite file is exactly what
`langgraph-checkpoint-sqlite` is built for, and keeps this feature fully
self-contained (see this package's README.md's "Known limitations").

Known limitation: a single SQLite file has one writer at a time. That's
fine for local dev and a single API process, but is not safe if this API
is ever horizontally scaled to multiple processes/containers sharing one
checkpoint store — a production deployment with multiple API replicas
would need a server-backed checkpointer (e.g. Postgres) instead. Out of
scope here; call it out if that deployment shape is ever adopted.

Resuming a run: a checkpoint lets you inspect a thread's saved state after
the process restarts (`get_checkpointer().get_tuple({"configurable":
{"thread_id": run_id}})`), and LangGraph can resume a run that was
*interrupted mid-graph* (process crash, an `interrupt_before`/
`interrupt_after` point) by invoking the compiled graph again with the
same `thread_id` and no new input. Re-running a *completed* graph with
the same `thread_id` does not replay it — LangGraph sees the thread
already reached its final checkpoint and returns that state as-is. This
module (and the rest of the RAG agent) only ever starts fresh runs; the
resume path exists because the checkpointer is configured, but nothing
here currently interrupts a run mid-flight.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver

_REPO_ROOT = Path(__file__).resolve().parents[5]
_DEFAULT_DB_PATH = _REPO_ROOT / "data" / "process" / "rag-agent" / "checkpoints.sqlite"

_lock = threading.Lock()
_saver: SqliteSaver | None = None


def _db_path() -> Path:
    return Path(os.environ.get("AGENT_CHECKPOINT_DB_PATH", str(_DEFAULT_DB_PATH)))


def get_checkpointer() -> SqliteSaver:
    """Process-wide singleton, same lifetime pattern as
    app.core.database's module-level `engine` — one connection, opened
    once, kept for the life of the process (never closed per-request).
    """
    global _saver
    if _saver is not None:
        return _saver
    with _lock:
        if _saver is None:
            db_path = _db_path()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), check_same_thread=False)
            saver = SqliteSaver(conn)
            saver.setup()
            _saver = saver
    return _saver


def reset_checkpointer_for_tests() -> None:
    """Test-only: drop the cached singleton so the next `get_checkpointer()`
    call re-reads `AGENT_CHECKPOINT_DB_PATH` (e.g. after monkeypatching it
    to a tmp_path)."""
    global _saver
    with _lock:
        _saver = None
