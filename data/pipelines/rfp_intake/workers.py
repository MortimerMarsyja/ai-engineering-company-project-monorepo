"""Department workers — §4 of the briefing: each active department
receives shared metadata + the full Markdown (this pipeline has no
per-department chunk-retrieval step; every worker sees the whole document
and is instructed to extract only what's relevant to its own area — a
deliberate simplification over a real extractive-retrieval step, noted in
docs/designs/rfp-intake.md) and produces `key_aspects` plus
`open_questions`, strictly distinguishing data actually stated in the RFP
from gaps it must flag rather than invent (§2.3, §4).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import llm_client
from .config import DEPARTMENTS_BY_ID

_SYSTEM_PROMPT_TEMPLATE = """\
You are the {department_name} department's analyst at Brasaland \
({owner}), reviewing an incoming B2B RFP (already converted to Markdown) \
to extract what your department specifically needs to evaluate it.

Your department's role: {contributes}

Extract ONLY what the document actually states that is relevant to your \
department — never invent a number, date, capacity, or commitment that \
isn't in the document. If something your department would need to know \
is NOT stated (a volume, a date, a budget figure, a capacity requirement, \
etc.), list it as an open question rather than guessing or omitting it \
silently.

Respond with this exact JSON shape:
{{
  "key_aspects": ["short factual statement grounded in the document", ...],
  "open_questions": ["short question naming exactly what's missing", ...]
}}
"""


@dataclass(frozen=True)
class DepartmentWorkerResult:
    department_id: str
    key_aspects: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)


def run_department_worker(
    department_id: str,
    markdown: str,
    metadata_summary: str,
) -> DepartmentWorkerResult:
    department = DEPARTMENTS_BY_ID.get(department_id)
    if department is None:
        raise ValueError(f"Unknown department_id: {department_id!r}")

    system_prompt = _SYSTEM_PROMPT_TEMPLATE.format(
        department_name=department.name,
        owner=department.owner,
        contributes=department.contributes,
    )
    user_prompt = (
        f"Shared RFP metadata:\n{metadata_summary}\n\n"
        f"Full RFP document (Markdown):\n\n{markdown}"
    )

    result = llm_client.call_structured(system_prompt=system_prompt, user_prompt=user_prompt)

    key_aspects = [str(k).strip() for k in (result.get("key_aspects") or []) if str(k).strip()]
    open_questions = [str(q).strip() for q in (result.get("open_questions") or []) if str(q).strip()]

    return DepartmentWorkerResult(
        department_id=department_id,
        key_aspects=key_aspects,
        open_questions=open_questions,
    )
