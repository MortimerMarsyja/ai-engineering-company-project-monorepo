"""Answer composition for the tool-only and mixed (tool + RAG) routes.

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
"""

from __future__ import annotations

from app.services.rag_agent import kb_rag

_TOOL_FAILURE_SENTENCES = {
    "not_found": "No encontré ese ticket en el sistema de incidencias.",
    "timeout": "El sistema de incidencias no respondió a tiempo, así que no pude confirmar el estado del ticket.",
    "error": "No pude consultar el sistema de incidencias en este momento.",
    "access_denied": "No tienes acceso a ese ticket.",
}

_INVENTORY_FAILURE_SENTENCES = {
    "not_found": "No encontré ese producto en el inventario.",
    "timeout": "El sistema de inventario no respondió a tiempo, así que no pude confirmar el stock.",
    "error": "No pude consultar el sistema de inventario en este momento.",
    "access_denied": "No tienes acceso a esos datos de inventario.",
}


def _format_ticket_fact(ticket: dict) -> str:
    return (
        f"Según el sistema de tickets, el ticket {ticket['id']} "
        f"(\"{ticket['title']}\") está en estado **{ticket['status']}**, "
        f"categoría {ticket['category']}, originado por {ticket['origin']}, "
        f"en la sede {ticket['branch']}."
    )


def _format_product_fact(product: dict) -> str:
    return (
        f"Según el inventario, el producto \"{product['name']}\" (SKU {product['sku']}) "
        f"tiene un stock actual de {product['current_stock']} unidades "
        f"(mínimo configurado: {product['minimum_stock']})."
    )


def _fact_sentence(tool_name: str, tool_result: dict) -> str:
    if tool_result["outcome"] == "found":
        if tool_name == "incident_ticket":
            ticket = tool_result["ticket"] or tool_result["matches"][0]
            return _format_ticket_fact(ticket)
        product = tool_result["product"] or tool_result["matches"][0]
        return _format_product_fact(product)

    sentences = _TOOL_FAILURE_SENTENCES if tool_name == "incident_ticket" else _INVENTORY_FAILURE_SENTENCES
    return sentences[tool_result["outcome"]]


def compose_tool_only_answer(tool_name: str, tool_result: dict) -> tuple[str, str]:
    """route == "tool": no RAG involved at all — the final answer is a
    deterministic template over the tool's own structured result, never
    an LLM call (there is no policy/documentation question to answer).
    """
    if tool_result["outcome"] == "found":
        return _fact_sentence(tool_name, tool_result), "answered"
    return _fact_sentence(tool_name, tool_result), f"tool_{tool_result['outcome']}"


def compose_mixed_answer(question: str, tool_name: str, tool_result: dict, context: list[dict]) -> tuple[str, str]:
    """route == "both": combine the tool's fact with the RAG-grounded
    policy answer, each clearly attributed to its own source. If either
    source failed, say so explicitly and answer with whatever the other
    source could confirm (never infer a ticket's status from generic
    policy text, and never invent a policy from ticket data).
    """
    tool_ok = tool_result["outcome"] == "found"
    fact_sentence = _fact_sentence(tool_name, tool_result)

    if context:
        policy_sentence = f"Según la base de conocimiento: {kb_rag.generate_answer(question, context)}"
        policy_ok = True
    else:
        policy_sentence = f"Según la base de conocimiento: {kb_rag.NO_CONTEXT_MESSAGE}"
        policy_ok = False

    answer = f"{fact_sentence}\n\n{policy_sentence}"
    outcome = "answered" if (tool_ok and policy_ok) else "answered_partial"
    return answer, outcome
