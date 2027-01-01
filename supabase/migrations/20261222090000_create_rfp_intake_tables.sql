-- RFP Intake pipeline (Brasaland Milestone 9, Part 1) —
-- docs/brasaland-BRIEFING-arbitraje.es.md, docs/designs/rfp-intake.md.
--
-- Three tables:
--   rfp_tickets               — one row per uploaded RFP PDF. Carries the
--                                Ticket AND the RFP metadata (§2.3) in a
--                                single wide row — see
--                                app/models/rfp_intake_storage.py's
--                                module docstring for why these are not
--                                split into two tables.
--   rfp_department_sections   — one row per (ticket, active department),
--                                this Part 1's `key_aspects`. Parts 2/3
--                                add draft_content/evaluation_results/
--                                approval_status etc. as additive columns
--                                on a future migration — not created here.
--   rfp_handoffs              — the synthesizer's consolidated payload
--                                for Sales, one row per ticket (ticket_id
--                                is the primary key: a retry can never
--                                create a second handoff for the same
--                                ticket).

CREATE TABLE IF NOT EXISTS rfp_tickets (
    id                               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    raw_pdf_path                     text NOT NULL,
    original_filename                text NOT NULL,
    status                           text NOT NULL DEFAULT 'analizando'
                                         CHECK (status IN ('analizando', 'descartado', 'analisis_completo', 'failed')),
    discard_reason                   text,
    failure_reason                   text,
    document_style                   text CHECK (document_style IS NULL OR document_style IN ('formal', 'informal', 'not_applicable')),
    client_name                      text,
    location                         text,
    service_type                     text,
    scope                            text,
    deadline                         text,
    budget_range                     text,
    departments_needed               text,  -- JSON list of department_id
    missing_figures                  text,  -- JSON list of strings
    char_count                       integer,
    word_count                       integer,
    flesch_kincaid_grade             double precision,
    flesch_kincaid_score             double precision,
    readability_unavailable_reason   text,
    created_by                       integer REFERENCES users(id) ON DELETE SET NULL,
    created_at                       timestamptz NOT NULL DEFAULT now(),
    updated_at                       timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS rfp_tickets_status_idx ON rfp_tickets (status);

COMMENT ON COLUMN rfp_tickets.status IS
    'analizando: pipeline running. descartado: classifier rejected '
    '(API exposes this as discarded). analisis_completo: handoff '
    'persisted and available (API exposes this as intake_complete). '
    'failed: a technical error occurred — NEVER used for a classifier '
    'rejection, which is always descartado/discarded.';

CREATE TABLE IF NOT EXISTS rfp_department_sections (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id       uuid NOT NULL REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    department_id   text NOT NULL CHECK (department_id IN ('marketing', 'operaciones', 'procurement', 'training')),
    key_aspects     text NOT NULL,  -- JSON list of strings
    open_questions  text NOT NULL,  -- JSON list of strings
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS rfp_department_sections_ticket_department_idx
    ON rfp_department_sections (ticket_id, department_id);

CREATE TABLE IF NOT EXISTS rfp_handoffs (
    ticket_id                      uuid PRIMARY KEY REFERENCES rfp_tickets(id) ON DELETE CASCADE,
    departments_involved           text NOT NULL,  -- JSON list of department_id
    summary                        text NOT NULL,
    open_questions_by_department   text NOT NULL,  -- JSON list of {department_id, questions}
    created_at                     timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE rfp_handoffs IS
    'The Part 1 -> Part 2 contract: Part 2 reads this table (joined with '
    'rfp_tickets and rfp_department_sections) and never re-converts or '
    're-reads the original PDF — see docs/designs/rfp-intake.md §4.';
