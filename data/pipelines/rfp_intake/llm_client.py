"""Shared structured-JSON LLM call for every agent in this pipeline
(classifier, metadata extractor, department workers, synthesizer).

Same httpx + OpenAI-compatible chat/completions call as
data/pipelines/knowledge-base-rag/generation.py's generate_answer(),
reused here instead of re-implemented, except this pipeline's agents all
need STRUCTURED output (accept/reject + reason, a metadata dict, a list
of key aspects) rather than free text — so this module adds: an explicit
"respond with ONLY a single JSON object, no prose" instruction, and
tolerant parsing that strips a ```json fenced block if the model adds one
anyway (observed behavior from some gateway models), before failing
loudly if the result still isn't valid JSON. A model is never trusted to
have produced valid JSON on the first try without that safety net.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from . import config

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class LlmCallError(RuntimeError):
    """A real infrastructure/API failure, or a response that could not be
    parsed as the required JSON object — distinct from a well-formed
    agent decision the caller simply disagrees with."""


def call_structured(
    *,
    system_prompt: str,
    user_prompt: str,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """POST one chat/completions call and parse the assistant's reply as a
    single JSON object. Raises LlmCallError on any gateway failure or
    unparsable response — callers never receive a partially-trusted
    result."""
    gateway = config.require_llm_gateway_config()
    messages = [
        {
            "role": "system",
            "content": (
                f"{system_prompt}\n\nRespond with ONLY a single valid JSON object — "
                "no prose, no markdown code fence, no explanation outside the JSON."
            ),
        },
        {"role": "user", "content": user_prompt},
    ]

    try:
        response = httpx.post(
            f"{gateway.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {gateway.api_key}"},
            json={"model": config.GENERATION_MODEL, "messages": messages},
            timeout=timeout,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise LlmCallError(f"RFP Intake LLM gateway returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        raise LlmCallError(f"Could not reach the RFP Intake LLM gateway: {type(exc).__name__}") from exc

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, ValueError) as exc:
        raise LlmCallError("RFP Intake LLM gateway returned an unexpected response shape") from exc

    cleaned = _FENCE_RE.sub("", content).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        logger.error("RFP Intake LLM response was not valid JSON: %r", content[:500])
        raise LlmCallError("RFP Intake LLM gateway response was not valid JSON") from exc

    if not isinstance(parsed, dict):
        raise LlmCallError("RFP Intake LLM gateway response JSON was not an object")
    return parsed
