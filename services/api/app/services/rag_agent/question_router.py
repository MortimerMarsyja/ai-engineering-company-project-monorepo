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

from app.models.schemas import LOCATIONS_BY_CITY
from app.services.rag_agent.tools.incident_ticket import TicketQueryArgs
from app.services.rag_agent.tools.inventory import InventoryQueryArgs

Route = Literal["rag", "tool", "both", "clarify", "correct"]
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

# docs/designs/agent-memory.md §3.4 point 2 — a new, deliberately
# conservative route: an explicit correction, never inferred from a
# plain statement. Same philosophy as the other word lists above: a
# false negative just means no proposal gets created (safe — the
# question falls through to the ordinary rag/tool/clarify routes
# instead); a false positive only reaches a confirmation step (§3.5-§3.9),
# never a silent write.
#
# O-M11 (closed in this pass): English equivalents added alongside the
# Spanish ones — before this, an unambiguous English correction naming a
# real ticket ("actually it's X", "that's wrong") never routed to
# `correct` at all, the narrower half of the bilingual gap
# brasaland-memory-politics.md's "Company constraints" requires closed
# (the broader half — compose.py's user-facing text — closes separately,
# see language.py).
_CORRECTION_INTENT_WORDS = (
    "corrige",
    "corrección",
    "correccion",
    "en realidad es",
    "el dato correcto es",
    "no es correcto",
    "eso está mal",
    "eso esta mal",
    "correct",
    "actually it's",
    "actually it is",
    "the correct info is",
    "that's wrong",
    "that is wrong",
    "that's not right",
    "that is not right",
)

# docs/company-knowledge-base/brasaland-memory-politics.md (Milestone 8
# Part 1): "recurring operational corrections per location" — real
# opening/closing hours, specific supplier delivery days, local
# exceptions — have NO ticket at all, unlike every other correction this
# router recognizes. A "valid sucursal" is validated against Brasaland's
# own real, known locations (app.models.schemas.LOCATIONS_BY_CITY, 14
# total) — never a free-text branch name taken on faith — so this route
# structurally cannot fire for an unrecognized location.
_VALID_BRANCH_NAMES: frozenset[str] = frozenset(
    name for names in LOCATIONS_BY_CITY.values() for name in names
)

# Deliberately broad, same conservative-but-forgiving philosophy as every
# other word list in this module (§3.4 point 2 of the design doc): a
# false negative just means the correction falls through to `clarify`/
# `rag` instead (safe); a false positive only reaches a confirmation
# step (§3.5-§3.9), never a silent write — so this list errs toward
# recognizing an operational-fact pattern rather than under-matching it.
_BRANCH_OPERATIONAL_INTENT_WORDS = (
    "proveedor",
    "entrega",
    "entregan",
    "reparto",
    "horario",
    "cierra",
    "abre",
    "excepci",  # excepción/excepcion
    "supplier",
    "delivers",
    "delivery",
    "closes",
    "opens",
    "hours",
    "schedule",
)


def find_branch_mention(text: str) -> str | None:
    """Returns the first recognized Brasaland location name mentioned in
    `text` (case-insensitive substring match against the real, known
    location list), or None. Used both to route a branch-scoped
    correction (§3.1/§3.3, revised) and to recall branch-scoped facts
    for an ordinary later question that happens to name the same
    location (`graph.py:load_memory_node`)."""
    normalized = text.lower()
    for name in _VALID_BRANCH_NAMES:
        if name.lower() in normalized:
            return name
    return None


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


