-- Additive follow-up to 20261216090100_create_agent_memory_tables.sql,
-- found while auditing the implementation against the real briefing
-- (docs/company-knowledge-base/brasaland-memory-politics.md, Milestone 8
-- Part 1): the briefing's own canonical examples of what IS worth
-- remembering — "the Medellín supplier delivers on Wednesdays, not
-- Tuesdays", "the Miami location now closes at 11pm on weekends" — are
-- recurring operational corrections about a LOCATION, stated in ordinary
-- conversation, with no ticket involved at all. The original schema's
-- `evidence_ticket_id text NOT NULL REFERENCES incidents(id)` made this
-- structurally impossible to save: every fact write required a resolved
-- ticket as evidence, which is the wrong evidence bar for a branch-scoped
-- operational fact. See docs/designs/agent-memory.md §3.1/§3.3/§3.4
-- (revised) for the full writeup.
--
-- Two changes, both strictly additive (no existing row's meaning
-- changes):
--   1. scope_type gains a third value, 'branch' — scoped by
--      incidents.branch's own free-text convention (no FK target, same
--      as the ticket table itself: "never references to another table").
--      Evidence for THIS scope type is not "a resolved ticket exists" —
--      it's that the branch name resolves to one of Brasaland's real,
--      known locations (app.models.schemas.LOCATIONS_BY_CITY) and the
--      correction matches a recognized recurring-operational-fact
--      pattern (supplier day / hours / local exception) — enforced in
--      application code (question_router.py/proposal_router.py), not
--      by a database constraint, the same way the existing
--      correction-intent classifier's vocabulary is.
--   2. evidence_ticket_id becomes nullable on both tables — required
--      (non-null) for scope_type IN ('ticket', 'user'), always NULL for
--      scope_type = 'branch'. The REFERENCES incidents(id) FK is
--      untouched; Postgres foreign keys already permit NULL.

ALTER TABLE agent_memory_facts
    DROP CONSTRAINT IF EXISTS agent_memory_facts_scope_type_check;
ALTER TABLE agent_memory_facts
    ADD CONSTRAINT agent_memory_facts_scope_type_check
    CHECK (scope_type IN ('ticket', 'user', 'branch'));
ALTER TABLE agent_memory_facts
    ALTER COLUMN evidence_ticket_id DROP NOT NULL;
ALTER TABLE agent_memory_facts
    ADD CONSTRAINT agent_memory_facts_evidence_ticket_required_unless_branch
    CHECK (scope_type = 'branch' OR evidence_ticket_id IS NOT NULL);

ALTER TABLE agent_memory_proposals
    DROP CONSTRAINT IF EXISTS agent_memory_proposals_scope_type_check;
ALTER TABLE agent_memory_proposals
    ADD CONSTRAINT agent_memory_proposals_scope_type_check
    CHECK (scope_type IN ('ticket', 'user', 'branch'));
ALTER TABLE agent_memory_proposals
    ALTER COLUMN evidence_ticket_id DROP NOT NULL;
ALTER TABLE agent_memory_proposals
    ADD CONSTRAINT agent_memory_proposals_evidence_ticket_required_unless_branch
    CHECK (scope_type = 'branch' OR evidence_ticket_id IS NOT NULL);

COMMENT ON COLUMN agent_memory_facts.scope_type IS
    'ticket: scoped to one incident. user: scoped to the caller. '
    'branch: scoped to a real Brasaland location (free text, no FK — '
    'same convention as incidents.branch), no originating ticket '
    'required or expected.';
COMMENT ON COLUMN agent_memory_facts.evidence_ticket_id IS
    'Required for scope_type IN (''ticket'', ''user'') — a correction is '
    'only ever recorded in the context of a real, resolved-lookup '
    'ticket. Always NULL for scope_type=''branch'': a recurring '
    'operational correction about a location has no ticket to point at.';
