"""Configuration and department registry for the RFP Intake pipeline.

Department identifiers, owners and what each contributes come straight
from docs/brasaland-BRIEFING-arbitraje.es.md §2.1 — use these exact
`department_id` values everywhere (state, DB rows, tests), per the
briefing's own instruction.

Reads the LLM gateway credentials from the repo-root `.env`, the same
file and the same lazy-required pattern as
data/pipelines/knowledge-base-rag/config.py (LLM_GATEWAY_BASE_URL /
LLM_GATEWAY_API_KEY) — intentionally not imported from that pipeline
module (two separate, independently-deployable pipelines, per the
briefing's own "separate grafo" instruction), but the exact same two
environment variables, so a single gateway configuration serves both.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

_THIS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[2]
load_dotenv(_REPO_ROOT / ".env")

COMPANY_NAME = "Brasaland"

# Chat/completion model for every agent call in this pipeline (classifier,
# metadata extraction, department workers, synthesizer) — same
# OpenAI-compatible 4Geeks gateway used by the knowledge-base RAG
# pipeline's generate_answer(), same default model.
GENERATION_MODEL: str = os.environ.get(
    "RFP_INTAKE_GENERATION_MODEL", "madrid-spain/openrouter/openai/gpt-6-luna"
)

# Raw PDFs land under this directory, one subfolder per ticket
# (data/raw/rfp_intake/<ticket_id>/<safe_filename>) — see
# app/routers/rfp_intake.py. Resolved relative to the repo root so both
# the API process and the Celery worker (same filesystem, same checkout)
# agree on the path regardless of their own cwd.
RAW_UPLOADS_DIR: Path = _REPO_ROOT / "data" / "raw" / "rfp_intake"


@dataclass(frozen=True)
class Department:
    department_id: str
    name: str
    owner: str
    contributes: str


# §2.1's table, verbatim identifiers and owners.
DEPARTMENTS: tuple[Department, ...] = (
    Department(
        department_id="marketing",
        name="Marketing y Experiencia Digital",
        owner="Camila Ospina",
        contributes="Términos de marca, exclusividad, co-branding, validez de la oferta. Dueña del ticket.",
    ),
    Department(
        department_id="operaciones",
        name="Operaciones de Restaurante",
        owner="Felipe Guerrero",
        contributes="Viabilidad operativa: capacidad de cocina/personal, tiempos de montaje, costo operativo/evento.",
    ),
    Department(
        department_id="procurement",
        name="Procurement y Proveedores",
        owner="Lucía Fernández",
        contributes="Costo estimado de insumos según volumen, tiempos de entrega de proveedores.",
    ),
    Department(
        department_id="training",
        name="Training y Estándares de Calidad",
        owner="Jake Morrison",
        contributes="Si el pedido requiere receta o estándar nuevo, tiempo de desarrollo y certificación necesario.",
    ),
)

DEPARTMENTS_BY_ID: dict[str, Department] = {d.department_id: d for d in DEPARTMENTS}
VALID_DEPARTMENT_IDS: frozenset[str] = frozenset(DEPARTMENTS_BY_ID)

# marketing is always involved (dueña del ticket, §2.1) — the clasificador/
# orquestrador only decides whether the other three apply, per §2.1's
# "no asumas que siempre son los cuatro".
ALWAYS_INCLUDED_DEPARTMENT_ID = "marketing"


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
        raise RuntimeError(f"Missing required RFP Intake LLM gateway configuration: {', '.join(missing)}")
    return LlmGatewayConfig(base_url=base_url.rstrip("/"), api_key=api_key)
