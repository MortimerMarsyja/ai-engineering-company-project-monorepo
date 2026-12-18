"""classify_against_pending() — docs/designs/agent-memory.md §3.6.

A structured LLM call (not a question_router.py-style word list): the
input space here is genuinely open-ended free text ("sí, guárdalo", "no,
en realidad es X", "mejor dime qué hay en inventario"), unlike a
ticket-id regex. Uses the same 4Geeks LLM gateway (OpenAI-compatible
`/v1/chat/completions`) the knowledge-base-rag pipeline's own
generate_answer() calls — read directly from LLM_GATEWAY_BASE_URL/
LLM_GATEWAY_API_KEY here, rather than importing that pipeline's `config`
module (kb_rag.py's own docstring reserves that sys.path trick for
itself as "the only place services/api imports the knowledge-base-rag
pipeline" — this module doesn't need chunking/retrieval, only a chat
completion, so it talks to the gateway directly instead).
"""

from __future__ import annotations

import json
import logging
import os

import httpx

from dataclasses import dataclass

from app.services.rag_agent.memory import ProposalDecision

logger = logging.getLogger(__name__)

# docs/designs/agent-memory.md §3.3 — the controlled vocabulary corrections
# normalize into (§3.2's dedup note: "the same fact" is an exact match on
# field_name, so free-text phrasing must map onto one of these, never a
# new value per phrasing). Grows as real corrections are observed (O-M2/
# O-M3) — this is a deliberately small v1 starting set.
_FIELD_NAME_VOCAB = ("preferred_branch", "contact_phone", "customer_note", "other")

# §3.1/§3.3 (revised, Milestone 8 Part 1 audit) — the controlled
# vocabulary for scope_type='branch' facts: the three recurring-
# operational-fact shapes docs/company-knowledge-base/
# brasaland-memory-politics.md names explicitly ("real opening/closing
# hours, specific supplier delivery days, local exceptions to a standard
# procedure"). A branch correction that doesn't fit any of these is
# "other" — still recorded (it's still branch-scoped, still evidenced by
# a recognized location), never invented into a new vocabulary entry.
_BRANCH_FIELD_NAME_VOCAB = ("supplier_delivery_day", "operating_hours", "local_exception", "other")


@dataclass(frozen=True, slots=True)
class CorrectionDraft:
    field_name: str
    field_value: str
    scope_type: str  # 'ticket' or 'user' — §3.3's default is 'ticket' unless the text is clearly about the user themselves

_GATEWAY_MODEL = os.environ.get(
    "AGENT_PROPOSAL_CLASSIFIER_MODEL", "madrid-spain/openrouter/openai/gpt-6-luna"
)

_VALID_INTENTS = {"approve", "reject", "edit", "topic_change", "ambiguous"}


class ProposalClassifierError(RuntimeError):
    """A real gateway failure — never raised for "couldn't tell what the
    user meant", which is `ambiguous`/low confidence, a normal outcome."""


def _system_prompt() -> str:
    return (
        "You are classifying one chat message against a SPECIFIC pending proposal in a "
        "support/operations assistant. The proposal is a correction or an episode the system "
        "wants to save to memory, pending the user's explicit confirmation.\n\n"
        "Respond with a JSON object only, matching exactly this shape:\n"
        '{"intent": "approve"|"reject"|"edit"|"topic_change"|"ambiguous", '
        '"confidence": "high"|"low", "requested_changes": string or null, '
        '"additional_query": string or null}\n\n'
        "Rules:\n"
        "- approve: the message clearly confirms saving the proposal as shown.\n"
        "- reject: the message clearly says the proposal is wrong / not to save it.\n"
        "- edit: the message proposes a different, corrected value — put that corrected value "
        "(not the whole sentence) in requested_changes.\n"
        "- topic_change: the message is about something else entirely, not a response to this "
        "proposal at all.\n"
        "- ambiguous: the message might be about the proposal but isn't clearly any of the above.\n"
        "- confidence: \"high\" only when the message unambiguously and explicitly addresses THIS "
        "exact proposal's content. Short, generic replies (\"sí\", \"no\", \"dale\", \"ok\") that "
        "could plausibly be about something else get confidence=\"low\", even if the most likely "
        "reading is approve/reject.\n"
        "- additional_query: if the message also asks something unrelated in the same breath "
        "(e.g. \"Sí, guárdalo. ¿Qué queda en inventario?\"), put that separate question here; "
        "otherwise null.\n"
        "- Never invent an intent outside the five listed. Never add any field not listed above."
    )


