"""Deterministic question router — decides RAG vs. tool vs. both vs.
clarification from the question text, before any retrieval or tool call
runs.

Rule-based, not an LLM call. The task brief allows either ("Si la decide
un LLM, usa una salida estructurada..." — the structured-output
requirement is conditional on an LLM making the call). A rule-based
router was chosen over adding a second LLM round-trip per question
because:

  1. It is deterministic — the offline trace evaluations
     (tests/pipelines/test_rag_agent_evaluations.py) can assert an exact
     route for a given question with no model-variance flakiness.
  2. It adds no extra LLM-gateway latency or cost per question beyond
     the ones the graph already needs for `generate_answer()`.
  3. The signals it needs are simple and stable: a ticket ID has one
     real format (`BRS-XXXXXX`, see incidents-context.md), and "does
     this also ask about a policy" is a coarse, safe-to-get-wrong signal
     (see `_mentions_policy_topic`'s docstring for why).

Its output is still validated exactly as the brief asks: `_classify`
never hands a tool node unvalidated arguments — `TicketQueryArgs`/
`InventoryQueryArgs` (both real pydantic models) are constructed here,
and a validation failure degrades to `clarify` rather than ever calling
a tool with guessed/incomplete arguments.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from app.services.rag_agent.tools.incident_ticket import TicketQueryArgs
from app.services.rag_agent.tools.inventory import InventoryQueryArgs

Route = Literal["rag", "tool", "both", "clarify"]
ToolName = Literal["incident_ticket", "inventory"]

# incidents-context.md: "ID único, formato BRS-XXXXXX" — the format every
# CSV-seeded (seed_incidents.py) incident uses. A ticket logged directly
# through POST /incidents instead gets a real uuid4 (see
# app/services/incidents.py:create_incident) — both are genuine primary
# keys in the same `incidents` table, so both patterns are matched here.
_TICKET_ID_PATTERN = re.compile(
    r"\bBRS-\d{6}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)

# Loose "this question is about a specific ticket" signal, used only when
# no ticket ID is present (to decide between "tool" and "clarify" — never
# changes whether a tool actually runs if no ID was ever given).
_TICKET_INTENT_WORDS = (
    "ticket",
    "incidente",
    "incidencia",
    "incident",
)

# Loose "this question also touches company policy/documentation" signal
# — coarse by design. A false negative here just routes "tool"-only
# instead of "both" (RAG would have added nothing but latency anyway for
# a pure ticket-status question). A false positive routes "both" instead
# of "tool"-only (harmless: retrieve() legitimately finds nothing above
# threshold, and compose_mixed_answer says so explicitly). Neither
# failure mode produces a wrong or fabricated answer — see this
# package's README's "Routing" section.
_POLICY_INTENT_WORDS = (
    "polít",  # política/políticas (stem, accent-insensitive below)
    "politic",  # policy/policies
    "procedimiento",
    "protocolo",
    "plazo",
    "resoluci",  # resolución/resolution
    "cobertura",
    "alerg",  # alérgeno/alergia/allergen/allergy
    "lealtad",
    "loyalty",
    "puntos",
    "proveedor",
    "supplier",
    "desperdicio",
    "waste",
)

_INVENTORY_INTENT_WORDS = ("stock", "inventario", "inventory", "existencias")
_PRODUCT_ID_PATTERN = re.compile(r"\bproduct(?:o)?\s*#?\s*(\d+)\b", re.IGNORECASE)
_SKU_PATTERN = re.compile(r"\bsku[\s:_-]*([a-z0-9][a-z0-9_-]{1,19})\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class RouteDecision:
    route: Route
    tool_name: ToolName | None = None
    tool_args: dict | None = None
    clarification: str | None = None


def _normalize(question: str) -> str:
    return question.lower()


def _contains_any(text: str, words: tuple[str, ...]) -> bool:
    return any(word in text for word in words)


def classify(question: str) -> RouteDecision:
    """Classify an already-validated (non-empty) question. Never raises —
    an ambiguous or malformed signal degrades to `clarify` or the safe
    `rag` default, never to a guessed tool call."""
    text = _normalize(question)

    ticket_id_match = _TICKET_ID_PATTERN.search(question)
    mentions_policy = _contains_any(text, _POLICY_INTENT_WORDS)

    if ticket_id_match:
        raw_id = ticket_id_match.group(0)
        # Normalize case only for the BRS-XXXXXX format — a uuid4 ticket
        # id must stay exactly as stored (lowercase), or the exact-match
        # lookup in get_incident_by_id() would never find it.
        matched_id = raw_id.upper() if raw_id.upper().startswith("BRS-") else raw_id.lower()
        try:
            args = TicketQueryArgs(ticket_id=matched_id)
        except ValidationError:
            return RouteDecision(
                route="clarify",
                clarification="No pude validar el identificador de ticket detectado. "
                "¿Puedes confirmarlo en formato BRS-XXXXXX?",
            )
        route: Route = "both" if mentions_policy else "tool"
        return RouteDecision(route=route, tool_name="incident_ticket", tool_args=args.model_dump())

    if _contains_any(text, _TICKET_INTENT_WORDS):
        return RouteDecision(
            route="clarify",
            clarification="Para consultar tu ticket necesito su identificador "
            "(formato BRS-XXXXXX). ¿Puedes indicármelo?",
        )

    if _contains_any(text, _INVENTORY_INTENT_WORDS):
        product_id_match = _PRODUCT_ID_PATTERN.search(text)
        sku_match = _SKU_PATTERN.search(text)
        if product_id_match:
            try:
                args = InventoryQueryArgs(product_id=int(product_id_match.group(1)))
            except ValidationError:
                return RouteDecision(
                    route="clarify",
                    clarification="¿Puedes confirmar el identificador numérico del producto?",
                )
            return RouteDecision(route="tool", tool_name="inventory", tool_args=args.model_dump())
        if sku_match:
            try:
                args = InventoryQueryArgs(sku=sku_match.group(1).upper())
            except ValidationError:
                return RouteDecision(
                    route="clarify", clarification="¿Puedes confirmar el SKU del producto?"
                )
            return RouteDecision(route="tool", tool_name="inventory", tool_args=args.model_dump())
        return RouteDecision(
            route="clarify",
            clarification="Para consultar el inventario necesito el nombre, SKU o ID del producto. "
            "¿Puedes indicármelo?",
        )

    return RouteDecision(route="rag")
