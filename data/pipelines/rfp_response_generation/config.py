"""Configuration for the RFP Response Generation pipeline (Part 2).

Intentionally self-contained rather than importing
data/pipelines/rfp_intake/config.py — same independently-deployable
"separate grafo" rationale Part 1 already documented for not importing
data/pipelines/knowledge-base-rag/config.py. The department registry
(ids/names/owners) is therefore duplicated here in minimal form; both
copies trace back to the same source of truth,
docs/brasaland-BRIEFING-arbitraje.es.md §2.1, and must be kept in sync by
hand if that table ever changes.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

_THIS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[2]
load_dotenv(_REPO_ROOT / ".env")

GENERATION_MODEL: str = os.environ.get(
    "RFP_RESPONSE_GENERATION_MODEL", "madrid-spain/openrouter/openai/gpt-6-luna"
)

DEPARTMENT_NAMES: dict[str, str] = {
    "marketing": "Marketing y Experiencia Digital",
    "operaciones": "Operaciones de Restaurante",
    "procurement": "Procurement y Proveedores",
    "training": "Training y Estándares de Calidad",
}

# §4 of the user's message: "Define y aplica un límite de intentos por
# sección." 3 attempts = 1 first draft + 2 feedback-corrected revisions —
# enough for a generator to actually act on concrete feedback twice
# without letting a section loop indefinitely on a requirement it
# structurally cannot satisfy (e.g. a key aspect genuinely absent from
# the handoff). Chosen to mirror Part 1's own small, explicit constants
# rather than a configurable knob, since the briefing gives no number.
MAX_ATTEMPTS_PER_SECTION = 3

# Readability approval threshold: a B2B corporate proposal read by
# department heads/procurement officers, not the general public —
# Flesch-Kincaid Grade Level <= 16 ("undergraduate/professional" reading
# level) is a reasonable ceiling for this audience. This number is a
# documented design decision, not a value stated anywhere in the
# briefing (which specifies NO readability threshold) — flagged as such
# in docs/designs/rfp-response-generation.md.
READABILITY_MAX_GRADE = 16.0

# A technical evaluator failure (LLM gateway error) must not consume a
# content-evaluation attempt (§4: "distingue una evaluación negativa de
# un fallo técnico del evaluador") — retried a small, fixed number of
# times before propagating as a hard pipeline failure (caught by the
# Celery task's top-level try/except, same as Part 1's `failed` status).
EVALUATOR_TECHNICAL_RETRY_LIMIT = 2


@dataclass(frozen=True)
class LlmGatewayConfig:
    base_url: str
    api_key: str


def require_llm_gateway_config() -> LlmGatewayConfig:
    base_url = os.environ.get("LLM_GATEWAY_BASE_URL", "")
    api_key = os.environ.get("LLM_GATEWAY_API_KEY", "")
    missing = [
        name
        for name, value in (("LLM_GATEWAY_BASE_URL", base_url), ("LLM_GATEWAY_API_KEY", api_key))
        if not value
    ]
    if missing:
        raise RuntimeError(
            f"Missing required RFP Response Generation LLM gateway configuration: {', '.join(missing)}"
        )
    return LlmGatewayConfig(base_url=base_url.rstrip("/"), api_key=api_key)