def classify_against_pending(message: str, pending_proposal: dict) -> ProposalDecision:
    base_url = os.environ.get("LLM_GATEWAY_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("LLM_GATEWAY_API_KEY", "")
    if not base_url or not api_key:
        raise ProposalClassifierError(
            "Missing LLM_GATEWAY_BASE_URL/LLM_GATEWAY_API_KEY — set these in the repo-root .env."
        )

    user_content = (
        f"Pending proposal: field_name={pending_proposal['field_name']!r}, "
        f"proposed_value={pending_proposal['proposed_value']!r}, "
        f"scope_type={pending_proposal['scope_type']!r}.\n\n"
        f"Incoming message: {message!r}"
    )
    messages = [
        {"role": "system", "content": _system_prompt()},
        {"role": "user", "content": user_content},
    ]

    try:
        response = httpx.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": _GATEWAY_MODEL,
                "messages": messages,
                "response_format": {"type": "json_object"},
            },
            timeout=30.0,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.error("Proposal classifier request failed with HTTP %s", exc.response.status_code)
        raise ProposalClassifierError(f"Classifier gateway returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        logger.error("Proposal classifier request could not reach the gateway: %s", type(exc).__name__)
        raise ProposalClassifierError("Could not reach the classifier gateway") from exc

    try:
        content = response.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except (KeyError, IndexError, ValueError) as exc:
        raise ProposalClassifierError("Classifier gateway returned an unexpected response shape") from exc

    intent = parsed.get("intent")
    if intent not in _VALID_INTENTS:
        # Never guess an invalid intent into an action — fail safe into
        # the reversible outcome (docs/designs/agent-memory.md §3.6).
        intent = "ambiguous"
    confidence = parsed.get("confidence") if parsed.get("confidence") in ("high", "low") else "low"

    decision = ProposalDecision(
        intent=intent,
        confidence=confidence,
        requested_changes=parsed.get("requested_changes"),
        additional_query=parsed.get("additional_query"),
    )

    # §3.6's confidence safeguard: under low confidence, approve/reject/
    # edit are never auto-applied — bias toward the reversible outcome
    # (topic_change, now routed to `discarded` — a lost, re-statable
    # correction, never a wrong value written or a valid one rejected).
    if decision.confidence == "low" and decision.intent in ("approve", "reject", "edit"):
        return ProposalDecision(
            intent="topic_change",
            confidence="low",
            requested_changes=None,
            additional_query=decision.additional_query,
        )
    return decision


def extract_correction(correction_text: str) -> CorrectionDraft:
    """Turns a correction-intent message (question_router.py's new
    `route="correct"`, §3.4 point 2) into a draft proposal: which field,
    what value, and whether it's about this ticket only or the user in
    general (§3.3 — defaults to 'ticket' unless the text is unambiguously
    about the user themselves, never guessed into the broader scope)."""
    base_url = os.environ.get("LLM_GATEWAY_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("LLM_GATEWAY_API_KEY", "")
    if not base_url or not api_key:
        raise ProposalClassifierError(
            "Missing LLM_GATEWAY_BASE_URL/LLM_GATEWAY_API_KEY — set these in the repo-root .env."
        )

    system_prompt = (
        "Extract the correction being made in this message. Respond with a JSON object only: "
        '{"field_name": one of ' + json.dumps(list(_FIELD_NAME_VOCAB)) + ", "
        '"field_value": string, "scope_type": "ticket"|"user"}.\n'
        "field_name must be exactly one of the listed values — use \"other\" if none fit, never "
        "invent a new one. scope_type is \"user\" ONLY if the message is unambiguously about the "
        "user themselves in a way that applies beyond this one ticket (e.g. their own contact "
        "info); default to \"ticket\" for anything about this specific case."
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": correction_text},
    ]
    try:
        response = httpx.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": _GATEWAY_MODEL,
                "messages": messages,
                "response_format": {"type": "json_object"},
            },
            timeout=30.0,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.error("Correction extraction request failed with HTTP %s", exc.response.status_code)
        raise ProposalClassifierError(f"Classifier gateway returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        logger.error("Correction extraction request could not reach the gateway: %s", type(exc).__name__)
        raise ProposalClassifierError("Could not reach the classifier gateway") from exc

    try:
        content = response.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except (KeyError, IndexError, ValueError) as exc:
        raise ProposalClassifierError("Classifier gateway returned an unexpected response shape") from exc

    field_name = parsed.get("field_name") if parsed.get("field_name") in _FIELD_NAME_VOCAB else "other"
    scope_type = "user" if parsed.get("scope_type") == "user" else "ticket"
    field_value = str(parsed.get("field_value", "")).strip()
    if not field_value:
        raise ProposalClassifierError("Classifier gateway returned an empty field_value")
    return CorrectionDraft(field_name=field_name, field_value=field_value, scope_type=scope_type)


def extract_branch_correction(correction_text: str, branch: str) -> CorrectionDraft:
    """§3.1/§3.3 (revised) — the branch-scoped sibling of
    `extract_correction()`: `branch` is already a validated, real
    location name (question_router.find_branch_mention() only matches
    Brasaland's own known locations — see that module), so this
    function's only job is mapping the correction onto
    `_BRANCH_FIELD_NAME_VOCAB`. `scope_type` is always 'branch' — never
    returned by the gateway, fixed by the caller, same reasoning as
    `extract_correction()` defaulting `scope_type` conservatively rather
    than trusting free text for it."""
    base_url = os.environ.get("LLM_GATEWAY_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("LLM_GATEWAY_API_KEY", "")
    if not base_url or not api_key:
        raise ProposalClassifierError(
            "Missing LLM_GATEWAY_BASE_URL/LLM_GATEWAY_API_KEY — set these in the repo-root .env."
        )

    system_prompt = (
        "Extract the recurring operational correction being made about one Brasaland location "
        f"({branch!r}) in this message. Respond with a JSON object only: "
        '{"field_name": one of ' + json.dumps(list(_BRANCH_FIELD_NAME_VOCAB)) + ", "
        '"field_value": string}.\n'
        "field_name must be exactly one of the listed values — use \"other\" if none fit, never "
        "invent a new one. field_value should be the corrected fact itself (e.g. the real delivery "
        "day, the real closing time, the local exception), not the whole sentence."
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": correction_text},
    ]
    try:
        response = httpx.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": _GATEWAY_MODEL,
                "messages": messages,
                "response_format": {"type": "json_object"},
            },
            timeout=30.0,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.error("Branch correction extraction request failed with HTTP %s", exc.response.status_code)
        raise ProposalClassifierError(f"Classifier gateway returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        logger.error("Branch correction extraction request could not reach the gateway: %s", type(exc).__name__)
        raise ProposalClassifierError("Could not reach the classifier gateway") from exc

    try:
        content = response.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except (KeyError, IndexError, ValueError) as exc:
        raise ProposalClassifierError("Classifier gateway returned an unexpected response shape") from exc

    field_name = parsed.get("field_name") if parsed.get("field_name") in _BRANCH_FIELD_NAME_VOCAB else "other"
    field_value = str(parsed.get("field_value", "")).strip()
    if not field_value:
        raise ProposalClassifierError("Classifier gateway returned an empty field_value")
    return CorrectionDraft(field_name=field_name, field_value=field_value, scope_type="branch")
