export type RfpTicketStatus =
  | "analyzing"
  | "discarded"
  | "intake_complete"
  | "failed"
  | "drafting"
  | "under_evaluation"
  | "needs_human_review"
  | "waiting_for_approval"
  | "done";

export interface RfpTicketSubmission {
  ticket_id: string;
  status: "analyzing";
}

export interface RfpOpenQuestionsForDepartment {
  department_id: string;
  questions: string[];
}

export interface RfpHandoff {
  departments_involved: string[];
  summary: string;
  open_questions_by_department: RfpOpenQuestionsForDepartment[];
}

export interface RfpDepartmentSection {
  department_id: string;
  key_aspects: string[];
  open_questions: string[];
}

export interface RfpTicketStatusDetail {
  ticket_id: string;
  status: RfpTicketStatus;
  original_filename: string;
  discard_reason: string | null;
  failure_reason: string | null;
  document_style: string | null;
  client_name: string | null;
  location: string | null;
  service_type: string | null;
  scope: string | null;
  deadline: string | null;
  budget_range: string | null;
  departments_needed: string[] | null;
  missing_figures: string[] | null;
  char_count: number | null;
  word_count: number | null;
  flesch_kincaid_grade: number | null;
  flesch_kincaid_score: number | null;
  readability_unavailable_reason: string | null;
  department_sections: RfpDepartmentSection[];
  handoff: RfpHandoff | null;
}

// ---------------------------------------------------------------------
// Milestone 9 Part 2 — response generation.
// ---------------------------------------------------------------------

export interface RfpEvaluationResult {
  readability: { passed: boolean; score: number | null; details: string };
  relevance: { passed: boolean; missing_aspects: string[] };
  compliance: {
    passed: boolean;
    rule_ids: string[];
    violations: { rule_id: string; reason: string; excerpt: string }[];
  };
  overall_pass: boolean;
  feedback_for_generator: string | null;
}

export interface RfpSectionDraftAttempt {
  attempt_number: number;
  body: string;
  confirmed_items: string[];
  pending_validation: string[];
  evaluation: RfpEvaluationResult;
}

export interface RfpResponseSection {
  department_id: string;
  status: "approved" | "needs_human_review";
  attempts_used: number;
  final_draft: RfpSectionDraftAttempt;
  attempts: RfpSectionDraftAttempt[];
}

export interface RfpResponseGenerationStatus {
  ticket_id: string;
  status: "drafting" | "under_evaluation" | "needs_human_review" | "waiting_for_approval" | "done" | "failed";
  sections: RfpResponseSection[];
}

// ---------------------------------------------------------------------
// Milestone 9 Part 3 — approval, arbitration, final document.
// ---------------------------------------------------------------------

export type RfpDecision = "approve" | "reject" | "request_changes";

export interface RfpDepartmentApproval {
  department_id: string;
  approval_status: "pendiente" | "aprobado" | "rechazado";
  attempt_number: number;
  request_changes_count: number;
  request_changes_remaining: number;
  is_pending_decision: boolean;
  draft: RfpSectionDraftAttempt | null;
  approver: string | null;
  decision_notes: string | null;
  approved_at: string | null;
}

export interface RfpCeoApproval {
  required: boolean;
  estimated_annual_value: number | null;
  approval_status: "pendiente" | "aprobado" | "rechazado";
  is_pending_decision: boolean;
  approver: string | null;
  approved_at: string | null;
}

export interface RfpArbitrationEvent {
  id: string;
  trigger_id: "cost-vs-feasibility" | "setup-sla-breach" | "ceo-threshold";
  arbiter: string;
  reason: string;
  affected_department_ids: string[];
  status: "open" | "resolved";
  created_at: string;
  resolved_at: string | null;
}

export interface RfpFinalDocumentSection {
  department_id: string;
  draft: { body: string; confirmed_items: string[]; pending_validation: string[] };
  evaluation: RfpEvaluationResult;
  approver: string | null;
  approved_at: string | null;
}

export interface RfpFinalDocument {
  ticket_id: string;
  sections: RfpFinalDocumentSection[];
  total_estimated_value: number | null;
  generated_at: string;
}

export interface RfpDecisionHistoryEntry {
  decision: RfpDecision;
  approver: string;
  notes: string | null;
  resulting_approval_status: "pendiente" | "aprobado" | "rechazado";
  resulting_attempt_number: number;
  created_at: string;
}

export interface RfpApprovalStatus {
  ticket_id: string;
  status: "waiting_for_approval" | "done" | "failed";
  departments: RfpDepartmentApproval[];
  ceo: RfpCeoApproval | null;
  arbitration_events: RfpArbitrationEvent[];
  final_document: RfpFinalDocument | null;
}
