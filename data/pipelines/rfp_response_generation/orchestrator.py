"""Per-department attempt loop: generate -> evaluate (parallel) ->
if not overall_pass, feed `feedback_for_generator` back into another
generation attempt, up to MAX_ATTEMPTS_PER_SECTION — §2/§3/§4 of the
user's message.

This module is the one piece of "pure" pipeline code that still needs to
notify its caller of phase transitions (drafting vs. under_evaluation,
§4's required ticket states) WITHOUT itself touching a database — it
takes an optional `on_phase_change(department_id, phase)` callback the
caller (app/tasks/rfp_response_generation.py) uses to persist the
ticket's status at exactly the right moments. The callback is a plain
function reference; this module never imports anything DB-related,
preserving the same "pipeline has no database access of its own"
property data/pipelines/rfp_intake/ already established.
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass, field
from typing import Callable, Literal

from . import generator
from .config import MAX_ATTEMPTS_PER_SECTION
from .evaluators import EvaluationResult, evaluate_section

PhaseCallback = Callable[[str, Literal["drafting", "under_evaluation"]], None]


@dataclass(frozen=True)
class SectionAttempt:
    attempt_number: int
    draft: generator.SectionDraft
    evaluation: EvaluationResult


@dataclass(frozen=True)
class DepartmentResponseResult:
    department_id: str
    attempts: list[SectionAttempt]
    status: Literal["approved", "needs_human_review"]

    @property
    def final_attempt(self) -> SectionAttempt:
        return self.attempts[-1]


def run_department_response_cycle(
    department_id: str,
    *,
    key_aspects: list[str],
    open_questions: list[str],
    on_phase_change: PhaseCallback | None = None,
) -> DepartmentResponseResult:
    attempts: list[SectionAttempt] = []
    feedback: str | None = None
    previous_body: str | None = None

    for attempt_number in range(1, MAX_ATTEMPTS_PER_SECTION + 1):
        if on_phase_change:
            on_phase_change(department_id, "drafting")
        draft = generator.generate_section_draft(
            department_id,
            key_aspects=key_aspects,
            open_questions=open_questions,
            feedback=feedback,
            previous_body=previous_body,
        )

        if on_phase_change:
            on_phase_change(department_id, "under_evaluation")
        evaluation = evaluate_section(draft.body, key_aspects)

        attempts.append(SectionAttempt(attempt_number=attempt_number, draft=draft, evaluation=evaluation))

        if evaluation.overall_pass:
            return DepartmentResponseResult(department_id=department_id, attempts=attempts, status="approved")

        feedback = evaluation.feedback_for_generator
        previous_body = draft.body

    # Attempt budget exhausted without an overall pass — keep the LAST
    # draft + EvaluationResult (never discarded), mark the section
    # needs_human_review (§4).
    return DepartmentResponseResult(department_id=department_id, attempts=attempts, status="needs_human_review")


@dataclass(frozen=True)
class DepartmentSectionInput:
    department_id: str
    key_aspects: list[str]
    open_questions: list[str]


@dataclass(frozen=True)
class ResponseGenerationResult:
    department_results: list[DepartmentResponseResult]

    @property
    def ticket_status(self) -> Literal["needs_human_review", "esperando_aprobación"]:
        """§4: 'Define explícitamente cuándo ese estado se aplica también
        al ticket' — needs_human_review propagates to the TICKET once
        ANY active section has exhausted its attempts (Sales must know at
        least one section is provisional as soon as that's true, not only
        once every section has finished). Otherwise, once every active
        section has approved, the ticket transitions to
        esperando_aprobación — the EXISTING Part 3 state from the
        briefing's own §2.3 table ('Pausa humana por departamento'), not
        an invented one; this pipeline only performs that transition and
        persists the handoff Part 3 needs, it does not implement Part 3's
        actual approval/arbitration workflow."""
        if any(result.status == "needs_human_review" for result in self.department_results):
            return "needs_human_review"
        return "esperando_aprobación"


def run_response_generation(
    department_sections: list[DepartmentSectionInput],
    *,
    on_phase_change: PhaseCallback | None = None,
) -> ResponseGenerationResult:
    """Runs every active department's generate<->evaluate cycle
    CONCURRENTLY in its own worker thread — §3 of the user's message:
    "un evaluador lento en un departamento no impide que otro
    departamento siga generando y evaluando su sección". Each
    department's own 3 evaluators were already parallel (evaluators.py's
    asyncio.gather); this is the outer layer of parallelism, across
    departments, so a slow department never blocks another's progress.
    Threads (not asyncio) because `run_department_response_cycle` is a
    synchronous call chain that itself spins up its own event loop
    (evaluators.evaluate_section's asyncio.run) — a plain OS thread per
    department avoids nesting event loops. See
    tests/pipelines/test_rfp_response_generation.py's concurrency test.
    """
    if not department_sections:
        return ResponseGenerationResult(department_results=[])

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(department_sections)) as executor:
        futures = [
            executor.submit(
                run_department_response_cycle,
                section.department_id,
                key_aspects=section.key_aspects,
                open_questions=section.open_questions,
                on_phase_change=on_phase_change,
            )
            for section in department_sections
        ]
        department_results = [future.result() for future in futures]
    return ResponseGenerationResult(department_results=department_results)
