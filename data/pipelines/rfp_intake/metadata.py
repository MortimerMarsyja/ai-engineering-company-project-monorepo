"""Metadata extraction + readability/size metrics for an ACCEPTED RFP
(§2.3, §3 of the briefing) — only ever called after the classifier has
already accepted the document.

Two independent concerns, kept in separate functions:
  - `extract_metadata()`: an LLM call over the Markdown, pulling exactly
    the fields §2.3 names. Never invents a number not present in the
    document — a missing figure is reported as missing (None / empty
    `departments_needed` gap), not guessed.
  - `compute_readability_and_size()`: deterministic, no LLM — real
    py-readability-metrics score (when the document has enough text; the
    library itself requires >=100 words, see its own
    ReadabilityException) plus simple size stats, both meant to help
    estimate downstream processing cost per §3 ("métricas de
    legibilidad y tamaño que ayuden a estimar el coste de
    procesamiento").
"""

from __future__ import annotations

from dataclasses import dataclass, field

from readability import Readability
from readability.exceptions import ReadabilityException

from . import llm_client
from .config import VALID_DEPARTMENT_IDS

_SYSTEM_PROMPT = """\
You extract structured metadata from an ACCEPTED Brasaland B2B RFP \
document (already converted to Markdown). Extract ONLY what the document \
actually states — never invent a number, date, or name that isn't \
present. If a field is not stated, use null for it (or an empty list for \
departments_needed only if truly nothing suggests any department, which \
should be rare).

Fields to extract:
  - client_name: the requesting organization or person's name
  - location: where the service would be delivered (city/region), if stated
  - service_type: a short label for what's being requested (e.g. \
"catering recurrente", "concesión co-branded", "alianza de co-marca")
  - scope: a one-sentence description of the scope/volume (e.g. number of \
diners, number of locations, duration)
  - deadline: the proposal/response due date, if stated (as written in \
the document)
  - budget_range: a budget figure or range, if stated (as written in the \
document), else null
  - departments_needed: a list from EXACTLY these four ids — \
"marketing", "operaciones", "procurement", "training" — representing \
which Brasaland departments this RFP would need to involve. "marketing" \
is ALWAYS included (they own every RFP ticket). Include "training" ONLY \
if the request implies a new recipe/menu item or a new quality standard \
needs to be developed (a standard/default menu request does NOT need \
training). Include "operaciones" and "procurement" for essentially any \
real catering/concession RFP (they assess feasibility and supply cost \
respectively) unless the document is clearly too vague to assess either.
  - missing_figures: a list of short strings naming any of \
(volume/headcount, budget, deadline) that the document does NOT state, \
so Sales knows what to ask the client — empty list if everything is \
stated.

Respond with this exact JSON shape:
{
  "client_name": string or null,
  "location": string or null,
  "service_type": string or null,
  "scope": string or null,
  "deadline": string or null,
  "budget_range": string or null,
  "departments_needed": [string, ...],
  "missing_figures": [string, ...]
}
"""


@dataclass(frozen=True)
class RfpMetadata:
    client_name: str | None
    location: str | None
    service_type: str | None
    scope: str | None
    deadline: str | None
    budget_range: str | None
    departments_needed: list[str] = field(default_factory=list)
    missing_figures: list[str] = field(default_factory=list)


def extract_metadata(markdown: str) -> RfpMetadata:
    result = llm_client.call_structured(
        system_prompt=_SYSTEM_PROMPT,
        user_prompt=f"Document (Markdown):\n\n{markdown}",
    )

    departments_needed = [
        d for d in (result.get("departments_needed") or []) if d in VALID_DEPARTMENT_IDS
    ]
    if "marketing" not in departments_needed:
        # §2.1: marketing owns every ticket — never actually optional,
        # regardless of what the model returned.
        departments_needed = ["marketing", *departments_needed]

    def _opt(key: str) -> str | None:
        value = result.get(key)
        return str(value).strip() if isinstance(value, str) and value.strip() else None

    return RfpMetadata(
        client_name=_opt("client_name"),
        location=_opt("location"),
        service_type=_opt("service_type"),
        scope=_opt("scope"),
        deadline=_opt("deadline"),
        budget_range=_opt("budget_range"),
        departments_needed=departments_needed,
        missing_figures=[str(m) for m in (result.get("missing_figures") or []) if str(m).strip()],
    )


@dataclass(frozen=True)
class ReadabilityAndSizeMetrics:
    char_count: int
    word_count: int
    flesch_kincaid_grade: float | None
    flesch_kincaid_score: float | None
    readability_unavailable_reason: str | None


def compute_readability_and_size(markdown: str) -> ReadabilityAndSizeMetrics:
    char_count = len(markdown)
    word_count = len(markdown.split())

    try:
        fk = Readability(markdown).flesch_kincaid()
        grade: float | None = float(fk.grade_level)
        score: float | None = float(fk.score)
        reason = None
    except ReadabilityException as exc:
        # Real, documented library constraint (>=100 words) — not a bug
        # to work around with a fabricated score. brasaland-request-3.pdf
        # (the invalid RFP, ~70 words) hits this in practice.
        grade = None
        score = None
        reason = str(exc)

    return ReadabilityAndSizeMetrics(
        char_count=char_count,
        word_count=word_count,
        flesch_kincaid_grade=grade,
        flesch_kincaid_score=score,
        readability_unavailable_reason=reason,
    )
