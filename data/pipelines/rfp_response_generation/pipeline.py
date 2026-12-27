"""`run_response_generation_from_handoff()` — the single entry point for
this pipeline, mirroring data/pipelines/rfp_intake/pipeline.py's shape.

No database access of its own: the caller (app/tasks/
rfp_response_generation.py) reads Part 1's persisted
rfp_department_sections (key_aspects/open_questions) and
rfp_handoffs/rfp_tickets metadata, builds the plain `DepartmentSectionInput`
list below, and persists everything this function returns. This keeps
every generator/evaluator/orchestrator step unit-testable with a mocked
`llm_client.call_structured` and zero database — see
tests/pipelines/test_rfp_response_generation.py.

§1 of the user's message: "Comprueba que Parte 2 funciona aunque el PDF
original no esté disponible" — this module never imports converter.py or
anything PDF-related; its only inputs are the plain dataclasses below,
built entirely from what Part 1 already persisted.
"""

from __future__ import annotations

from .orchestrator import DepartmentSectionInput, PhaseCallback, ResponseGenerationResult, run_response_generation


def run_response_generation_from_sections(
    department_sections: list[DepartmentSectionInput],
    *,
    on_phase_change: PhaseCallback | None = None,
) -> ResponseGenerationResult:
    return run_response_generation(department_sections, on_phase_change=on_phase_change)
