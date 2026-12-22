"""`run_intake()` — the single entry point for this pipeline.

Pure agent orchestration, with NO database access of its own: it is
called by `services/api/app/tasks/rfp_intake.py` (the Celery task), which
owns all persistence (via `app.services.rfp_intake`) and only reads the
structured result this function returns. Keeping this package
persistence-free means every step here is unit-testable with a mocked
`llm_client.call_structured` and no database at all (see
tests/pipelines/test_rfp_intake_*.py).

Flow (§3/§4 of the briefing):
  1. Convert PDF -> Markdown (converter.py).
  2. Classify (classifier.py). Reject -> stop here, no department ever
     runs — the caller persists `discarded` with the reason.
  3. Accept -> extract metadata + readability/size metrics (metadata.py).
  4. Orchestrator resolves which departments apply and runs their workers
     (orchestrator.py / workers.py).
  5. Synthesizer consolidates the handoff for Sales (synthesizer.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Union

from . import classifier, converter, orchestrator, synthesizer
from .classifier import ClassificationResult
from .metadata import ReadabilityAndSizeMetrics, RfpMetadata, compute_readability_and_size, extract_metadata
from .synthesizer import SynthesizedHandoff
from .workers import DepartmentWorkerResult


@dataclass(frozen=True)
class RejectedIntakeResult:
    decision: Literal["rejected"] = "rejected"
    classification: ClassificationResult = None  # type: ignore[assignment]
    markdown: str = ""


@dataclass(frozen=True)
class AcceptedIntakeResult:
    decision: Literal["accepted"] = "accepted"
    classification: ClassificationResult = None  # type: ignore[assignment]
    markdown: str = ""
    metadata: RfpMetadata = None  # type: ignore[assignment]
    readability: ReadabilityAndSizeMetrics = None  # type: ignore[assignment]
    department_ids: list[str] = None  # type: ignore[assignment]
    department_results: list[DepartmentWorkerResult] = None  # type: ignore[assignment]
    handoff: SynthesizedHandoff = None  # type: ignore[assignment]


IntakeResult = Union[RejectedIntakeResult, AcceptedIntakeResult]


def run_intake(pdf_path: str) -> IntakeResult:
    markdown = converter.pdf_to_markdown(pdf_path)
    return run_intake_from_markdown(markdown)


def run_intake_from_markdown(markdown: str) -> IntakeResult:
    """Split out from `run_intake()` so tests (and any future caller that
    already has the converted Markdown, e.g. a retry) can skip the real
    PDF conversion step entirely."""
    classification = classifier.classify(markdown)
    if not classification.is_rfp:
        return RejectedIntakeResult(classification=classification, markdown=markdown)

    metadata = extract_metadata(markdown)
    readability = compute_readability_and_size(markdown)
    department_ids = orchestrator.resolve_departments(metadata)
    department_results = orchestrator.run_departments(markdown, metadata, department_ids)
    handoff = synthesizer.synthesize(metadata, department_results)

    return AcceptedIntakeResult(
        classification=classification,
        markdown=markdown,
        metadata=metadata,
        readability=readability,
        department_ids=department_ids,
        department_results=department_results,
        handoff=handoff,
    )
