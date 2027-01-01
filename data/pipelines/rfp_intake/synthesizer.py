"""The synthesizer — consolidates every department's key_aspects/
open_questions into one handoff for Sales/Marketing (§4: "El synthesizer
consolida un resumen para Ventas que indique qué preguntar y a qué
departamento o interlocutor.").

Deterministic, no LLM call: a synthesizer that re-summarizes with another
model call risks softening or dropping a department's open question. This
pipeline treats the handoff as a faithful structural merge of what the
workers already produced, not a new piece of generated prose — the
"summary for sales" is assembled from the real per-department data, never
invented.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .metadata import RfpMetadata
from .workers import DepartmentWorkerResult


@dataclass(frozen=True)
class OpenQuestionForDepartment:
    department_id: str
    questions: list[str]


@dataclass(frozen=True)
class SynthesizedHandoff:
    departments_involved: list[str]
    summary: str
    open_questions_by_department: list[OpenQuestionForDepartment]


def synthesize(
    metadata: RfpMetadata,
    department_results: list[DepartmentWorkerResult],
) -> SynthesizedHandoff:
    departments_involved = [r.department_id for r in department_results]

    open_by_dept = [
        OpenQuestionForDepartment(department_id=r.department_id, questions=r.open_questions)
        for r in department_results
        if r.open_questions
    ]

    summary_lines = [
        f"RFP de {metadata.client_name or 'cliente sin identificar'}"
        + (f" — {metadata.service_type}" if metadata.service_type else ""),
        f"Alcance: {metadata.scope or 'no especificado en el documento'}.",
        f"Presupuesto: {metadata.budget_range or 'no especificado'}. "
        f"Fecha límite: {metadata.deadline or 'no especificada'}.",
        f"Departamentos involucrados: {', '.join(departments_involved)}.",
    ]
    if metadata.missing_figures:
        summary_lines.append(
            "Cifras faltantes en el documento original: " + ", ".join(metadata.missing_figures) + "."
        )
    if open_by_dept:
        summary_lines.append("Preguntas pendientes por departamento:")
        for item in open_by_dept:
            summary_lines.append(f"  - {item.department_id}: " + "; ".join(item.questions))
    else:
        summary_lines.append("Ningún departamento reportó preguntas pendientes.")

    return SynthesizedHandoff(
        departments_involved=departments_involved,
        summary="\n".join(summary_lines),
        open_questions_by_department=open_by_dept,
    )
