"""The classifier — the first AGENT in the pipeline (§3 of the briefing).

Receives the converted Markdown only (never the raw PDF bytes) and
decides accept/reject with an explicit, structured reason. A reject
stops the flow before any department worker runs (§3, §6 "Parte 1").

Acceptance criteria (briefing §2.2, §4 "RFP formal e informal"):
  - A formal RFP (structured document, reference number, evaluation
    criteria, submission instructions) is accepted.
  - An informal RFP (an email/letter-style request) is ALSO accepted, as
    long as it states a real service need with enough substance to act
    on — §4's own example #2 (Andes Tech Solutions) is informal and must
    be accepted.
  - Rejected when the message has no actionable scope at all: no concrete
    service/volume/budget/deadline signal, e.g. a vague franchise inquiry
    with "no tengo un plan armado todavía" (§4's example #3) — the
    briefing's own reject criterion.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import llm_client

_SYSTEM_PROMPT = """\
You are the intake classifier for Brasaland's B2B RFP pipeline (catering \
contracts, co-branding, event/resort concessions). You receive a document \
already converted to Markdown.

Accept (is_rfp=true) when the document is a REAL request for a B2B \
service from Brasaland, with at least one concrete, actionable signal: a \
named client/organization AND at least one of (a stated service/scope, a \
volume or headcount, a budget figure or range, a deadline/timeline). This \
includes BOTH:
  - formal RFPs: structured documents with a reference number, evaluation \
criteria, submission instructions, etc.
  - informal RFPs: an email or letter requesting a real, specific service \
(e.g. weekly catering for a stated number of employees), even without \
formal RFP structure.

Reject (is_rfp=false) when the message has NO actionable scope at all: a \
vague inquiry with no concrete service, volume, budget, or deadline \
(e.g. "I'm curious about franchising, no real plan yet, just curious what \
it would take") — a one-off curiosity message, not a real B2B request \
Brasaland's departments could act on.

Respond with this exact JSON shape:
{
  "is_rfp": true or false,
  "reason": "one or two sentences explaining the decision, citing what \
IS or ISN'T present in the document",
  "document_style": "formal" or "informal" or "not_applicable"
}
"""


@dataclass(frozen=True)
class ClassificationResult:
    is_rfp: bool
    reason: str
    document_style: str


def classify(markdown: str) -> ClassificationResult:
    if not markdown or not markdown.strip():
        return ClassificationResult(
            is_rfp=False,
            reason="The document produced no readable text after conversion.",
            document_style="not_applicable",
        )

    result = llm_client.call_structured(
        system_prompt=_SYSTEM_PROMPT,
        user_prompt=f"Document (Markdown):\n\n{markdown}",
    )

    is_rfp = bool(result.get("is_rfp"))
    reason = str(result.get("reason") or "").strip() or "No reason provided by the classifier."
    document_style = str(result.get("document_style") or "not_applicable").strip().lower()
    if document_style not in ("formal", "informal", "not_applicable"):
        document_style = "not_applicable"

    return ClassificationResult(is_rfp=is_rfp, reason=reason, document_style=document_style)
