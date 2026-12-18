-- docs/designs/agent-memory.md §4.2 (O-M4): optional, additive column.
-- Never required to resolve an incident — update_incident_status's
-- existing contract (satisfaction_score required on resolve) is
-- unchanged. This only gates whether an agent-memory episode proposal
-- can ever be created for a given resolution (see
-- agent_memory_proposals, kind='episode').

ALTER TABLE incidents ADD COLUMN IF NOT EXISTS resolution_notes text;

COMMENT ON COLUMN incidents.resolution_notes IS
    'Optional, free text: what was actually done to resolve this '
    'incident. Never required to transition status to resolved — only '
    'required (together with satisfaction_score) for an agent_memory '
    'episode proposal to be created from this resolution (docs/designs/'
    'agent-memory.md §4.2).';
