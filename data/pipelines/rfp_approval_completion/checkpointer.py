"""Persistent LangGraph checkpointer for the Part 3 approval graphs.

One SQLite file, written to at every node transition by LangGraph itself.
Each department gets its own `thread_id` (`<ticket_id>:<department_id>`,
see pipeline.py), and the CEO gate gets its own (`<ticket_id>:ceo`) — see
docs/designs/rfp-approval-completion.md §2. Same rationale, same
documented multi-replica limitation, and the same "resuming after a
process restart just works, LangGraph reads the saved checkpoint" model
as services/api/app/services/rag_agent/checkpointing.py, which is the
only existing precedent for a LangGraph checkpointer in this codebase —
mirrored deliberately rather than inventing a different storage choice.
"""

from __future__ import annotations

import sqlite3
import threading

from langgraph.checkpoint.sqlite import SqliteSaver

from .config import checkpoint_db_path

_lock = threading.Lock()
_saver: SqliteSaver | None = None


def get_checkpointer() -> SqliteSaver:
    """Process-wide singleton — one connection, opened once, kept for the
    life of the process (never closed per-request), same lifetime pattern
    as app.core.database's module-level `engine` and the RAG agent's
    `get_checkpointer()`."""
    global _saver
    if _saver is not None:
        return _saver
    with _lock:
        if _saver is None:
            db_path = checkpoint_db_path()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), check_same_thread=False)
            saver = SqliteSaver(conn)
            saver.setup()
            _saver = saver
    return _saver


def reset_checkpointer_for_tests() -> None:
    """Test-only: drop the cached singleton so the next `get_checkpointer()`
    call re-reads `RFP_APPROVAL_CHECKPOINT_DB_PATH` (e.g. after
    monkeypatching it to a tmp_path)."""
    global _saver
    with _lock:
        _saver = None
