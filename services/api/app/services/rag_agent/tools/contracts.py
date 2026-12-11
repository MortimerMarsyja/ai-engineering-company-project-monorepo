"""Shared primitives for every read-only agent tool (incident_ticket.py,
inventory.py): the result-outcome vocabulary and the timeout wrapper.

Both existing backends (the Incident Manager, app/services/incidents.py;
the Inventory Manager, app/routers/inventory.py's helpers) are called
in-process — they live in this same `services/api` package, not a
separate HTTP service (see each tool module's own docstring for why that
transport was chosen over HTTP). Both go through this same synchronous
SQLAlchemy/SQLModel `Session(engine)` pattern, so both need the same
timeout treatment: a bounded wait on a background thread, since
`Session.execute(...)` is a plain blocking call with no cooperative
cancellation point for `asyncio.wait_for` to use.

Timeout honesty (required reading before changing this file): calling
`future.result(timeout=...)` stops *this* thread from waiting any longer.
It does NOT cancel the worker thread or the DB call running inside it —
Python cannot forcibly kill a running thread. A genuinely hung backend
(not just slow) leaks one worker thread per timed-out call. `_EXECUTOR`
is a bounded pool (not "one thread per call") specifically so a string of
timeouts degrades to "no tool calls can run" rather than unbounded memory
growth — still a real limitation, documented in this package's README
rather than hidden.
"""

from __future__ import annotations

import datetime
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from enum import Enum
from typing import Any, Callable, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_TOOL_TIMEOUT_SECONDS = 5.0

_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agent-tool")


def tool_timeout_seconds() -> float:
    """`AGENT_TOOL_TIMEOUT_SECONDS` — one shared, documented timeout for
    every in-process tool call (both current tools are equally cheap,
    equally local SQL reads; a per-tool override isn't justified yet)."""
    raw = os.environ.get("AGENT_TOOL_TIMEOUT_SECONDS", str(DEFAULT_TOOL_TIMEOUT_SECONDS))
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_TOOL_TIMEOUT_SECONDS


class ToolOutcome(str, Enum):
    """Every tool result reports exactly one of these — never silently
    recast a service error as "not found", and never guess a result for
    a timeout."""

    FOUND = "found"
    NOT_FOUND = "not_found"
    TIMEOUT = "timeout"
    ERROR = "error"
    ACCESS_DENIED = "access_denied"


def json_safe(value: Any) -> Any:
    """Recursively convert a dict/list tree so it can sit in `AgentState`
    (checkpointed by LangGraph, and later JSON-serialized into a trace
    event) without relying on the checkpointer's serializer to know what
    to do with a `date`/`datetime`/`Enum` — both real result shapes
    (`get_incident_by_id`, `MenuItemResponse.model_dump()`) contain them.
    """
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_safe(v) for v in value]
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    return value


class ToolTimeoutError(RuntimeError):
    """Raised by `run_with_timeout` when the call does not return within
    the configured timeout. The underlying thread is NOT cancelled — see
    the module docstring."""


def run_with_timeout(fn: Callable[[], T], *, timeout: float | None = None) -> T:
    """Run a blocking, synchronous callable with a wall-clock timeout.

    Raises `ToolTimeoutError` (never returns a guessed value) if `fn`
    hasn't finished within `timeout` seconds (default:
    `tool_timeout_seconds()`). Any exception `fn` itself raises
    propagates unchanged once it actually finishes.
    """
    effective_timeout = timeout if timeout is not None else tool_timeout_seconds()
    started = time.monotonic()
    future = _EXECUTOR.submit(fn)
    try:
        return future.result(timeout=effective_timeout)
    except FutureTimeoutError as exc:
        elapsed = time.monotonic() - started
        logger.warning("Tool call exceeded its %.1fs timeout (waited %.2fs)", effective_timeout, elapsed)
        raise ToolTimeoutError(f"Tool call did not complete within {effective_timeout:.1f}s") from exc
