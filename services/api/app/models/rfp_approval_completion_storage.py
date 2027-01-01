"""SQL storage for Milestone 9 Part 3: `rfp_section_approvals`,
`rfp_ceo_approvals`, `rfp_arbitration_events`, `rfp_final_documents`,
`rfp_node_traces`. See
supabase/migrations/20261230090000_add_rfp_approval_completion_tables.sql
for the full contract and docs/designs/rfp-approval-completion.md for
the design. Plain SQLAlchemy Core `Table`s on their own unbound
`MetaData`, same convention as `app/models/rfp_response_generation_storage.py`.
Only `app/services/rfp_approval_completion.py` should import this
module.

These tables are the API-visible source of truth for Part 3 status —
NOT the LangGraph checkpointer (data/pipelines/rfp_approval_completion/
checkpointer.py), which is Part 3's own internal resume mechanism and is
never read directly by the API layer (see that module's docstring).
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Float, Index, Integer, MetaData, String, Table, Uuid

metadata = MetaData()

rfp_section_approvals_table = Table(
    "rfp_section_approvals",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("ticket_id", Uuid(as_uuid=False), nullable=False),
    Column("department_id", String, nullable=False),
    Column("approval_status", String, nullable=False),  # pendiente | aprobado | rechazado
    Column("current_attempt_number", Integer, nullable=False),
    Column("request_changes_count", Integer, nullable=False, default=0),
    Column("approver", String, nullable=True),
    Column("decision_notes", String, nullable=True),
    Column("approved_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

Index(
    "rfp_section_approvals_ticket_department_idx",
    rfp_section_approvals_table.c.ticket_id,
    rfp_section_approvals_table.c.department_id,
    unique=True,
)

rfp_ceo_approvals_table = Table(
    "rfp_ceo_approvals",
    metadata,
    Column("ticket_id", Uuid(as_uuid=False), primary_key=True),
    Column("required", Boolean, nullable=False),
    Column("estimated_annual_value", Float, nullable=True),
    Column("approval_status", String, nullable=False),  # pendiente | aprobado | rechazado
    Column("approver", String, nullable=True),
    Column("approved_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

rfp_arbitration_events_table = Table(
    "rfp_arbitration_events",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("ticket_id", Uuid(as_uuid=False), nullable=False),
    Column("trigger_id", String, nullable=False),  # cost-vs-feasibility | setup-sla-breach | ceo-threshold
    Column("arbiter", String, nullable=False),
    Column("reason", String, nullable=False),
    Column("affected_department_ids", String, nullable=False),  # JSON list
    Column("status", String, nullable=False),  # open | resolved
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("resolved_at", DateTime(timezone=True), nullable=True),
)

Index(
    "rfp_arbitration_events_ticket_idx",
    rfp_arbitration_events_table.c.ticket_id,
)

rfp_final_documents_table = Table(
    "rfp_final_documents",
    metadata,
    Column("ticket_id", Uuid(as_uuid=False), primary_key=True),
    Column("sections", String, nullable=False),  # JSON list
    Column("total_estimated_value", Float, nullable=True),
    Column("generated_at", DateTime(timezone=True), nullable=False),
)

# Criterion 9: one row per graph-node execution (agent/node, input,
# output, timestamp). `input_json`/`output_json` must never contain a
# credential — see app/services/rfp_approval_completion.py's
# `_scrub_for_trace` for the one function allowed to write this table.
rfp_node_traces_table = Table(
    "rfp_node_traces",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("ticket_id", Uuid(as_uuid=False), nullable=False),
    Column("department_id", String, nullable=True),
    Column("node_name", String, nullable=False),
    Column("input_json", String, nullable=False),
    Column("output_json", String, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

Index(
    "rfp_node_traces_ticket_idx",
    rfp_node_traces_table.c.ticket_id,
)
