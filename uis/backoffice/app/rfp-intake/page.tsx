"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { FileText, Loader, Upload } from "lucide-react";
import PageSkeleton, { usePageLoading } from "@/components/PageSkeleton";
import PageHeader from "@/components/PageHeader";
import Card from "@/components/Card";
import ErrorState from "@/components/ErrorState";
import Button from "@/components/Button";
import RfpApprovalPanel from "@/components/RfpApprovalPanel";
import { uploadRfp, fetchRfpTicket } from "@/lib/rfp-intake-api";
import type { RfpTicketStatusDetail } from "@/lib/rfp-intake";

const POLL_INTERVAL_MS = 2500;

export default function RfpIntakePage() {
  return (
    <PageSkeleton>
      <RfpIntakeContent />
    </PageSkeleton>
  );
}

function RfpIntakeContent() {
  const sessionLoading = usePageLoading();
  const fileInputRef = useRef<HTMLInputElement>(null);

  const [tickets, setTickets] = useState<RfpTicketStatusDetail[]>([]);
  const [isUploading, setIsUploading] = useState(false);
  const [uploadError, setUploadError] = useState<unknown>(null);

  const pollTicket = useCallback((ticketId: string) => {
    const interval = setInterval(async () => {
      try {
        const detail = await fetchRfpTicket(ticketId);
        setTickets((prev) => prev.map((t) => (t.ticket_id === ticketId ? detail : t)));
        if (detail.status !== "analyzing") {
          clearInterval(interval);
        }
      } catch {
        // A transient read failure shouldn't stop polling — the next tick
        // retries; the ticket row already shown keeps its last known state.
      }
    }, POLL_INTERVAL_MS);
    return interval;
  }, []);

  const handleFileChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    if (file.type !== "application/pdf" && !file.name.toLowerCase().endsWith(".pdf")) {
      setUploadError(new Error("Please upload a PDF file."));
      return;
    }

    setIsUploading(true);
    setUploadError(null);
    try {
      const submission = await uploadRfp(file);
      const initial: RfpTicketStatusDetail = {
        ticket_id: submission.ticket_id,
        status: "analyzing",
        original_filename: file.name,
        discard_reason: null,
        failure_reason: null,
        document_style: null,
        client_name: null,
        location: null,
        service_type: null,
        scope: null,
        deadline: null,
        budget_range: null,
        departments_needed: null,
        missing_figures: null,
        char_count: null,
        word_count: null,
        flesch_kincaid_grade: null,
        flesch_kincaid_score: null,
        readability_unavailable_reason: null,
        department_sections: [],
        handoff: null,
      };
      setTickets((prev) => [initial, ...prev]);
      pollTicket(submission.ticket_id);
    } catch (err) {
      setUploadError(err);
    } finally {
      setIsUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  useEffect(() => {
    // Nothing to resume on mount — tickets live only in this session's
    // state (no GET /rfp-intake/tickets listing endpoint exists yet;
    // Part 1 only exposes per-ticket status). A page refresh loses the
    // in-progress list, which is an accepted, documented limitation —
    // see docs/designs/rfp-intake.md.
  }, [sessionLoading]);

  return (
    <div className="space-y-8">
      <PageHeader
        title="RFP Intake"
        description="Upload an incoming RFP (PDF) to classify it and route it to the right Brasaland departments."
      />

      <Card title="Upload a new RFP">
        <div className="flex flex-col gap-4 p-4 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <p className="text-sm text-[#221810]/70">
              Accepts formal and informal RFPs as PDF. An unrelated or scope-less document will be
              discarded automatically by the classifier.
            </p>
          </div>
          <div className="shrink-0">
            <input
              ref={fileInputRef}
              type="file"
              accept="application/pdf,.pdf"
              onChange={handleFileChange}
              disabled={isUploading}
              className="hidden"
              id="rfp-file-input"
              aria-label="Upload RFP PDF"
            />
            <Button
              type="button"
              variant="primary"
              leftIcon={isUploading ? <Loader className="size-4 animate-spin" aria-hidden="true" /> : <Upload className="size-4" aria-hidden="true" />}
              disabled={isUploading}
              onClick={() => fileInputRef.current?.click()}
            >
              {isUploading ? "Uploading…" : "Upload RFP (PDF)"}
            </Button>
          </div>
        </div>
        {uploadError ? (
          <div className="px-4 pb-4">
            <ErrorState
              message={uploadError instanceof Error ? uploadError.message : "We couldn't upload that RFP."}
            />
          </div>
        ) : null}
      </Card>

      <div className="space-y-4">
        {tickets.length === 0 ? (
          <p className="text-sm text-[#221810]/55">No RFPs uploaded yet this session.</p>
        ) : (
          tickets.map((ticket) => <RfpTicketCard key={ticket.ticket_id} ticket={ticket} />)
        )}
      </div>
    </div>
  );
}

// Part 1's own metadata/handoff never disappears once Part 2/3 start
// working on the same ticket (see app.services.rfp_intake's module
// docstring) — so this card keeps showing it, and the Part 2/3 panel
// below it, for every status from intake_complete onward.
const INTAKE_COMPLETE_OR_LATER: RfpTicketStatusDetail["status"][] = [
  "intake_complete",
  "drafting",
  "under_evaluation",
  "needs_human_review",
  "waiting_for_approval",
  "done",
];

const STATUS_LABEL: Record<RfpTicketStatusDetail["status"], string> = {
  analyzing: "Analyzing…",
  discarded: "Discarded",
  intake_complete: "Intake complete",
  failed: "Failed",
  drafting: "Drafting…",
  under_evaluation: "Under evaluation…",
  needs_human_review: "Needs human review",
  waiting_for_approval: "Waiting for approval",
  done: "Done",
};

const STATUS_CLASSNAME: Record<RfpTicketStatusDetail["status"], string> = {
  analyzing: "bg-amber-50 text-amber-700 border-amber-200",
  discarded: "bg-zinc-100 text-zinc-600 border-zinc-200",
  intake_complete: "bg-emerald-50 text-emerald-700 border-emerald-200",
  failed: "bg-error-bg text-brasa-error border-error-border",
  drafting: "bg-amber-50 text-amber-700 border-amber-200",
  under_evaluation: "bg-amber-50 text-amber-700 border-amber-200",
  needs_human_review: "bg-amber-50 text-amber-700 border-amber-200",
  waiting_for_approval: "bg-amber-50 text-amber-700 border-amber-200",
  done: "bg-emerald-50 text-emerald-700 border-emerald-200",
};

function RfpTicketCard({ ticket }: { ticket: RfpTicketStatusDetail }) {
  return (
    <Card>
      <div className="p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <FileText className="size-4 shrink-0 text-[#221810]/50" aria-hidden="true" />
            <span className="truncate text-sm font-medium text-[#221810]">{ticket.original_filename}</span>
          </div>
          <span
            className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold ${STATUS_CLASSNAME[ticket.status]}`}
            role="status"
          >
            {ticket.status === "analyzing" || ticket.status === "drafting" || ticket.status === "under_evaluation" ? (
              <Loader className="mr-1 size-3 animate-spin motion-reduce:animate-none" aria-hidden="true" />
            ) : null}
            {STATUS_LABEL[ticket.status]}
          </span>
        </div>

        {ticket.status === "discarded" && ticket.discard_reason ? (
          <p className="mt-3 text-sm text-[#221810]/70">
            <span className="font-semibold">Reason: </span>
            {ticket.discard_reason}
          </p>
        ) : null}

        {ticket.status === "failed" && ticket.failure_reason ? (
          <ErrorState message={`Processing failed: ${ticket.failure_reason}`} />
        ) : null}

        {INTAKE_COMPLETE_OR_LATER.includes(ticket.status) ? (
          <div className="mt-4 space-y-4">
            <dl className="grid grid-cols-1 gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
              <Field label="Client" value={ticket.client_name} />
              <Field label="Location" value={ticket.location} />
              <Field label="Service type" value={ticket.service_type} />
              <Field label="Deadline" value={ticket.deadline} />
              <Field label="Budget range" value={ticket.budget_range} />
              <Field
                label="Departments involved"
                value={ticket.handoff?.departments_involved.join(", ") ?? null}
              />
            </dl>
            {ticket.missing_figures && ticket.missing_figures.length > 0 ? (
              <p className="text-sm text-[#221810]/70">
                <span className="font-semibold">Missing from the original document: </span>
                {ticket.missing_figures.join(", ")}
              </p>
            ) : null}
            {ticket.handoff ? (
              <div>
                <h3 className="text-xs font-semibold uppercase tracking-wide text-[#221810]/50">
                  Handoff summary for Sales
                </h3>
                <pre className="mt-1 whitespace-pre-wrap rounded-lg bg-surface-muted p-3 text-sm text-[#221810]">
                  {ticket.handoff.summary}
                </pre>
              </div>
            ) : null}
            {ticket.department_sections.length > 0 ? (
              <div className="space-y-3">
                {ticket.department_sections.map((section) => (
                  <div key={section.department_id} className="rounded-lg border border-admin-border p-3">
                    <h4 className="text-sm font-semibold capitalize text-[#221810]">{section.department_id}</h4>
                    {section.key_aspects.length > 0 ? (
                      <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm text-[#221810]/80">
                        {section.key_aspects.map((aspect, i) => (
                          <li key={i}>{aspect}</li>
                        ))}
                      </ul>
                    ) : null}
                    {section.open_questions.length > 0 ? (
                      <div className="mt-2">
                        <span className="text-xs font-semibold uppercase tracking-wide text-[#221810]/50">
                          Open questions
                        </span>
                        <ul className="mt-0.5 list-disc space-y-0.5 pl-5 text-sm text-[#221810]/70">
                          {section.open_questions.map((q, i) => (
                            <li key={i}>{q}</li>
                          ))}
                        </ul>
                      </div>
                    ) : null}
                  </div>
                ))}
              </div>
            ) : null}
            <RfpApprovalPanel ticketId={ticket.ticket_id} ticketStatus={ticket.status} />
          </div>
        ) : null}
      </div>
    </Card>
  );
}

function Field({ label, value }: { label: string; value: string | null }) {
  return (
    <div>
      <dt className="text-xs font-semibold uppercase tracking-wide text-[#221810]/50">{label}</dt>
      <dd className="text-[#221810]">{value ?? "—"}</dd>
    </div>
  );
}
