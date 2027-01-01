-- RFP Approval & Completion pipeline, Milestone 9 Part 3 (per-department
-- human approval, conflict arbitration, CEO threshold gate, final
-- document synthesis) — docs/brasaland-BRIEFING-arbitraje.es.md,
-- docs/designs/rfp-approval-completion.md.
--
-- Additive on top of 20261223090000_add_rfp_response_generation_tables.sql:
-- widens rfp_tickets.status to add the one remaining briefing state
-- (`terminado`) and adds five new tables. Nothing here alters existing
-- Part 1/2 columns, rows, or tables.

-- `terminado` (§2.3: "Documento final generado") is Part 3's own
-- terminal state and was deliberately NOT added by Part 2's migration.
-- `esperando_aprobación`'s DB value is unchanged — the briefing's own
-- §2.3 table already assigns it to Part 3 ("Pausa humana por
-- departamento (y CEO si aplica)"); Part 2 only ever transitioned a
-- ticket INTO it, Part 3 now owns keeping it there while any
-- department/CEO approval is pending.
ALTER TABLE rfp_tickets DROP CONSTRAINT rfp_tickets_status_check;
ALTER TABLE rfp_tickets ADD CONSTRAINT rfp_tickets_status_check
    CHECK (status IN (
        'analizando', 'descartado', 'analisis_completo', 'failed',
        'generando_borrador', 'en_evaluación', 'needs_human_review',
        'esperando_aprobación', 'terminado'
    ));

COMMENT ON COLUMN rfp_tickets.status IS
    'Part 1: analizando (running) / descartado (classifier rejected, API: '
    'discarded) / analisis_completo (handoff ready, API: intake_complete). '
    'Part 2: generando_borrador (API: drafting) / en_evaluación (API: '
    'under_evaluation) / needs_human_review (>=1 section exhausted its '
    'retry budget). Part 3 (this migration): esperando_aprobación (API: '
    'waiting_for_approval — renamed from Part 2''s own '
    'awaiting_approval wire value; see '
    'docs/designs/rfp-approval-completion.md §1 for why) while any '
    'department or CEO approval is pending; terminado (API: done) once '
    'the final document has been generated and persisted. failed: a '
    'technical error (any part) — never used for a content rejection, '
    'an exhausted-retries section, or a human rejection.';

-- One row per (ticket, department) — the CURRENT approval state of a
-- department's section. Idempotent: a retried decision write for the
-- SAME (ticket_id, department_id) overwrites, same convention as
-- rfp_department_sections/rfp_section_drafts. `current_attempt_number`
-- is the CAS anchor criterion 5 needs ("una decisión obsoleta no debe
-- afectar al borrador vigente"): the API rejects a decision whose
-- `reviewed_attempt_number` doesn't match this column's current value.
CREATE TABLE IF NOT EXISTS rfp_section_approvals (
    id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id               uuid NOT NULL REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    department_id           text NOT NULL CHECK (department_id IN ('marketing', 'operaciones', 'procurement', 'training')),
    approval_status         text NOT NULL DEFAULT 'pendiente' CHECK (approval_status IN ('pendiente', 'aprobado', 'rechazado')),
    current_attempt_number  integer NOT NULL CHECK (current_attempt_number >= 1),
    request_changes_count   integer NOT NULL DEFAULT 0,
    approver                text,
    decision_notes          text,
    approved_at             timestamptz,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS rfp_section_approvals_ticket_department_idx
    ON rfp_section_approvals (ticket_id, department_id);

COMMENT ON COLUMN rfp_section_approvals.approval_status IS
    'DepartmentSection.approval_status per §2.3: pendiente / aprobado / '
    'rechazado — exactly these three, no invented fourth value. '
    '"request_changes" is an ACTION (see rfp_section_drafts growing a new '
    'attempt via Part 2''s generator/evaluator again), not a persisted '
    'status.';

-- One row per ticket — the CEO's own gate, only meaningful when
-- `required` is true (§6: estimated annual value > 50,000 USD).
CREATE TABLE IF NOT EXISTS rfp_ceo_approvals (
    ticket_id               uuid PRIMARY KEY REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    required                boolean NOT NULL,
    estimated_annual_value  double precision,
    approval_status         text NOT NULL DEFAULT 'pendiente' CHECK (approval_status IN ('pendiente', 'aprobado', 'rechazado')),
    approver                text,
    approved_at             timestamptz,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now()
);

-- §7's arbitration trigger log — one row per detected conflict
-- occurrence. `status='open'` blocks final synthesis (see
-- rfp_final_documents below); `status='resolved'` once the affected
-- department(s) moved past it (re-approved after a forced
-- request_changes, or the CEO decided).
CREATE TABLE IF NOT EXISTS rfp_arbitration_events (
    id                          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id                   uuid NOT NULL REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    trigger_id                  text NOT NULL CHECK (trigger_id IN ('cost-vs-feasibility', 'setup-sla-breach', 'ceo-threshold')),
    arbiter                     text NOT NULL,
    reason                      text NOT NULL,
    affected_department_ids     text NOT NULL,  -- JSON list
    status                      text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    created_at                  timestamptz NOT NULL DEFAULT now(),
    resolved_at                 timestamptz
);

CREATE INDEX IF NOT EXISTS rfp_arbitration_events_ticket_idx
    ON rfp_arbitration_events (ticket_id);

COMMENT ON TABLE rfp_arbitration_events IS
    'Fixed, non-LLM arbiters per §7 — the node signals/resolves a '
    'structural contradiction, agents never negotiate it among '
    'themselves.';

-- §2.3 FinalDocument — generated exactly once per ticket (criterion 11:
-- the PRIMARY KEY on ticket_id, inserted ON CONFLICT DO NOTHING by
-- app/services/rfp_approval_completion.py, is what makes two concurrent
-- "generate the final document" calls produce at most one row).
CREATE TABLE IF NOT EXISTS rfp_final_documents (
    ticket_id               uuid PRIMARY KEY REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    sections                text NOT NULL,  -- JSON list of approved {department_id, draft, evaluation, approver, approved_at}
    total_estimated_value   double precision,
    generated_at            timestamptz NOT NULL DEFAULT now()
);

-- Criterion 9: one row per graph-node execution — node name, input,
-- output, timestamp, surviving a resume. Never a credential: see
-- app/services/rfp_approval_completion.py's `_scrub_for_trace`, the only
-- function allowed to write this table.
CREATE TABLE IF NOT EXISTS rfp_node_traces (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id       uuid NOT NULL REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    department_id   text,
    node_name       text NOT NULL,
    input_json      text NOT NULL,
    output_json     text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS rfp_node_traces_ticket_idx
    ON rfp_node_traces (ticket_id);
