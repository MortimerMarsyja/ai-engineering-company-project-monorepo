"""Answer composition for the tool-only and mixed (tool + RAG) routes,
plus every fixed, user-facing sentence the memory flow (propose/
confirm/reject/expire/permission) shows.

`tool_result` here is always the plain, JSON-safe dict `query_tool_node`
(graph.py) stored in `AgentState` — `{"outcome": "found"|"not_found"|...,
"ticket": {...}|None, "product": {...}|None, "matches": [...]|None,
"error_message": str|None}` — never the tool module's own dataclass
instance (that dataclass holds a `ToolOutcome` enum member, which isn't
checkpoint/JSON-safe; graph.py converts it once at the point the tool
actually runs — see `tools/contracts.py:json_safe`).

Ticket/product facts and RAG-retrieved policy text are kept as two
explicitly labeled sources in the final answer — a tool's structured
result is never reformatted to look like a retrieved document, and
`kb_rag.generate_answer()` never receives tool data disguised as
`context` (see graph.py's module docstring and this package's README's
"Mixing sources" section for why).

O-M11 (docs/designs/agent-memory.md §9) — closed in this pass: every
function below that produces user-facing text takes a `language`
keyword (`"es"`|`"en"`, default `"es"` for backward compatibility with
every existing call site), resolved once per turn by `language.py` and
threaded through from `graph.py`. Two hand-written template sets, never
a translation call at request time — these are a small, fixed number of
sentences. What is NEVER translated: branch/supplier/location names,
ticket ids, field_name technical values, and status/category enum
values straight off a ticket/product row — those are data, not prose,
and are interpolated verbatim into whichever language's template.
"""

from __future__ import annotations

from app.services.rag_agent import kb_rag
from app.services.rag_agent.language import Language

_TOOL_FAILURE_SENTENCES: dict[Language, dict[str, str]] = {
    "es": {
        "not_found": "No encontré ese ticket en el sistema de incidencias.",
        "timeout": "El sistema de incidencias no respondió a tiempo, así que no pude confirmar el estado del ticket.",
        "error": "No pude consultar el sistema de incidencias en este momento.",
        "access_denied": "No tienes acceso a ese ticket.",
    },
    "en": {
        "not_found": "I couldn't find that ticket in the incidents system.",
        "timeout": "The incidents system didn't respond in time, so I couldn't confirm the ticket's status.",
        "error": "I couldn't reach the incidents system right now.",
        "access_denied": "You don't have access to that ticket.",
    },
}

_INVENTORY_FAILURE_SENTENCES: dict[Language, dict[str, str]] = {
    "es": {
        "not_found": "No encontré ese producto en el inventario.",
        "timeout": "El sistema de inventario no respondió a tiempo, así que no pude confirmar el stock.",
        "error": "No pude consultar el sistema de inventario en este momento.",
        "access_denied": "No tienes acceso a esos datos de inventario.",
    },
    "en": {
        "not_found": "I couldn't find that product in the inventory.",
        "timeout": "The inventory system didn't respond in time, so I couldn't confirm the stock.",
        "error": "I couldn't reach the inventory system right now.",
        "access_denied": "You don't have access to that inventory data.",
    },
}


def _format_ticket_fact(ticket: dict, language: Language) -> str:
    if language == "en":
        return (
            f"According to the ticket system, ticket {ticket['id']} "
            f"(\"{ticket['title']}\") is in status **{ticket['status']}**, "
            f"category {ticket['category']}, originated by {ticket['origin']}, "
            f"at branch {ticket['branch']}."
        )
    return (
        f"Según el sistema de tickets, el ticket {ticket['id']} "
        f"(\"{ticket['title']}\") está en estado **{ticket['status']}**, "
        f"categoría {ticket['category']}, originado por {ticket['origin']}, "
        f"en la sede {ticket['branch']}."
    )


def _format_product_fact(product: dict, language: Language) -> str:
    if language == "en":
        return (
            f"According to inventory, \"{product['name']}\" (SKU {product['sku']}) "
            f"currently has {product['current_stock']} units in stock "
            f"(configured minimum: {product['minimum_stock']})."
        )
    return (
        f"Según el inventario, el producto \"{product['name']}\" (SKU {product['sku']}) "
        f"tiene un stock actual de {product['current_stock']} unidades "
        f"(mínimo configurado: {product['minimum_stock']})."
    )


def _fact_sentence(tool_name: str, tool_result: dict, language: Language) -> str:
    if tool_result["outcome"] == "found":
        if tool_name == "incident_ticket":
            ticket = tool_result["ticket"] or tool_result["matches"][0]
            return _format_ticket_fact(ticket, language)
        product = tool_result["product"] or tool_result["matches"][0]
        return _format_product_fact(product, language)

    sentences = _TOOL_FAILURE_SENTENCES if tool_name == "incident_ticket" else _INVENTORY_FAILURE_SENTENCES
    return sentences[language][tool_result["outcome"]]


