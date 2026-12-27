-- RFP Intake pipeline, Milestone 9 Part 2 (response drafting + parallel
-- evaluation) — docs/brasaland-BRIEFING-arbitraje.es.md,
-- docs/designs/rfp-response-generation.md.
--
-- Additive on top of 20261222090000_create_rfp_intake_tables.sql: widens
-- rfp_tickets.status to the briefing's §2.3 Part-2 states, and adds two
-- new tables. Nothing here alters existing Part 1 columns/rows.

-- §2.3: generando_borrador / en_evaluación / needs_human_review are
-- Part 2's states; esperando_aprobación is Part 3's "pausa humana por
-- departamento" state — Part 2 transitions a ticket INTO it once every
-- active section has approved (the correct existing state per the
-- briefing's own table, not an invented one), but does not implement
-- Part 3's actual approval/arbitration workflow. `terminado` (Part 3's
-- own terminal state) is intentionally NOT added here — no code in this
-- migration's companion pass ever sets it.
ALTER TABLE rfp_tickets DROP CONSTRAINT rfp_tickets_status_check;
ALTER TABLE rfp_tickets ADD CONSTRAINT rfp_tickets_status_check
    CHECK (status IN (
        'analizando', 'descartado', 'analisis_completo', 'failed',
        'generando_borrador', 'en_evaluación', 'needs_human_review',
        'esperando_aprobación'
    ));

COMMENT ON COLUMN rfp_tickets.status IS
    'Part 1: analizando (running) / descartado (classifier rejected, API: '
    'discarded) / analisis_completo (handoff ready, API: intake_complete). '
    'Part 2: generando_borrador (API: drafting) / en_evaluación (API: '
    'under_evaluation) / needs_human_review (>=1 section exhausted its '
    'retry budget — propagates to the ticket once ALL active sections '
    'have reached a terminal state, same spelling at DB and API level). '
    'Part 2 -> Part 3 handoff: esperando_aprobación (API: '
    'awaiting_approval) once EVERY active section approved — Part 3''s own '
    'approval/arbitration workflow is not implemented by this migration''s '
    'companion code. failed: a technical error (any part) — never used '
    'for a content rejection or an exhausted-retries section.';

-- One row per (ticket, department, attempt) — the full generator <->
-- evaluator history for a section, not just the latest attempt, so the
-- failed-attempt -> feedback -> corrected-attempt cycle the briefing
-- asks for is itself auditable, not just inferable from the final state.
CREATE TABLE IF NOT EXISTS rfp_section_drafts (
    id                          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id                   uuid NOT NULL REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    department_id               text NOT NULL CHECK (department_id IN ('marketing', 'operaciones', 'procurement', 'training')),
    attempt_number              integer NOT NULL CHECK (attempt_number >= 1),
    draft_content               text NOT NULL,  -- JSON {body, confirmed_items[], pending_validation[]}
    readability_pass            boolean NOT NULL,
    readability_score           double precision,
    readability_details         text NOT NULL,  -- JSON {grade, criterion_max_grade, note}
    relevance_pass              boolean NOT NULL,
    relevance_missing_aspects   text NOT NULL,  -- JSON list of strings
    compliance_pass              boolean NOT NULL,
    compliance_rule_ids          text NOT NULL,  -- JSON list of rule ids evaluated
    compliance_violations        text NOT NULL,  -- JSON list of {rule_id, reason, excerpt}
    overall_pass                 boolean NOT NULL,
    feedback_for_generator       text,  -- NULL exactly when overall_pass is true
    created_at                   timestamptz NOT NULL DEFAULT now()
);

-- Idempotency (same convention as rfp_department_sections, §3/§17 of
-- Part 1): a retried write for the SAME attempt overwrites it, it never
-- creates attempt_number duplicates.
CREATE UNIQUE INDEX IF NOT EXISTS rfp_section_drafts_ticket_department_attempt_idx
    ON rfp_section_drafts (ticket_id, department_id, attempt_number);

CREATE INDEX IF NOT EXISTS rfp_section_drafts_ticket_department_idx
    ON rfp_section_drafts (ticket_id, department_id);

COMMENT ON COLUMN rfp_section_drafts.feedback_for_generator IS
    'Concrete, actionable text naming exactly what to fix (missing key '
    'aspects, which compliance rule and excerpt, readability grade vs '
    'threshold) — never a generic "please improve this section."';

-- The Part 2 -> Part 3 handoff: one row per ticket, built once every
-- active department's section has reached a terminal state (approved or
-- needs_human_review after exhausting its attempt budget). `sections`
-- carries each department's FINAL draft + FINAL EvaluationResult + its
-- status, so Sales/Part 3 can tell an approved section from a
-- needs_human_review (provisional) one at a glance without re-deriving
-- "latest attempt" from rfp_section_drafts itself.
CREATE TABLE IF NOT EXISTS rfp_response_handoffs (
    ticket_id    uuid PRIMARY KEY REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    sections     text NOT NULL,  -- JSON list of {department_id, status, final_draft, final_evaluation, attempts_used}
    created_at   timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE rfp_response_handoffs IS
    'The Part 2 -> Part 3 contract: Part 3 reads ticket_id + sections and '
    'never re-reads rfp_section_drafts'' full attempt history or the '
    'original PDF/handoff — see docs/designs/rfp-response-generation.md.';
