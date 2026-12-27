"""Three independent evaluators run in parallel over one section draft —
§3 of the user's message.

Each evaluator receives only what it needs:
  - readability: the section text alone.
  - relevance:    the section text + THIS department's key_aspects
                  (from Part 1's handoff) — not the other departments'.
  - compliance:   the section text + the real §5 rules (rules.py) — no
                  key_aspects needed, these are brand/legal rules.

Readability and compliance are pure/deterministic and run via
asyncio.to_thread; relevance is the one LLM call (semantic judgment
against key_aspects cannot be reduced to a regex) and also runs via
asyncio.to_thread so all three execute concurrently under a real
asyncio.gather — not a sequential call dressed up as "parallel".

Aggregation into one EvaluationResult happens AFTER asyncio.gather
returns all three results together, in a single place (`evaluate_section`
below) — no evaluator ever writes to shared state itself, so there is no
race on a "same version" row: the three results exist only as local
return values until this one function merges them into the single object
the caller persists.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from readability import Readability
from readability.exceptions import ReadabilityException

from . import llm_client
from .config import READABILITY_MAX_GRADE
from .llm_client import LlmCallError
from .rules import RULE_CHECKS


class EvaluatorTechnicalError(RuntimeError):
    """A real infrastructure failure in an evaluator (e.g. the LLM
    gateway), exhausted after its own small retry budget — distinct from
    a well-formed negative evaluation. Must never consume a section's
    content-attempt budget; the caller (orchestrator.py) lets this
    propagate uncaught so the Celery task's top-level handler marks the
    ticket `failed`, same as any other Part 1/2 technical failure."""


@dataclass(frozen=True)
class ReadabilityEvaluation:
    passed: bool
    score: float | None
    details: str


@dataclass(frozen=True)
class RelevanceEvaluation:
    passed: bool
    missing_aspects: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ComplianceViolation:
    rule_id: str
    reason: str
    excerpt: str


@dataclass(frozen=True)
class ComplianceEvaluation:
    passed: bool
    rule_ids: list[str] = field(default_factory=list)
    violations: list[ComplianceViolation] = field(default_factory=list)


@dataclass(frozen=True)
class EvaluationResult:
    readability: ReadabilityEvaluation
    relevance: RelevanceEvaluation
    compliance: ComplianceEvaluation
    overall_pass: bool
    feedback_for_generator: str | None


def evaluate_readability(text: str) -> ReadabilityEvaluation:
    """Flesch-Kincaid grade via py-readability-metrics, same library
    Part 1 uses for the whole document. A single department section is
    often well under the library's 100-word minimum — that is NOT a
    content defect, so a too-short section PASSES by default (same
    "don't fabricate a score the library can't produce" reasoning Part 1
    already applied), with `details` explaining why no score exists."""
    try:
        fk = Readability(text).flesch_kincaid()
        grade = float(fk.grade_level)
        score = float(fk.score)
        passed = grade <= READABILITY_MAX_GRADE
        details = f"Flesch-Kincaid grade {grade:.1f} (max allowed: {READABILITY_MAX_GRADE})"
        return ReadabilityEvaluation(passed=passed, score=score, details=details)
    except ReadabilityException as exc:
        return ReadabilityEvaluation(
            passed=True,
            score=None,
            details=f"Too short to score (<100 words) — treated as pass by default: {exc}",
        )


def evaluate_relevance(text: str, key_aspects: list[str]) -> RelevanceEvaluation:
    """LLM call: does the section actually cover the department's key
    aspects from Part 1's handoff? Returns concrete `missing_aspects`,
    never a bare boolean."""
    if not key_aspects:
        return RelevanceEvaluation(passed=True, missing_aspects=[])

    system_prompt = (
        "You check whether a proposal section covers a list of required key aspects. "
        "For each key aspect, decide if the section text addresses it (even briefly/"
        "indirectly) or not at all. Respond with this exact JSON shape: "
        '{"missing_aspects": ["key aspect text that is NOT addressed", ...]}'
    )
    user_prompt = (
        f"Key aspects that must be addressed:\n"
        + "\n".join(f"- {aspect}" for aspect in key_aspects)
        + f"\n\nSection text:\n{text}"
    )
    result = llm_client.call_structured(system_prompt=system_prompt, user_prompt=user_prompt)
    missing = [str(a).strip() for a in (result.get("missing_aspects") or []) if str(a).strip()]
    return RelevanceEvaluation(passed=not missing, missing_aspects=missing)


def evaluate_compliance(text: str) -> ComplianceEvaluation:
    """Deterministic — applies every rule in rules.RULE_CHECKS (see that
    module's docstring for why this is code, not an LLM judgment)."""
    rule_ids = [rule_id for rule_id, _ in RULE_CHECKS]
    violations: list[ComplianceViolation] = []
    for rule_id, check_fn in RULE_CHECKS:
        for v in check_fn(text):
            violations.append(ComplianceViolation(rule_id=v.rule_id, reason=v.reason, excerpt=v.excerpt))
    return ComplianceEvaluation(passed=not violations, rule_ids=rule_ids, violations=violations)


def _build_feedback(
    readability: ReadabilityEvaluation, relevance: RelevanceEvaluation, compliance: ComplianceEvaluation
) -> str | None:
    if readability.passed and relevance.passed and compliance.passed:
        return None
    parts: list[str] = []
    if not readability.passed:
        parts.append(f"Readability: simplify the text — {readability.details}.")
    if not relevance.passed:
        parts.append(
            "Relevance: the section does not cover these key aspects — "
            + "; ".join(relevance.missing_aspects)
            + "."
        )
    if not compliance.passed:
        for v in compliance.violations:
            parts.append(f"Compliance [{v.rule_id}]: {v.reason} (near: \"{v.excerpt}\").")
    return " ".join(parts)


async def _evaluate_section_async(text: str, key_aspects: list[str]) -> EvaluationResult:
    readability_task = asyncio.to_thread(evaluate_readability, text)
    relevance_task = asyncio.to_thread(evaluate_relevance, text, key_aspects)
    compliance_task = asyncio.to_thread(evaluate_compliance, text)

    try:
        readability, relevance, compliance = await asyncio.gather(
            readability_task, relevance_task, compliance_task
        )
    except LlmCallError as exc:
        raise EvaluatorTechnicalError(f"Relevance evaluator failed: {exc}") from exc

    overall_pass = readability.passed and relevance.passed and compliance.passed
    feedback = _build_feedback(readability, relevance, compliance)
    return EvaluationResult(
        readability=readability,
        relevance=relevance,
        compliance=compliance,
        overall_pass=overall_pass,
        feedback_for_generator=feedback,
    )


def evaluate_section(text: str, key_aspects: list[str], *, _technical_retries_left: int | None = None) -> EvaluationResult:
    """Sync entry point (Celery tasks/this pipeline are otherwise
    synchronous, same convention as rfp_intake's pipeline) — runs the
    three evaluators concurrently via asyncio.run + asyncio.gather.
    Retries the WHOLE evaluation up to
    config.EVALUATOR_TECHNICAL_RETRY_LIMIT times on a technical failure
    (never on a well-formed negative result) before raising
    EvaluatorTechnicalError."""
    from .config import EVALUATOR_TECHNICAL_RETRY_LIMIT

    retries_left = EVALUATOR_TECHNICAL_RETRY_LIMIT if _technical_retries_left is None else _technical_retries_left
    try:
        return asyncio.run(_evaluate_section_async(text, key_aspects))
    except EvaluatorTechnicalError:
        if retries_left <= 0:
            raise
        return evaluate_section(text, key_aspects, _technical_retries_left=retries_left - 1)