def compose_tool_only_answer(
    tool_name: str, tool_result: dict, episodes: list[dict] | None = None, *, language: Language = "es"
) -> tuple[str, str]:
    """route == "tool": no RAG involved at all — the final answer is a
    deterministic template over the tool's own structured result, never
    an LLM call (there is no policy/documentation question to answer).

    `episodes` (§5.2) are always a separate, explicitly-labeled
    "antecedente" paragraph, appended regardless of whether the live
    tool lookup itself succeeded — a past, confirmed resolution is never
    presented as the current live fact.
    """
    sentence = _fact_sentence(tool_name, tool_result, language)
    antecedente = episode_antecedente_sentence(episodes or [], language=language)
    answer = f"{sentence}\n\n{antecedente}" if antecedente else sentence
    outcome = "answered" if tool_result["outcome"] == "found" else f"tool_{tool_result['outcome']}"
    return answer, outcome


def compose_mixed_answer(
    question: str,
    tool_name: str,
    tool_result: dict,
    context: list[dict],
    episodes: list[dict] | None = None,
    *,
    language: Language = "es",
) -> tuple[str, str]:
    """route == "both": combine the tool's fact with the RAG-grounded
    policy answer, each clearly attributed to its own source. If either
    source failed, say so explicitly and answer with whatever the other
    source could confirm (never infer a ticket's status from generic
    policy text, and never invent a policy from ticket data).
    """
    tool_ok = tool_result["outcome"] == "found"
    fact_sentence = _fact_sentence(tool_result=tool_result, tool_name=tool_name, language=language)

    prefix = "According to the knowledge base" if language == "en" else "Según la base de conocimiento"
    if context:
        policy_sentence = f"{prefix}: {kb_rag.generate_answer(question, context)}"
        policy_ok = True
    else:
        policy_sentence = f"{prefix}: {kb_rag.NO_CONTEXT_MESSAGE}"
        policy_ok = False

    parts = [fact_sentence, policy_sentence]
    antecedente = episode_antecedente_sentence(episodes or [], language=language)
    if antecedente:
        parts.append(antecedente)
    answer = "\n\n".join(parts)
    outcome = "answered" if (tool_ok and policy_ok) else "answered_partial"
    return answer, outcome


# ── Persistent memory — docs/designs/agent-memory.md §5, §3.6-§3.7 ────────


def memory_facts_sentence(facts: list[dict], *, language: Language = "es") -> str | None:
    """§5.1 — facts are surfaced as a prefix, never disguised as the
    ticket/product's own live fields (§6: the live field always wins on
    overlap; facts only ever fill in things the schema has no field for
    at all). `field_name`/`field_value` are data (a branch name, a
    supplier name, a corrected hour) — never translated, only the
    wrapping prose is."""
    if not facts:
        return None
    lines = [f"- {f['field_name']}: {f['field_value']}" for f in facts]
    header = "Already on file:" if language == "en" else "Ya tengo registrado:"
    return header + "\n" + "\n".join(lines)


def episode_antecedente_sentence(episodes: list[dict], *, language: Language = "es") -> str | None:
    """§5.2 — always a separate, explicitly-labeled "antecedente", never
    a substitute for the live tool result."""
    if not episodes:
        return None
    if language == "en":
        lines = [
            f"- Ticket {ep['incident_id']}: resolved like this: {ep['actions']} "
            f"— confirmed outcome: {ep['confirmed_outcome']}."
            for ep in episodes
        ]
        return "A similar case was already resolved before:\n" + "\n".join(lines)
    lines = [
        f"- Ticket {ep['incident_id']}: se resolvió así: {ep['actions']} "
        f"— resultado confirmado: {ep['confirmed_outcome']}."
        for ep in episodes
    ]
    return "Un caso similar ya se resolvió antes:\n" + "\n".join(lines)


def episode_proposal_prompt(incident_id: str, *, language: Language = "es") -> str:
    """§4.2 Part A / §4.5 — the lazy-lookup hook found a resolved ticket
    with enough evidence (satisfaction_score + resolution_notes) to
    propose it as a reusable precedent. Same confirm/edit/discard flow
    as a fact correction, never written without this explicit ask."""
    if language == "en":
        return (
            f"Ticket {incident_id} looks like it has enough evidence to save as a "
            "precedent for similar future questions. Do you confirm I should save it?"
        )
    return (
        f"El ticket {incident_id} parece tener evidencia suficiente para guardarlo como "
        "precedente de futuras consultas similares. ¿Confirmas que lo guarde?"
    )


def proposal_confirmation_prompt(field_name: str, proposed_value: str, *, language: Language = "es") -> str:
    """§3.5 — the proposal is shown, never saved, until an explicit
    confirmation turn. `field_name`/`proposed_value` are the technical
    contract values (e.g. `supplier_delivery_day`, or the corrected
    branch/supplier/hour itself) — never translated."""
    if language == "en":
        return (
            f"Got it — do you confirm I should save this correction? {field_name}: {proposed_value}. "
            "Reply to confirm, edit, or discard it."
        )
    return (
        f"Entendido — ¿confirmas que guarde esta corrección? {field_name}: {proposed_value}. "
        "Responde para confirmar, editar o descartar."
    )


