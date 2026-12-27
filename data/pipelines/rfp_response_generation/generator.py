"""Department proposal-section generator — §2 of the user's message.

One call per attempt (first draft, or a feedback-corrected revision).
Receives ONLY its own department's key_aspects/open_questions from
Part 1's handoff — never the other departments' data, never the
original PDF/Markdown (Part 1's output is the sole input, per §1's
"Comprueba que Parte 2 funciona aunque el PDF original no esté
disponible").

Knowledge-base (RAG) access is OPTIONAL per the user's message and is
NOT used here: this generator drafts from the handoff's key_aspects
alone. Grounding a section in e.g. the allergen/menu docs would need a
retrieval call this pipeline does not make — documented as a known
simplification in docs/designs/rfp-response-generation.md, not a hidden
omission.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import llm_client
from .config import DEPARTMENT_NAMES

_SYSTEM_PROMPT_TEMPLATE = """\
You are writing the {department_name} department's section of a B2B \
economic proposal for Brasaland, responding to an accepted RFP.

You will be given your department's key aspects (facts already \
confirmed from the RFP) and open questions (things the RFP never \
stated). Write ONLY your department's section — not the whole proposal.

Hard rules, no exceptions:
- Never invent a price, volume, date, or commitment that is not given to \
you in key_aspects. If a figure is unknown (it appears in \
open_questions), say so in the section text instead of guessing a \
number, OR omit that figure and list it under pending_validation.
- If your section states ANY price, express it in BOTH COP and USD.
- Your section must literally include, once each, these three brand \
pillar phrases (verbatim, in Spanish, Brasaland's own wording): \
"calidad consistente", "experiencia cálida", "velocidad de servicio".
- Never promise a setup/delivery/installation time under 10 business \
days ("días hábiles").
- Never mention a competitor's name.
- Your section must state the offer's validity period: "válido por 30 \
días" (30 days from issuance).
- If you were given feedback from a previous attempt, fix EXACTLY what \
it names — do not rewrite unrelated parts of the section.

Respond with this exact JSON shape:
{{
  "body": "the full section text, in Spanish, markdown-formatted",
  "confirmed_items": ["short statement of a fact used, grounded in key_aspects", ...],
  "pending_validation": ["short restatement of an open_question this section could not resolve", ...]
}}
"""

_USER_PROMPT_TEMPLATE = """\
Department key aspects (confirmed facts from the RFP):
{key_aspects}

Department open questions (NOT stated in the RFP — never invent these):
{open_questions}
{feedback_block}"""


@dataclass(frozen=True)
class SectionDraft:
    department_id: str
    body: str
    confirmed_items: list[str] = field(default_factory=list)
    pending_validation: list[str] = field(default_factory=list)


def generate_section_draft(
    department_id: str,
    *,
    key_aspects: list[str],
    open_questions: list[str],
    feedback: str | None = None,
    previous_body: str | None = None,
) -> SectionDraft:
    department_name = DEPARTMENT_NAMES.get(department_id, department_id)
    system_prompt = _SYSTEM_PROMPT_TEMPLATE.format(department_name=department_name)

    feedback_block = ""
    if feedback:
        feedback_block = (
            f"\nThis is a REVISION. Your previous draft was:\n{previous_body}\n\n"
            f"Feedback from the evaluator — fix exactly this and nothing else:\n{feedback}\n"
        )

    user_prompt = _USER_PROMPT_TEMPLATE.format(
        key_aspects="\n".join(f"- {item}" for item in key_aspects) or "(none)",
        open_questions="\n".join(f"- {item}" for item in open_questions) or "(none)",
        feedback_block=feedback_block,
    )

    result = llm_client.call_structured(system_prompt=system_prompt, user_prompt=user_prompt)

    body = str(result.get("body") or "").strip()
    confirmed_items = [str(x).strip() for x in (result.get("confirmed_items") or []) if str(x).strip()]
    pending_validation = [str(x).strip() for x in (result.get("pending_validation") or []) if str(x).strip()]

    return SectionDraft(
        department_id=department_id,
        body=body,
        confirmed_items=confirmed_items,
        pending_validation=pending_validation,
    )
