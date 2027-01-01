"""SQL storage for `rfp_section_drafts` and `rfp_response_handoffs` —
Milestone 9 Part 2. See
supabase/migrations/20261223090000_add_rfp_response_generation_tables.sql
for the full contract and docs/designs/rfp-response-generation.md for the
design. Plain SQLAlchemy Core `Table`s on their own unbound `MetaData`,
same convention as `app/models/rfp_intake_storage.py`. Only
`app/services/rfp_response_generation.py` should import this module.

Every list/object-valued field is stored as JSON-encoded text, not a
native array/jsonb column — same portability reasoning (Postgres in
production, SQLite in unit tests via the `sql_engine` fixture) as
`rfp_intake_storage.py`.
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Float, Index, Integer, MetaData, String, Table, Uuid

metadata = MetaData()

rfp_section_drafts_table = Table(
    "rfp_section_drafts",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("ticket_id", Uuid(as_uuid=False), nullable=False),
    Column("department_id", String, nullable=False),
    Column("attempt_number", Integer, nullable=False),
    Column("draft_content", String, nullable=False),  # JSON {body, confirmed_items[], pending_validation[]}
    Column("readability_pass", Boolean, nullable=False),
    Column("readability_score", Float, nullable=True),
    Column("readability_details", String, nullable=False),  # JSON
    Column("relevance_pass", Boolean, nullable=False),
    Column("relevance_missing_aspects", String, nullable=False),  # JSON list
    Column("compliance_pass", Boolean, nullable=False),
    Column("compliance_rule_ids", String, nullable=False),  # JSON list
    Column("compliance_violations", String, nullable=False),  # JSON list
    Column("overall_pass", Boolean, nullable=False),
    Column("feedback_for_generator", String, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

Index(
    "rfp_section_drafts_ticket_department_attempt_idx",
    rfp_section_drafts_table.c.ticket_id,
    rfp_section_drafts_table.c.department_id,
    rfp_section_drafts_table.c.attempt_number,
    unique=True,
)

rfp_response_handoffs_table = Table(
    "rfp_response_handoffs",
    metadata,
    Column("ticket_id", Uuid(as_uuid=False), primary_key=True),
    Column("sections", String, nullable=False),  # JSON list
    Column("created_at", DateTime(timezone=True), nullable=False),
)