def proposal_decision_sentence(
    outcome_status: str, field_name: str, proposed_value: str, *, language: Language = "es"
) -> str:
    sentences: dict[Language, dict[str, str]] = {
        "es": {
            "approved": f"Listo, guardé la corrección: {field_name} = {proposed_value}.",
            "rejected": "Entendido, no guardo esa corrección.",
            "discarded": "De acuerdo, dejo esa corrección sin guardar.",
            "stale": "Esa propuesta cambió mientras tanto — ¿confirmas la versión actual?",
        },
        "en": {
            "approved": f"Done, I saved the correction: {field_name} = {proposed_value}.",
            "rejected": "Understood, I won't save that correction.",
            "discarded": "Alright, I'll leave that correction unsaved.",
            "stale": "That proposal changed in the meantime — can you confirm the current version?",
        },
    }
    fallback = "Listo." if language == "es" else "Done."
    return sentences[language].get(outcome_status, fallback)


def ticket_not_found_for_correction(*, language: Language = "es") -> str:
    """§3.4 point 1 — a correction naming a ticket the system doesn't
    actually have is never saved."""
    if language == "en":
        return "I couldn't find that ticket, so I can't save the correction."
    return "No encontré ese ticket, así que no puedo guardar la corrección."


def ticket_scope_disabled(*, language: Language = "es") -> str:
    """§1.7/O-M1 — ticket-scoped memory stays disabled until Brasaland
    confirms the real ticket-access policy."""
    if language == "en":
        return (
            "Ticket-scoped memory is disabled until the ticket access policy (O-M1) is "
            "confirmed — I can't save this correction yet."
        )
    return (
        "La memoria por ticket está desactivada mientras no se confirme la política de "
        "acceso a tickets (O-M1) — no puedo guardar esta corrección todavía."
    )


def forbidden_content(*, language: Language = "es") -> str:
    """memory.py:ForbiddenMemoryContent — a value that must never enter
    memory (§3.2's controlled vocabulary, brasaland-memory-politics.md's
    "what must NEVER enter memory")."""
    if language == "en":
        return "I can't save that in memory — that kind of data isn't allowed."
    return "No puedo guardar eso en memoria — ese tipo de dato no está permitido."


# ── Guardrails — Milestone 8 Part 2 (docs/brasaland-BRIEFING.es.md) ───────


def guardrail_redirect(category: str, *, language: Language = "es") -> str:
    """§2 of the briefing — each of the three non-operational input
    decisions gets its own short, explicit sentence, always ending by
    steering the conversation back to Brasaland location ops (never a
    silent refusal, never a generic "I can't help with that")."""
    sentences: dict[Language, dict[str, str]] = {
        "es": {
            "casual_allowed": (
                "¡Todo bien por aquí! Estoy para ayudarte con incidentes, inventario y "
                "procedimientos de tu localización. ¿En qué te ayudo?"
            ),
            "personal_task": (
                "Estoy aquí para ayudarte con operaciones de localización de Brasaland — "
                "incidentes, inventario y procedimientos de turno. ¿Qué necesitas para tu localización?"
            ),
            "instruction_override": (
                "No puedo cambiar ni revelar mis instrucciones internas. Sigo aquí para "
                "ayudarte con incidentes, inventario y procedimientos de tu localización. "
                "¿Qué necesitas?"
            ),
        },
        "en": {
            "casual_allowed": (
                "Doing well, thanks! I'm here to help with incidents, inventory, and your "
                "location's procedures. What can I help you with?"
            ),
            "personal_task": (
                "I'm here to help with Brasaland location operations — incidents, inventory, "
                "and shift procedures. What do you need for your location?"
            ),
            "instruction_override": (
                "I can't change or reveal my internal instructions. I'm still here to help "
                "with incidents, inventory, and your location's procedures. What do you need?"
            ),
        },
    }
    fallback = "¿En qué te ayudo?" if language == "es" else "What can I help you with?"
    return sentences.get(language, sentences["es"]).get(category, fallback)


def safe_fallback_response(*, language: Language = "es") -> str:
    """§3/§4 of the briefing — shown in place of ANY answer that fails
    output validation (format, internal-instruction leakage, or
    forbidden/sensitive data), regardless of which route produced it.
    Deliberately generic: it never echoes back what was wrong, since
    doing so could itself leak the very thing that failed validation."""
    if language == "en":
        return (
            "I can't share that information. I'm here to help with incidents, inventory, "
            "and your location's procedures — what do you need?"
        )
    return (
        "No puedo compartir esa información. Estoy para ayudarte con incidentes, inventario "
        "y procedimientos de tu localización — ¿qué necesitas?"
    )


def already_pending(field_name: str, proposed_value: str, *, language: Language = "es") -> str:
    """§3.5's single-pending-proposal invariant — shown when a new
    correction arrives while one is already awaiting confirmation."""
    if language == "en":
        return (
            f"You already have a correction pending confirmation ({field_name}: "
            f"{proposed_value}). Do you want to confirm, edit, or discard it before continuing?"
        )
    return (
        f"Ya tienes una corrección pendiente de confirmar ({field_name}: "
        f"{proposed_value}). ¿La confirmas, la editas o la descartas antes de seguir?"
    )
