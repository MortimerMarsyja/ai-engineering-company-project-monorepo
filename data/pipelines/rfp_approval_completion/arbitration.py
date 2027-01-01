"""Conflict arbitration — §7 of docs/brasaland-BRIEFING-arbitraje.es.md.

"El arbitraje debe ser un nodo dedicado del grafo disparado por
contradicciones detectables en estado estructurado, no por agentes
negociando entre ellos." Every check here is a pure, deterministic
function over already-persisted structured state (compliance violations
Part 2's evaluator already computed, or a best-effort numeric read of a
section's own text) — never an LLM call, exactly like Part 2's rules.py
compliance checks.

Each of the three triggers below is fully defined by the briefing
(trigger id, condition, fixed arbiter, resolution rule) — none of them is
PENDIENTE for a missing business rule. `check_cost_vs_feasibility`'s
*implementation* is a separate, explicitly flagged limitation (see its
docstring): extracting a cost/price-per-unit figure from LLM-authored
free text is inherently best-effort, unlike `check_setup_sla_breach`,
which reads a fact Part 2's compliance evaluator already computed
structurally.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import CEO_APPROVAL_THRESHOLD_USD, SETUP_SLA_RULE_ID

TriggerId = str  # "cost-vs-feasibility" | "setup-sla-breach" | "ceo-threshold"


@dataclass(frozen=True)
class ArbitrationTrigger:
    trigger_id: TriggerId
    arbiter: str
    reason: str
    affected_department_ids: tuple[str, ...]
    forced_feedback: str


def check_setup_sla_breach(sections_by_department: dict[str, dict]) -> ArbitrationTrigger | None:
    """§7 `setup-sla-breach`: any section's LATEST evaluation still
    carries a `min-setup-sla-10-days` compliance violation (§5: no
    setup/delivery promise under 10 business days). Reads the exact
    structured fact Part 2's compliance evaluator (rules.py's
    `check_min_setup_sla`) already produced — no re-parsing of prose
    here. Fixed arbiter: Felipe Guerrero (`operaciones`), per the
    briefing's own row."""
    affected = tuple(
        department_id
        for department_id, section in sections_by_department.items()
        if any(v["rule_id"] == SETUP_SLA_RULE_ID for v in section["evaluation"]["compliance"]["violations"])
    )
    if not affected:
        return None
    return ArbitrationTrigger(
        trigger_id="setup-sla-breach",
        arbiter="Felipe Guerrero",
        reason=(
            "Una o más secciones prometen montaje/entrega en menos de 10 días hábiles, "
            "violando la restricción de negocio §5."
        ),
        affected_department_ids=affected,
        forced_feedback="Corrige cualquier promesa de montaje/entrega a 10 días hábiles o más.",
    )


_AMOUNT_RE = re.compile(
    r"(?:USD|US\$|COP|\$)\s?([\d.,]+)\s*(?:por\s+(?:evento|cubierto|persona))",
    re.IGNORECASE,
)


def _extract_amount_per_unit(text: str) -> float | None:
    """Best-effort read of a "$X por evento/cubierto/persona" figure from
    LLM-authored free text.

    PENDIENTE DE VERIFICACIÓN (documented limitation, same honesty
    convention as Part 2's rules.py competitor-name placeholder): this is
    a best-effort regex over prose, not a structured field Part 2's
    generator emits — it takes the FIRST such figure found and does not
    reconcile COP vs. USD, multiple figures in the same section, or a
    figure expressed in words. A real implementation would need the
    generator to also emit a structured numeric field, which was out of
    scope for this pass (kept Part 2's already-shipped output contract
    unchanged)."""
    match = _AMOUNT_RE.search(text)
    if match is None:
        return None
    try:
        return float(match.group(1).replace(".", "").replace(",", "."))
    except ValueError:
        return None


def check_cost_vs_feasibility(sections_by_department: dict[str, dict]) -> ArbitrationTrigger | None:
    """§7 `cost-vs-feasibility`: `procurement`'s estimated cost-per-unit
    does not support `operaciones`' implied price-per-unit. See
    `_extract_amount_per_unit`'s docstring for this check's explicitly
    documented best-effort limitation. Fixed arbiter: Camila Ospina
    (marketing, dueña del ticket), per the briefing's own row."""
    procurement = sections_by_department.get("procurement")
    operaciones = sections_by_department.get("operaciones")
    if procurement is None or operaciones is None:
        return None

    cost = _extract_amount_per_unit(procurement["draft"]["body"])
    price = _extract_amount_per_unit(operaciones["draft"]["body"])
    if cost is None or price is None:
        return None
    if cost <= price:
        return None

    return ArbitrationTrigger(
        trigger_id="cost-vs-feasibility",
        arbiter="Camila Ospina",
        reason=(
            f"El costo estimado de procurement (~{cost:.0f}) supera el precio por evento/cubierto "
            f"implícito en operaciones (~{price:.0f})."
        ),
        affected_department_ids=("operaciones", "procurement"),
        forced_feedback="Sube el precio por evento/cubierto o reduce el alcance para que cubra el costo estimado.",
    )


def check_ceo_threshold(*, estimated_annual_value: float | None, ceo_required: bool, ceo_status: str) -> ArbitrationTrigger | None:
    """§7 `ceo-threshold`: the estimated annual value exceeds
    CEO_APPROVAL_THRESHOLD_USD and the CEO's approval is still pending.
    Fixed arbiter: Mariana Restrepo (CEO), per the briefing's own row.
    `ceo_required`/`ceo_status` are the service layer's own derived
    facts (see app/services/rfp_approval_completion.py), not recomputed
    here, to keep this a pure function of already-decided structured
    state."""
    if not ceo_required or ceo_status == "aprobado":
        return None
    if estimated_annual_value is None or estimated_annual_value <= CEO_APPROVAL_THRESHOLD_USD:
        return None
    return ArbitrationTrigger(
        trigger_id="ceo-threshold",
        arbiter="Mariana Restrepo",
        reason=(
            f"El valor anual estimado (~{estimated_annual_value:.0f} USD) supera "
            f"{CEO_APPROVAL_THRESHOLD_USD:.0f} USD y la aprobación de la CEO sigue pendiente."
        ),
        affected_department_ids=(),
        forced_feedback="Bloquea la síntesis final hasta que la CEO apruebe o rechace.",
    )


def detect_triggers(
    sections_by_department: dict[str, dict],
    *,
    estimated_annual_value: float | None,
    ceo_required: bool,
    ceo_status: str,
) -> list[ArbitrationTrigger]:
    triggers = [
        check_setup_sla_breach(sections_by_department),
        check_cost_vs_feasibility(sections_by_department),
        check_ceo_threshold(estimated_annual_value=estimated_annual_value, ceo_required=ceo_required, ceo_status=ceo_status),
    ]
    return [t for t in triggers if t is not None]