_CLARIFICATIONS: dict[str, dict[str, str]] = {
    "correction_needs_ticket": {
        "es": "Para guardar una corrección necesito el ticket al que corresponde (formato BRS-XXXXXX). ¿Puedes indicármelo?",
        "en": "To save a correction I need the ticket it corresponds to (format BRS-XXXXXX). Can you give it to me?",
    },
    "invalid_ticket_id": {
        "es": "No pude validar el identificador de ticket detectado. ¿Puedes confirmarlo en formato BRS-XXXXXX?",
        "en": "I couldn't validate the ticket identifier I detected. Can you confirm it in BRS-XXXXXX format?",
    },
    "ticket_needs_id": {
        "es": "Para consultar tu ticket necesito su identificador (formato BRS-XXXXXX). ¿Puedes indicármelo?",
        "en": "To look up your ticket I need its identifier (format BRS-XXXXXX). Can you give it to me?",
    },
    "confirm_product_id": {
        "es": "¿Puedes confirmar el identificador numérico del producto?",
        "en": "Can you confirm the product's numeric identifier?",
    },
    "confirm_sku": {
        "es": "¿Puedes confirmar el SKU del producto?",
        "en": "Can you confirm the product's SKU?",
    },
    "inventory_needs_identifier": {
        "es": "Para consultar el inventario necesito el nombre, SKU o ID del producto. ¿Puedes indicármelo?",
        "en": "To look up inventory I need the product's name, SKU, or ID. Can you give it to me?",
    },
}


def _clarification(key: str, language: str) -> str:
    return _CLARIFICATIONS[key].get(language, _CLARIFICATIONS[key]["es"])


def classify(question: str, *, language: str = "es") -> RouteDecision:
    """Classify an already-validated (non-empty) question. Never raises —
    an ambiguous or malformed signal degrades to `clarify` or the safe
    `rag` default, never to a guessed tool call.

    `language` (O-M11, docs/designs/agent-memory.md §9) only affects the
    TEXT of a `clarify` decision's sentence — never the routing/signal
    logic itself, which already recognizes both languages' trigger words
    on their own merits (see `_CORRECTION_INTENT_WORDS`,
    `_BRANCH_OPERATIONAL_INTENT_WORDS` above)."""
    text = _normalize(question)

    ticket_id_match = _TICKET_ID_PATTERN.search(question)
    mentions_policy = _contains_any(text, _POLICY_INTENT_WORDS)
    mentions_correction = _contains_any(text, _CORRECTION_INTENT_WORDS)

    # Branch-scoped operational correction — checked BEFORE the
    # ticket-correction branch below, and only when no ticket id was
    # found: a message naming both a ticket and a recognized location
    # is a ticket-scoped correction (the existing, unchanged path), not
    # this new scope. See docs/designs/agent-memory.md §3.1/§3.3/§3.4
    # (revised) for why this scope type has no ticket-evidence bar.
    if not ticket_id_match:
        branch_match = find_branch_mention(text)
        if branch_match is not None and _contains_any(text, _BRANCH_OPERATIONAL_INTENT_WORDS):
            return RouteDecision(
                route="correct", tool_args={"branch": branch_match, "correction_text": question}
            )

    if mentions_correction:
        if not ticket_id_match:
            return RouteDecision(
                route="clarify",
                clarification=_clarification("correction_needs_ticket", language),
            )
        raw_id = ticket_id_match.group(0)
        matched_id = raw_id.upper() if raw_id.upper().startswith("BRS-") else raw_id.lower()
        return RouteDecision(
            route="correct",
            tool_args={"ticket_id": matched_id, "correction_text": question},
        )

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
                clarification=_clarification("invalid_ticket_id", language),
            )
        route: Route = "both" if mentions_policy else "tool"
        return RouteDecision(route=route, tool_name="incident_ticket", tool_args=args.model_dump())

    if _contains_any(text, _TICKET_INTENT_WORDS):
        return RouteDecision(
            route="clarify",
            clarification=_clarification("ticket_needs_id", language),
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
                    clarification=_clarification("confirm_product_id", language),
                )
            return RouteDecision(route="tool", tool_name="inventory", tool_args=args.model_dump())
        if sku_match:
            try:
                args = InventoryQueryArgs(sku=sku_match.group(1).upper())
            except ValidationError:
                return RouteDecision(
                    route="clarify", clarification=_clarification("confirm_sku", language)
                )
            return RouteDecision(route="tool", tool_name="inventory", tool_args=args.model_dump())
        return RouteDecision(
            route="clarify",
            clarification=_clarification("inventory_needs_identifier", language),
        )

    return RouteDecision(route="rag")
