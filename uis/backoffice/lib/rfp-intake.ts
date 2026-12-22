export type RfpTicketStatus = "analyzing" | "discarded" | "intake_complete" | "failed";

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
