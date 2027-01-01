"""Configuration for the RFP Approval & Completion pipeline (Part 3).

Self-contained rather than importing data/pipelines/rfp_response_generation/
config.py — same independently-deployable "separate grafo" rationale Parts
1/2 already documented. The department registry is duplicated here in
minimal form; both copies trace back to
docs/brasaland-BRIEFING-arbitraje.es.md §2.1.
"""

from __future__ import annotations

from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parents[2]

# §2.1 — the named responsible per department. No real per-person user
# accounts exist in this app (services/api/app/models/user.py only has
# admin/manager/user roles, no department binding) — so "el permiso del
# revisor" (criterion 5) is enforced by matching the caller-declared
# `approver` name against this fixed roster, not by a real identity
# system. Documented explicitly, same honesty convention as Part 2's
# rules.py PENDIENTE DE VERIFICACIÓN note.
DEPARTMENT_NAMES: dict[str, str] = {
    "marketing": "Marketing y Experiencia Digital",
    "operaciones": "Operaciones de Restaurante",
    "procurement": "Procurement y Proveedores",
    "training": "Training y Estándares de Calidad",
}

RESPONSIBLE_NAME_BY_DEPARTMENT: dict[str, str] = {
    "marketing": "Camila Ospina",
    "operaciones": "Felipe Guerrero",
    "procurement": "Lucía Fernández",
    "training": "Jake Morrison",
}

CEO_NAME = "Mariana Restrepo"

# §5/§6: contracts estimated above this annual value need the CEO's
# additional approval before the final document is generated.
CEO_APPROVAL_THRESHOLD_USD = 50_000.0

# §4 (Part 2) capped generator<->evaluator retries at 3 attempts for a
# technical/quality failure. This is a SEPARATE, Part-3-owned budget for
# the DIFFERENT loop criterion 7 names: a human reviewer requesting
# changes after a section was already handed to Part 3 (needs_human_review
# or evaluator-approved but a person still wants a rewrite). 2 rounds of
# human-driven revision — enough for a reviewer to act on concrete
# feedback twice without an indefinite back-and-forth — chosen the same
# way Part 2's MAX_ATTEMPTS_PER_SECTION was: a documented design decision,
# not a number stated in the briefing.
MAX_REQUEST_CHANGES_ITERATIONS = 2

# Persistent, restart-survivable LangGraph checkpointer. Same choice and
# the same documented limitation as
# services/api/app/services/rag_agent/checkpointing.py (one SQLite
# writer; not safe for multiple API/worker replicas sharing this file) —
# a server-backed checkpointer (Postgres) was considered and deliberately
# NOT used here since it is the only precedent in this codebase, and the
# default local/test app DATABASE_URL is SQLite, not Postgres (see
# services/api/app/core/config.py) — adding a Postgres-only checkpointer
# would not work in dev/CI.
_DEFAULT_CHECKPOINT_DB_PATH = _REPO_ROOT / "data" / "process" / "rfp-approval-completion" / "checkpoints.sqlite"


def checkpoint_db_path() -> Path:
    import os

    return Path(os.environ.get("RFP_APPROVAL_CHECKPOINT_DB_PATH", str(_DEFAULT_CHECKPOINT_DB_PATH)))


VALID_DEPARTMENT_IDS = frozenset(DEPARTMENT_NAMES)

VALID_DECISIONS = ("approve", "reject", "request_changes")

# Compliance rule whose violation IS the setup-sla-breach trigger (§7) —
# reused by id, not re-implemented, since Part 2's compliance evaluator
# (data/pipelines/rfp_response_generation/rules.py) already produces this
# exact structured fact per section.
SETUP_SLA_RULE_ID = "min-setup-sla-10-days"
