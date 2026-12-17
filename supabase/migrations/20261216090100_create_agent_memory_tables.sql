-- Persistent memory for the LangGraph RAG agent — docs/designs/agent-memory.md.
--
-- Three tables:
--   agent_memory_facts      — corrections, append-only, superseded chain.
--   agent_memory_proposals  — pending/decided proposals (the confirmation
--                             flow + the audit trail for both facts and
--                             episodes). Never read by the agent's own
--                             retrieval path — only an approved proposal's
--                             resulting fact/episode row is retrievable.
--   agent_memory_episodes   — confirmed, human-approved incident
--                             resolutions; the Postgres system of record
--                             behind the brasaland_agent_episodes Qdrant
--                             collection.

CREATE TABLE IF NOT EXISTS agent_memory_facts (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scope_type          text NOT NULL CHECK (scope_type IN ('ticket', 'user')),
    scope_id            text NOT NULL,
    field_name          text NOT NULL,
    field_value         text NOT NULL,
    evidence_ticket_id  text NOT NULL REFERENCES incidents(id),
    source_run_id       text NOT NULL,
    created_by          integer REFERENCES users(id) ON DELETE SET NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    superseded_by       uuid REFERENCES agent_memory_facts(id),
    superseded_at       timestamptz
);

CREATE UNIQUE INDEX IF NOT EXISTS agent_memory_facts_current_idx
    ON agent_memory_facts (scope_type, scope_id, field_name)
    WHERE superseded_at IS NULL;

CREATE INDEX IF NOT EXISTS agent_memory_facts_scope_idx
    ON agent_memory_facts (scope_type, scope_id)
    WHERE superseded_at IS NULL;

COMMENT ON TABLE agent_memory_facts IS
    'One row per correction, append-only. §3.2''s CTE replaces the '
    'current row for a (scope_type, scope_id, field_name) key atomically '
    '— never two bare statements (that was a real concurrency bug, '
    'fixed in design review). See docs/designs/agent-memory.md §3.';


CREATE TABLE IF NOT EXISTS agent_memory_proposals (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind                  text NOT NULL DEFAULT 'fact' CHECK (kind IN ('fact', 'episode')),
    user_id               integer NOT NULL REFERENCES users(id),
    conversation_id       text NOT NULL,
    scope_type            text NOT NULL CHECK (scope_type IN ('ticket', 'user')),
    scope_id              text NOT NULL,
    field_name            text NOT NULL,
    proposed_value        text NOT NULL,
    evidence_ticket_id    text NOT NULL REFERENCES incidents(id),
    source_run_id         text NOT NULL,
    status                text NOT NULL DEFAULT 'pending'
                              CHECK (status IN ('pending', 'edited_pending', 'approved', 'rejected', 'discarded', 'expired')),
    decided_at            timestamptz,
    applied_fact_id       uuid REFERENCES agent_memory_facts(id),
    previous_proposal_id  uuid REFERENCES agent_memory_proposals(id),
    created_at            timestamptz NOT NULL DEFAULT now()
);

-- 'edited_pending' is deliberately EXCLUDED — it is terminal for the row
-- it's set on (superseded by a fresh 'pending' row via Edit). Including
-- it here would make every Edit's own INSERT violate this same index.
CREATE UNIQUE INDEX IF NOT EXISTS agent_memory_proposals_one_pending_idx
    ON agent_memory_proposals (user_id, conversation_id)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS agent_memory_proposals_expiry_idx
    ON agent_memory_proposals (created_at)
    WHERE status = 'pending';

COMMENT ON TABLE agent_memory_proposals IS
    'One row per correction/episode proposal AND its final outcome — '
    'pending, edited_pending (terminal, superseded by a fresh pending '
    'row), approved, rejected, discarded, or expired. Never read by the '
    'agent''s own fact/episode retrieval path. See docs/designs/'
    'agent-memory.md §3.5-§3.9, §4.2.';


CREATE TABLE IF NOT EXISTS agent_memory_episodes (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    incident_id         text NOT NULL REFERENCES incidents(id),
    branch              text NOT NULL,
    category            text NOT NULL,
    symptom             text NOT NULL,
    context             jsonb,
    actions             text NOT NULL,
    confirmed_outcome   text NOT NULL,
    satisfaction_score  integer NOT NULL CHECK (satisfaction_score BETWEEN 1 AND 5),
    resolved_by         integer REFERENCES users(id) ON DELETE SET NULL,
    is_active           boolean NOT NULL DEFAULT true,
    retired_at          timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    qdrant_point_id     uuid NOT NULL,
    qdrant_indexed_at   timestamptz
);

CREATE INDEX IF NOT EXISTS agent_memory_episodes_pending_idx
    ON agent_memory_episodes (created_at)
    WHERE qdrant_indexed_at IS NULL;

CREATE INDEX IF NOT EXISTS agent_memory_episodes_incident_idx
    ON agent_memory_episodes (incident_id);

CREATE INDEX IF NOT EXISTS agent_memory_episodes_active_idx
    ON agent_memory_episodes (created_at)
    WHERE is_active;

COMMENT ON TABLE agent_memory_episodes IS
    'One row per CONFIRMED, human-APPROVED incident resolution — never '
    'written directly, only via an approved agent_memory_proposals row '
    '(kind=''episode''). qdrant_indexed_at NULL means the Qdrant write '
    'has not yet succeeded. is_active=false means retired from Qdrant '
    'similarity search (the Postgres row is never deleted at this tier). '
    'See docs/designs/agent-memory.md §4.';
