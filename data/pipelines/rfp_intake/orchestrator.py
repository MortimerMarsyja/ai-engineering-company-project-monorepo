"""Orchestrator: decides which departments actually fan out, and runs
their workers. §2.1 / §4 — "no toda RFP necesita a los cuatro
departamentos" and "El orchestrator crea subtareas para los departamentos
del briefing."

Department selection uses `RfpMetadata.departments_needed`, already
produced by the classifier's sibling extraction step
(`metadata.extract_metadata`) — the orchestrator does not re-derive this
from scratch; it validates/normalizes it against the known department
registry so a hallucinated id can never reach a worker call.
"""

from __future__ import annotations

from .config import ALWAYS_INCLUDED_DEPARTMENT_ID, VALID_DEPARTMENT_IDS
from .metadata import RfpMetadata
from .workers import DepartmentWorkerResult, run_department_worker


def resolve_departments(metadata: RfpMetadata) -> list[str]:
    """Validated, deduplicated, order-preserving department id list —
    always includes marketing (§2.1: dueña del ticket), never an unknown
    id."""
    resolved: list[str] = []
    for department_id in [ALWAYS_INCLUDED_DEPARTMENT_ID, *metadata.departments_needed]:
        if department_id in VALID_DEPARTMENT_IDS and department_id not in resolved:
            resolved.append(department_id)
    return resolved


def _metadata_summary(metadata: RfpMetadata) -> str:
    return (
        f"client_name={metadata.client_name!r}, location={metadata.location!r}, "
        f"service_type={metadata.service_type!r}, scope={metadata.scope!r}, "
        f"deadline={metadata.deadline!r}, budget_range={metadata.budget_range!r}"
    )


def run_departments(
    markdown: str,
    metadata: RfpMetadata,
    department_ids: list[str] | None = None,
) -> list[DepartmentWorkerResult]:
    """Runs one worker per resolved department, sequentially (no shared
    mutable state between them — each call is independent, so a future
    move to real parallel execution, e.g. Celery subtasks, requires no
    change to this function's contract)."""
    ids = department_ids if department_ids is not None else resolve_departments(metadata)
    summary = _metadata_summary(metadata)
    return [run_department_worker(department_id, markdown, summary) for department_id in ids]
