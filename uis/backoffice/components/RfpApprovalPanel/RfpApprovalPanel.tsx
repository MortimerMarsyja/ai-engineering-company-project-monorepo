"use client";

import { useCallback, useEffect, useState } from "react";
import { CheckCircle2, Loader, XCircle } from "lucide-react";
import Button from "@/components/Button";
import ErrorState from "@/components/ErrorState";
import Select from "@/components/Select";
import {
  fetchApprovalStatus,
  fetchDepartmentDecisionHistory,
  fetchFinalDocument,
  fetchResponseGenerationStatus,
  startApprovalWorkflow,
  startResponseGeneration,
  submitCeoDecision,
  submitDepartmentDecision,
} from "@/lib/rfp-intake-api";
import type {
  RfpApprovalStatus,
  RfpDecision,
  RfpDecisionHistoryEntry,
  RfpDepartmentApproval,
  RfpFinalDocument,
  RfpResponseGenerationStatus,
  RfpResponseSection,
  RfpTicketStatus,
} from "@/lib/rfp-intake";

const POLL_INTERVAL_MS = 2500;

const RESPONSE_ACTIVE_STATUSES: RfpTicketStatus[] = ["drafting", "under_evaluation"];
const APPROVAL_RELEVANT_STATUSES: RfpTicketStatus[] = ["needs_human_review", "waiting_for_approval", "done"];

interface RfpApprovalPanelProps {
  ticketId: string;
  ticketStatus: RfpTicketStatus;
}

/** Milestone 9 Parts 2/3 — shows each department's draft + evaluation,
 * its Part 3 approval state, and the approve/reject/request_changes
 * form for whichever section is currently pending a human decision.
 * Self-contained: polls its own Part 2/3 endpoints, independent of the
 * parent ticket list's own (Part 1 only) polling. */
