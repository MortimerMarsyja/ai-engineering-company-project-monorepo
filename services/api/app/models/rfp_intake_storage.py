"""SQL storage for `rfp_tickets`, `rfp_department_sections`, and
`rfp_handoffs` — see
supabase/migrations/20261222090000_create_rfp_intake_tables.sql for the
full contract. Plain SQLAlchemy Core `Table`s on their own unbound
`MetaData`, same pattern as app/models/agent_memory_storage.py /
task_tracking_storage.py, so `SQLModel.metadata.create_all()` never
touches these migration-owned tables. Only
app/services/rfp_intake.py should import this module.

Every list-valued field (departments_needed, missing_figures,
key_aspects, open_questions, departments_involved,
open_questions_by_department) is stored as JSON-encoded text, not a
native array column — portable across Postgres (real) and SQLite (unit
tests use "sqlite://"), same convention as
agent_memory_episodes_table.context. app/services/rfp_intake.py is the
only place that encodes/decodes these.

RFP metadata (§2.3's "RFP metadata" entity) is folded into
`rfp_tickets` itself as nullable columns rather than a separate table —
there is exactly one metadata row per ticket (1:1, never 1:many), so a
join table would add nothing a single wide row doesn't already give; the
Ticket/metadata split in the briefing is a conceptual one (see
docs/designs/rfp-intake.md), not a schema requirement.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, Float, Index, Integer, MetaData, String, Table, Uuid

metadata = MetaData()

rfp_tickets_table = Table(
    "rfp_tickets",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("raw_pdf_path", String, nullable=False),
    Column("original_filename", String, nullable=False),
    # analizando | descartado | analisis_completo (alias: intake_complete
    # at the API boundary) | failed — see app/services/rfp_intake.py's
    # STATUS_* constants and docs/designs/rfp-intake.md's status mapping
    # table for the exact correspondence with the briefing's own names.
    Column("status", String, nullable=False, server_default="analizando"),
    Column("discard_reason", String, nullable=True),
    Column("failure_reason", String, nullable=True),
    Column("document_style", String, nullable=True),
    # RFP metadata (§2.3) — nullable until the classifier accepts and the
    # metadata-extraction step actually runs.
    Column("client_name", String, nullable=True),
    Column("location", String, nullable=True),
    Column("service_type", String, nullable=True),
    Column("scope", String, nullable=True),
    Column("deadline", String, nullable=True),
    Column("budget_range", String, nullable=True),
    Column("departments_needed", String, nullable=True),  # JSON list
    Column("missing_figures", String, nullable=True),  # JSON list
    # Readability / size metrics (§3) — used to estimate downstream
    # processing cost. Nullable both when the ticket was discarded before
    # this step, and when the document was too short for
    # py-readability-metrics to score (ReadabilityException) — see
    # readability_unavailable_reason for that second case.
    Column("char_count", Integer, nullable=True),
    Column("word_count", Integer, nullable=True),
    Column("flesch_kincaid_grade", Float, nullable=True),
    Column("flesch_kincaid_score", Float, nullable=True),
    Column("readability_unavailable_reason", String, nullable=True),
    Column("created_by", Integer, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

rfp_department_sections_table = Table(
    "rfp_department_sections",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("ticket_id", Uuid(as_uuid=False), nullable=False),
    Column("department_id", String, nullable=False),
    Column("key_aspects", String, nullable=False),  # JSON list
    Column("open_questions", String, nullable=False),  # JSON list
    Column("created_at", DateTime(timezone=True), nullable=False),
)

# §4's idempotency requirement: a retried ticket must never duplicate a
# department's section — one row per (ticket_id, department_id), enforced
# by the database, not just by the upsert logic in app/services/
# rfp_intake.py.
Index(
    "rfp_department_sections_ticket_department_idx",
    rfp_department_sections_table.c.ticket_id,
    rfp_department_sections_table.c.department_id,
    unique=True,
)

rfp_handoffs_table = Table(
    "rfp_handoffs",
    metadata,
    # ticket_id is the primary key — exactly one handoff per ticket
    # (§4's idempotency requirement: a retry must not create a second
    # handoff for the same ticket_id, enforced here by PK uniqueness
    # rather than application-level discipline alone).
    Column("ticket_id", Uuid(as_uuid=False), primary_key=True),
    Column("departments_involved", String, nullable=False),  # JSON list
    Column("summary", String, nullable=False),
    Column("open_questions_by_department", String, nullable=False),  # JSON list of {department_id, questions}
    Column("created_at", DateTime(timezone=True), nullable=False),
)
