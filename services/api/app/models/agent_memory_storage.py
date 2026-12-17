"""SQL storage for `agent_memory_facts`, `agent_memory_proposals`, and
`agent_memory_episodes` — see
supabase/migrations/20261216090100_create_agent_memory_tables.sql for the
full contract. Plain SQLAlchemy Core `Table`s on their own unbound
`MetaData`, same pattern as app/models/task_tracking_storage.py, so
`SQLModel.metadata.create_all()` never touches these migration-owned
tables. Only app/services/rag_agent/memory.py should import this module.
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
)

metadata = MetaData()

agent_memory_facts_table = Table(
    "agent_memory_facts",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("scope_type", String, nullable=False),
    Column("scope_id", String, nullable=False),
    Column("field_name", String, nullable=False),
    Column("field_value", String, nullable=False),
    # Nullable as of the Milestone 8 Part 1 briefing audit
    # (docs/company-knowledge-base/brasaland-memory-politics.md): a
    # scope_type='branch' correction (a recurring operational fact about
    # a location — supplier day, hours, local exception) has no
    # originating ticket at all, so "a resolved ticket exists" is
    # structurally the wrong evidence bar for it. Still required
    # (non-null) for scope_type in ('ticket', 'user') — see
    # docs/designs/agent-memory.md §3.4/§3.1 (revised).
    Column("evidence_ticket_id", String, nullable=True),
    Column("source_run_id", String, nullable=False),
    Column("created_by", Integer, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("superseded_by", Uuid(as_uuid=False), nullable=True),
    Column("superseded_at", DateTime(timezone=True), nullable=True),
)

# "What is the CURRENT value for this (scope_type, scope_id, field_name)?"
# — database-enforced, not application discipline. Partial unique index,
# supported by both Postgres and SQLite >= 3.8.
Index(
    "agent_memory_facts_current_idx",
    agent_memory_facts_table.c.scope_type,
    agent_memory_facts_table.c.scope_id,
    agent_memory_facts_table.c.field_name,
    unique=True,
    postgresql_where=agent_memory_facts_table.c.superseded_at.is_(None),
    sqlite_where=agent_memory_facts_table.c.superseded_at.is_(None),
)

agent_memory_proposals_table = Table(
    "agent_memory_proposals",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("kind", String, nullable=False, server_default="fact"),
    Column("user_id", Integer, nullable=False),
    Column("conversation_id", String, nullable=False),
    Column("scope_type", String, nullable=False),
    Column("scope_id", String, nullable=False),
    Column("field_name", String, nullable=False),
    Column("proposed_value", String, nullable=False),
    # Nullable — same reasoning as agent_memory_facts_table above.
    Column("evidence_ticket_id", String, nullable=True),
    Column("source_run_id", String, nullable=False),
    Column("status", String, nullable=False, server_default="pending"),
    Column("decided_at", DateTime(timezone=True), nullable=True),
    Column("applied_fact_id", Uuid(as_uuid=False), nullable=True),
    Column("previous_proposal_id", Uuid(as_uuid=False), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

# The single-pending-proposal-per-conversation invariant. 'edited_pending'
# is deliberately excluded — see the migration's comment.
Index(
    "agent_memory_proposals_one_pending_idx",
    agent_memory_proposals_table.c.user_id,
    agent_memory_proposals_table.c.conversation_id,
    unique=True,
    postgresql_where=agent_memory_proposals_table.c.status == "pending",
    sqlite_where=agent_memory_proposals_table.c.status == "pending",
)

agent_memory_episodes_table = Table(
    "agent_memory_episodes",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("incident_id", String, nullable=False),
    Column("branch", String, nullable=False),
    Column("category", String, nullable=False),
    Column("symptom", String, nullable=False),
    Column("context", String, nullable=True),  # JSON-encoded text — portable across Postgres/SQLite, same convention as other *_storage.py modules in this codebase
    Column("actions", String, nullable=False),
    Column("confirmed_outcome", String, nullable=False),
    Column("satisfaction_score", Integer, nullable=False),
    Column("resolved_by", Integer, nullable=True),
    Column("is_active", Boolean, nullable=False, server_default="1"),
    Column("retired_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("qdrant_point_id", Uuid(as_uuid=False), nullable=False),
    Column("qdrant_indexed_at", DateTime(timezone=True), nullable=True),
)