export default function RfpApprovalPanel({ ticketId, ticketStatus }: RfpApprovalPanelProps) {
  const [responseStatus, setResponseStatus] = useState<RfpResponseGenerationStatus | null>(null);
  const [approvalStatus, setApprovalStatus] = useState<RfpApprovalStatus | null>(null);
  const [finalDocument, setFinalDocument] = useState<RfpFinalDocument | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [isStartingResponse, setIsStartingResponse] = useState(false);
  const [isStartingApproval, setIsStartingApproval] = useState(false);

  const loadResponseStatus = useCallback(async () => {
    try {
      setResponseStatus(await fetchResponseGenerationStatus(ticketId));
    } catch (err) {
      setError(err);
    }
  }, [ticketId]);

  const loadApprovalStatus = useCallback(async () => {
    try {
      setApprovalStatus(await fetchApprovalStatus(ticketId));
    } catch {
      // Not started yet for this ticket is an expected, silent state —
      // the "Start approval workflow" button below is the recovery path.
    }
  }, [ticketId]);

  useEffect(() => {
    if (!RESPONSE_ACTIVE_STATUSES.includes(ticketStatus) && !APPROVAL_RELEVANT_STATUSES.includes(ticketStatus)) return;
    loadResponseStatus();
    if (!RESPONSE_ACTIVE_STATUSES.includes(ticketStatus)) return;
    const interval = setInterval(loadResponseStatus, POLL_INTERVAL_MS);
    return () => clearInterval(interval);
  }, [ticketStatus, loadResponseStatus]);

  useEffect(() => {
    if (!APPROVAL_RELEVANT_STATUSES.includes(ticketStatus)) return;
    loadApprovalStatus();
    const interval = setInterval(loadApprovalStatus, POLL_INTERVAL_MS);
    return () => clearInterval(interval);
  }, [ticketStatus, loadApprovalStatus]);

  useEffect(() => {
    if (ticketStatus !== "done") return;
    fetchFinalDocument(ticketId)
      .then(setFinalDocument)
      .catch(() => {});
  }, [ticketStatus, ticketId]);

  const handleStartResponse = async () => {
    setIsStartingResponse(true);
    setError(null);
    try {
      await startResponseGeneration(ticketId);
      await loadResponseStatus();
    } catch (err) {
      setError(err);
    } finally {
      setIsStartingResponse(false);
    }
  };

  const handleStartApproval = async () => {
    setIsStartingApproval(true);
    setError(null);
    try {
      await startApprovalWorkflow(ticketId);
      await loadApprovalStatus();
    } catch (err) {
      setError(err);
    } finally {
      setIsStartingApproval(false);
    }
  };

  if (ticketStatus === "intake_complete") {
    return (
      <div className="mt-4">
        <Button type="button" variant="secondary" onClick={handleStartResponse} disabled={isStartingResponse}>
          {isStartingResponse ? "Starting…" : "Start response generation"}
        </Button>
        {error ? <div className="mt-2"><ErrorState message={toMessage(error)} /></div> : null}
      </div>
    );
  }

  if (!RESPONSE_ACTIVE_STATUSES.includes(ticketStatus) && !APPROVAL_RELEVANT_STATUSES.includes(ticketStatus)) {
    return null;
  }

  return (
    <div className="mt-4 space-y-4">
      {error ? <ErrorState message={toMessage(error)} /> : null}

      {responseStatus
        ? responseStatus.sections.map((section) => {
            const approval = approvalStatus?.departments.find((d) => d.department_id === section.department_id) ?? null;
            return (
              <DepartmentCard
                key={section.department_id}
                ticketId={ticketId}
                section={section}
                approval={approval}
                onDecisionSubmitted={loadApprovalStatus}
              />
            );
          })
        : RESPONSE_ACTIVE_STATUSES.includes(ticketStatus) && (
            <p className="flex items-center gap-2 text-sm text-[#221810]/60">
              <Loader className="size-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
              Loading drafting status…
            </p>
          )}

      {APPROVAL_RELEVANT_STATUSES.includes(ticketStatus) && !approvalStatus ? (
        <Button type="button" variant="secondary" onClick={handleStartApproval} disabled={isStartingApproval}>
          {isStartingApproval ? "Starting…" : "Start approval workflow"}
        </Button>
      ) : null}

      {approvalStatus?.ceo ? <CeoGateCard ticketId={ticketId} ceo={approvalStatus.ceo} onDecisionSubmitted={loadApprovalStatus} /> : null}

      {approvalStatus && approvalStatus.arbitration_events.length > 0 ? (
        <div className="rounded-lg border border-amber-200 bg-amber-50 p-3">
          <h4 className="text-xs font-semibold uppercase tracking-wide text-amber-800">Arbitration</h4>
          <ul className="mt-1 space-y-1 text-sm text-amber-900">
            {approvalStatus.arbitration_events.map((event) => (
              <li key={event.id}>
                <span className="font-medium">{event.trigger_id}</span> — {event.reason} (arbiter: {event.arbiter},{" "}
                {event.status})
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {finalDocument ? (
        <div className="rounded-lg border border-emerald-200 bg-emerald-50 p-3">
          <h4 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-emerald-800">
            <CheckCircle2 className="size-3.5" aria-hidden="true" /> Final document generated
          </h4>
          <dl className="mt-1 text-sm text-emerald-900">
            <div>
              <dt className="inline font-medium">Generated at: </dt>
              <dd className="inline">{finalDocument.generated_at}</dd>
            </div>
            {finalDocument.total_estimated_value != null ? (
              <div>
                <dt className="inline font-medium">Estimated annual value: </dt>
                <dd className="inline">${finalDocument.total_estimated_value.toLocaleString()}</dd>
              </div>
            ) : null}
          </dl>
        </div>
      ) : null}
    </div>
  );
}

function toMessage(err: unknown): string {
  return err instanceof Error ? err.message : "Something went wrong.";
}

const DECISION_OPTIONS: { value: RfpDecision; label: string }[] = [
  { value: "approve", label: "Approve" },
  { value: "reject", label: "Reject" },
  { value: "request_changes", label: "Request changes" },
];

function DepartmentCard({
  ticketId,
  section,
  approval,
  onDecisionSubmitted,
}: {
  ticketId: string;
  section: RfpResponseSection;
  approval: RfpDepartmentApproval | null;
  onDecisionSubmitted: () => void;
}) {
  const [decision, setDecision] = useState<RfpDecision>("approve");
  const [approver, setApprover] = useState("");
  const [notes, setNotes] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<unknown>(null);
  const [history, setHistory] = useState<RfpDecisionHistoryEntry[] | null>(null);
  const draft = approval?.draft ?? section.final_draft;

  const loadHistory = useCallback(() => {
    fetchDepartmentDecisionHistory(ticketId, section.department_id)
      .then(setHistory)
      .catch(() => {});
  }, [ticketId, section.department_id]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!approval) return;
    setSubmitting(true);
    setSubmitError(null);
    try {
      await submitDepartmentDecision(ticketId, section.department_id, decision, approver, approval.attempt_number, notes || null);
      setNotes("");
      onDecisionSubmitted();
      loadHistory();
    } catch (err) {
      setSubmitError(err);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="rounded-lg border border-admin-border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold capitalize text-[#221810]">{section.department_id}</h4>
        <ApprovalBadge approval={approval} fallbackStatus={section.status} />
      </div>

      <details className="mt-2">
        <summary className="cursor-pointer text-sm font-medium text-[#221810]/80">
          Draft (attempt {draft.attempt_number})
        </summary>
        <pre className="mt-1 whitespace-pre-wrap rounded-lg bg-surface-muted p-3 text-sm text-[#221810]">{draft.body}</pre>
        <dl className="mt-2 grid grid-cols-1 gap-1 text-xs text-[#221810]/70 sm:grid-cols-3">
          <div>
            <dt className="font-semibold">Readability</dt>
            <dd>{draft.evaluation.readability.passed ? "Pass" : "Fail"} ({draft.evaluation.readability.score ?? "—"})</dd>
          </div>
          <div>
            <dt className="font-semibold">Relevance</dt>
            <dd>{draft.evaluation.relevance.passed ? "Pass" : `Missing: ${draft.evaluation.relevance.missing_aspects.join(", ")}`}</dd>
          </div>
          <div>
            <dt className="font-semibold">Compliance</dt>
            <dd>
              {draft.evaluation.compliance.passed
                ? "Pass"
                : draft.evaluation.compliance.violations.map((v) => v.reason).join("; ")}
            </dd>
          </div>
        </dl>
      </details>

      <details className="mt-2" onToggle={(e) => e.currentTarget.open && !history && loadHistory()}>
        <summary className="cursor-pointer text-sm font-medium text-[#221810]/80">Decision history</summary>
        {history === null ? (
          <p className="mt-1 text-xs text-[#221810]/55">Loading…</p>
        ) : history.length === 0 ? (
          <p className="mt-1 text-xs text-[#221810]/55">No decisions recorded yet.</p>
        ) : (
          <ol className="mt-1 space-y-1 text-xs text-[#221810]/70">
            {history.map((entry, i) => (
              <li key={i}>
                <span className="font-semibold">{entry.decision}</span> by {entry.approver} on {entry.created_at}
                {entry.notes ? ` — "${entry.notes}"` : ""} → {entry.resulting_approval_status} (attempt{" "}
                {entry.resulting_attempt_number})
              </li>
            ))}
          </ol>
        )}
      </details>

      {approval?.is_pending_decision ? (
        <form onSubmit={handleSubmit} className="mt-3 space-y-2 border-t border-admin-border pt-3">
          <p className="text-xs text-[#221810]/60">
            {approval.request_changes_remaining} request-changes round(s) remaining.
          </p>
          <Select
            label="Decision"
            value={decision}
            onChange={(v) => setDecision(v)}
            options={
              approval.request_changes_remaining > 0
                ? DECISION_OPTIONS
                : DECISION_OPTIONS.filter((o) => o.value !== "request_changes")
            }
          />
          <label className="flex flex-col gap-1.5 text-sm">
            <span className="font-medium text-[#221810]/80">Approver name</span>
            <input
              type="text"
              required
              value={approver}
              onChange={(e) => setApprover(e.target.value)}
              placeholder="e.g. Camila Ospina"
              className="w-full rounded-lg border border-admin-border bg-white px-3 py-2 text-sm text-[#221810] focus:border-brasa-red focus:outline-none focus:ring-2 focus:ring-brasa-red/20"
            />
          </label>
          <label className="flex flex-col gap-1.5 text-sm">
            <span className="font-medium text-[#221810]/80">Notes {decision === "request_changes" ? "(required)" : "(optional)"}</span>
            <textarea
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              rows={2}
              required={decision === "request_changes"}
              className="w-full rounded-lg border border-admin-border bg-white px-3 py-2 text-sm text-[#221810] focus:border-brasa-red focus:outline-none focus:ring-2 focus:ring-brasa-red/20"
            />
          </label>
          {submitError ? <ErrorState message={toMessage(submitError)} /> : null}
          <Button type="submit" variant="primary" size="sm" disabled={submitting}>
            {submitting ? "Submitting…" : "Submit decision"}
          </Button>
        </form>
      ) : approval ? (
        <p className="mt-2 text-xs text-[#221810]/60">
          Decided by {approval.approver ?? "—"}
          {approval.decision_notes ? `: ${approval.decision_notes}` : ""}
        </p>
      ) : null}
    </div>
  );
}

function ApprovalBadge({ approval, fallbackStatus }: { approval: RfpDepartmentApproval | null; fallbackStatus: string }) {
  const status = approval?.approval_status ?? (fallbackStatus === "needs_human_review" ? "pendiente" : "pendiente");
  const classes: Record<string, string> = {
    pendiente: "bg-amber-50 text-amber-700 border-amber-200",
    aprobado: "bg-emerald-50 text-emerald-700 border-emerald-200",
    rechazado: "bg-error-bg text-brasa-error border-error-border",
  };
  const icon = status === "aprobado" ? <CheckCircle2 className="mr-1 size-3" aria-hidden="true" /> : status === "rechazado" ? <XCircle className="mr-1 size-3" aria-hidden="true" /> : null;
  return (
    <span className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold ${classes[status]}`} role="status">
      {icon}
      {status}
    </span>
  );
}

function CeoGateCard({
  ticketId,
  ceo,
  onDecisionSubmitted,
}: {
  ticketId: string;
  ceo: NonNullable<RfpApprovalStatus["ceo"]>;
  onDecisionSubmitted: () => void;
}) {
  const [approver, setApprover] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<unknown>(null);

  const decide = async (decision: "approve" | "reject") => {
    setSubmitting(true);
    setSubmitError(null);
    try {
      await submitCeoDecision(ticketId, decision, approver);
      onDecisionSubmitted();
    } catch (err) {
      setSubmitError(err);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="rounded-lg border border-admin-border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold text-[#221810]">CEO approval</h4>
        <span className="text-xs text-[#221810]/60">{ceo.approval_status}</span>
      </div>
      <p className="mt-1 text-xs text-[#221810]/60">
        Estimated annual value: {ceo.estimated_annual_value != null ? `$${ceo.estimated_annual_value.toLocaleString()}` : "—"}
      </p>
      {ceo.is_pending_decision ? (
        <div className="mt-2 flex flex-wrap items-end gap-2">
          <label className="flex flex-col gap-1.5 text-sm">
            <span className="font-medium text-[#221810]/80">Approver name</span>
            <input
              type="text"
              required
              value={approver}
              onChange={(e) => setApprover(e.target.value)}
              placeholder="Mariana Restrepo"
              className="rounded-lg border border-admin-border bg-white px-3 py-2 text-sm text-[#221810] focus:border-brasa-red focus:outline-none focus:ring-2 focus:ring-brasa-red/20"
            />
          </label>
          <Button type="button" variant="primary" size="sm" disabled={submitting} onClick={() => decide("approve")}>
            Approve
          </Button>
          <Button type="button" variant="danger" size="sm" disabled={submitting} onClick={() => decide("reject")}>
            Reject
          </Button>
        </div>
      ) : (
        <p className="mt-1 text-xs text-[#221810]/60">Decided by {ceo.approver ?? "—"}</p>
      )}
      {submitError ? <ErrorState message={toMessage(submitError)} /> : null}
    </div>
  );
}
