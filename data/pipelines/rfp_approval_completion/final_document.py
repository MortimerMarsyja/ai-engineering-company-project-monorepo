"""Final document synthesis — §2.3's `FinalDocument` entity, §6 "ultimate
synthesizer".

Deterministic, no LLM call — same rationale
data/pipelines/rfp_intake/synthesizer.py already documented: a structural
merge of what every department ALREADY approved, not a re-summarization
that risks softening an approved section's content. Criterion 11: this
module is pure (no DB access); the caller (app/services/
rfp_approval_completion.py) is responsible for the actual
once-and-only-once write.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

_RANGE_RE = re.compile(
    r"([\d.,]+)\s*[-–]\s*([\d.,]+)\s*k?\s*(USD|COP)?",
    re.IGNORECASE,
)
_SINGLE_RE = re.compile(r"([\d.,]+)\s*k?\s*(USD|COP)?", re.IGNORECASE)


def _to_number(raw: str, *, is_k: bool) -> float:
    value = float(raw.replace(".", "").replace(",", "."))
    return value * 1000 if is_k else value


def parse_estimated_annual_value(budget_range: str | None) -> float | None:
    """Best-effort numeric read of `rfp_tickets.budget_range` (free text
    Part 1 already extracted from the RFP PDF, e.g. "~60-75k USD/año") —
    used for both the CEO-threshold check and `FinalDocument.
    total_estimated_value`. Takes the UPPER bound of a range (the more
    conservative reading for a threshold gate: "does this contract COULD
    exceed $50k", not "does it average above $50k"). Returns None if no
    number can be read — never invents a figure absent from the RFP,
    same hard rule Part 2's generator already follows for its own
    drafting."""
    if not budget_range:
        return None
    text = budget_range.lower()
    is_k = "k" in text

    range_match = _RANGE_RE.search(budget_range)
    if range_match:
        upper = range_match.group(2)
        return _to_number(upper, is_k=is_k)

    single_match = _SINGLE_RE.search(budget_range)
    if single_match:
        return _to_number(single_match.group(1), is_k=is_k)
    return None


@dataclass(frozen=True)
class FinalDocument:
    ticket_id: str
    sections: list[dict] = field(default_factory=list)
    total_estimated_value: float | None = None
    generated_at: str = ""


def synthesize_final_document(
    ticket_id: str,
    *,
    approved_sections: list[dict],
    budget_range: str | None,
) -> FinalDocument:
    return FinalDocument(
        ticket_id=ticket_id,
        sections=approved_sections,
        total_estimated_value=parse_estimated_annual_value(budget_range),
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
