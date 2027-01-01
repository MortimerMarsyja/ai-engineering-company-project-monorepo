"""Milestone 9 — full lifecycle E2E (criteria 13/14/15 of the Part 3
acceptance pass): the SAME ticket_id through Part 1 (intake) -> Part 2
(drafting + evaluation) -> Part 3 (approval, arbitration gate, final
document), using the REAL pipeline/service entry points throughout —
never a shortcut data fixture that skips a part.

Only the LLM gateway boundary (`llm_client.call_structured`, in all
three pipelines) is mocked — same boundary every other test in this repo
mocks at (Part 1's test_rfp_intake_classifier.py, Part 2's
test_rfp_response_generation.py, Part 3's own tests). Everything else —
classification, metadata extraction, department workers, the generator
<->evaluator retry loop, the LangGraph interrupt/resume cycle, the
arbitration check, the once-only final-document write — runs for real.

Part 3's approvals are submitted through
`app.services.rfp_approval_completion.resume_department_decision`/
`resume_ceo_decision` — the exact same functions
`app/tasks/rfp_approval_completion.py` (and therefore the real
`POST .../approval/{department}/resume` HTTP endpoint) calls. This is
the "punto de entrada real de resume, o su equivalente programático"
criterion 14 asks for: no internal state is poked directly.

Reproduce this test alone with:

    cd services/api
    uv run --extra test pytest tests/test_rfp_e2e_full_lifecycle.py -v

(or, from the repo root: `cd services/api && uv run --extra test pytest
tests/test_rfp_e2e_full_lifecycle.py -v`). No Postgres/Redis/Celery/real
LLM gateway is required — the `sql_engine` fixture gives a real,
isolated SQLite database (DDL + CRUD, not a mock), and the LangGraph
checkpointer is a throwaway on-disk SQLite file under `tmp_path`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from app.services import rfp_approval_completion as approval_svc
from app.services import rfp_intake, rfp_response_generation

pytestmark = pytest.mark.usefixtures("sql_engine")

_PIPELINES_DIR = Path(__file__).resolve().parents[3] / "data" / "pipelines"
if str(_PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(_PIPELINES_DIR))

import rfp_approval_completion.checkpointer as approval_checkpointer  # noqa: E402
import rfp_approval_completion.pipeline as approval_pipeline  # noqa: E402
import rfp_intake.pipeline as rfp_intake_pipeline  # noqa: E402
import rfp_intake.llm_client as rfp_intake_llm_client  # noqa: E402
import rfp_response_generation.evaluators as rrg_evaluators  # noqa: E402
import rfp_response_generation.generator as rrg_generator  # noqa: E402
import rfp_response_generation.orchestrator as rrg_orchestrator  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_checkpointer(tmp_path, monkeypatch):
    monkeypatch.setenv("RFP_APPROVAL_CHECKPOINT_DB_PATH", str(tmp_path / "checkpoints.sqlite"))
    approval_checkpointer.reset_checkpointer_for_tests()
    approval_pipeline.reset_compiled_graphs_for_tests()
    yield
    approval_checkpointer.reset_checkpointer_for_tests()
    approval_pipeline.reset_compiled_graphs_for_tests()


_MARKDOWN_RFP = """\
# Solicitud de Catering Semanal — Andes Tech Solutions

Andes Tech Solutions (Medellín, Colombia) solicita una propuesta de
catering semanal recurrente para 220 empleados en su sede principal,
bajo un contrato de 12 meses, usando el menú estándar de Brasaland (no
se requiere un menú ni un estándar de calidad nuevo). El presupuesto
estimado es de 12.000 a 14.000 USD al año. La fecha límite para recibir
la propuesta es el 15 de marzo. El servicio debe incluir almuerzo de
lunes a viernes, con posibilidad de eventos corporativos ocasionales.
Este es un documento suficientemente largo como para que el cálculo de
legibilidad de py-readability-metrics tenga material de sobra con el que
trabajar, repitiendo un poco el contexto de la solicitud: Andes Tech
Solutions es una empresa de tecnología con oficinas en Medellín que
quiere reemplazar su proveedor de catering actual por uno más confiable,
con reportes de calidad mensuales y flexibilidad para eventos especiales
ocasionales a lo largo del año contractual completo de doce meses.
"""


def _fake_intake_llm(*, system_prompt: str, user_prompt: str, **kwargs) -> dict:
    if "intake classifier" in system_prompt.lower():
        return {"is_rfp": True, "reason": "Solicitud real con cliente, alcance, presupuesto y fecha límite.", "document_style": "informal"}
    if "extract structured metadata" in system_prompt.lower():
        return {
            "client_name": "Andes Tech Solutions",
            "location": "Medellín, Colombia",
            "service_type": "catering semanal recurrente",
            "scope": "almuerzo de lunes a viernes para 220 empleados",
            "deadline": "2027-03-15",
            "budget_range": "~12-14k USD/año",
            "departments_needed": ["marketing", "operaciones"],
            "missing_figures": [],
        }
    # A department worker call.
    if "marketing y experiencia digital" in system_prompt.lower():
        return {
            "key_aspects": ["Contrato de 12 meses", "220 empleados", "Menú estándar, sin desarrollo nuevo"],
            "open_questions": [],
        }
    return {  # Operaciones de Restaurante
        "key_aspects": ["Almuerzo L-V para 220 empleados", "Eventos corporativos ocasionales"],
        "open_questions": ["Capacidad de cocina/personal exacta no indicada"],
    }


def test_full_lifecycle_same_ticket_id_through_all_three_parts(monkeypatch):
    # ------------------------------------------------------------------
    # Part 1 — Intake. Briefing §2.1 (department registry), §3/§4
    # (accept/reject criteria), §2.3 (persisted entities).
    # ------------------------------------------------------------------
    monkeypatch.setattr(rfp_intake_llm_client, "call_structured", _fake_intake_llm)

    ticket_id = rfp_intake.create_ticket(
        raw_pdf_path="data/raw/rfp_intake/e2e/request.pdf", original_filename="andes-tech-request.pdf", created_by=None
    )

    result = rfp_intake_pipeline.run_intake_from_markdown(_MARKDOWN_RFP)
    assert result.decision == "accepted"

    rfp_intake.save_metadata_and_readability(
        ticket_id,
        document_style=result.classification.document_style,
        client_name=result.metadata.client_name,
        location=result.metadata.location,
        service_type=result.metadata.service_type,
        scope=result.metadata.scope,
        deadline=result.metadata.deadline,
        budget_range=result.metadata.budget_range,
        departments_needed=result.metadata.departments_needed,
        missing_figures=result.metadata.missing_figures,
        char_count=result.readability.char_count,
        word_count=result.readability.word_count,
        flesch_kincaid_grade=result.readability.flesch_kincaid_grade,
        flesch_kincaid_score=result.readability.flesch_kincaid_score,
        readability_unavailable_reason=result.readability.readability_unavailable_reason,
    )
    for department_result in result.department_results:
        rfp_intake.upsert_department_section(
            ticket_id,
            department_id=department_result.department_id,
            key_aspects=department_result.key_aspects,
            open_questions=department_result.open_questions,
        )
    rfp_intake.save_handoff_and_complete(
        ticket_id,
        departments_involved=result.handoff.departments_involved,
        summary=result.handoff.summary,
        open_questions_by_department=[
            {"department_id": item.department_id, "questions": item.questions} for item in result.handoff.open_questions_by_department
        ],
    )

    ticket = rfp_intake.get_ticket(ticket_id)
    assert ticket["id"] == ticket_id  # same ticket_id, Part 1 -> here
    assert rfp_intake.API_STATUS_BY_DB_STATUS[ticket["status"]] == "intake_complete"
    sections = {s["department_id"]: s for s in rfp_intake.get_department_sections(ticket_id)}
    assert set(sections) == {"marketing", "operaciones"}

    # ------------------------------------------------------------------
    # Part 2 — Drafting + evaluation. Briefing §2.1 (department sections),
    # §5 (compliance restrictions, enforced by the evaluator).
    # `operaciones`' FIRST draft deliberately violates §5's 10-business-day
    # setup/delivery rule, forcing a real generator<->evaluator retry —
    # so the eventually-approved body is NOT attempt 1's body, proving the
    # final document later holds the REVISION that actually passed, not
    # whatever was drafted first.
    # ------------------------------------------------------------------
    operaciones_calls = {"n": 0}

    def fake_response_generation_llm(*, system_prompt: str, user_prompt: str, **kwargs) -> dict:
        if "check whether a proposal section" in system_prompt.lower():
            return {"missing_aspects": []}
        is_operaciones = "operaciones de restaurante" in system_prompt.lower()
        if is_operaciones:
            operaciones_calls["n"] += 1
            if operaciones_calls["n"] == 1:
                body = (
                    "Montaje e instalación en 5 días hábiles. Calidad consistente, experiencia cálida, "
                    "velocidad de servicio. Precio: USD 45 / COP 180000 por evento. Válido por 30 días."
                )
            else:
                body = (
                    "Montaje e instalación en 12 días hábiles (corregido). Calidad consistente, experiencia "
                    "cálida, velocidad de servicio. Precio: USD 45 / COP 180000 por evento. Válido por 30 días."
                )
            return {"body": body, "confirmed_items": ["220 empleados"], "pending_validation": []}
        body = (
            "Contrato de 12 meses con menú estándar. Calidad consistente, experiencia cálida, velocidad de "
            "servicio. Precio: USD 1100 / COP 4400000 al mes. Válido por 30 días."
        )
        return {"body": body, "confirmed_items": ["Contrato de 12 meses"], "pending_validation": []}

    monkeypatch.setattr(rrg_generator.llm_client, "call_structured", fake_response_generation_llm)
    monkeypatch.setattr(rrg_evaluators.llm_client, "call_structured", fake_response_generation_llm)

    department_inputs = [
        rrg_orchestrator.DepartmentSectionInput(
            department_id=section["department_id"], key_aspects=section["key_aspects"], open_questions=section["open_questions"]
        )
        for section in sections.values()
    ]

    def on_phase_change(department_id: str, phase: str) -> None:
        rfp_response_generation.set_phase_status(ticket_id, phase)

    response_result = rrg_orchestrator.run_response_generation(department_inputs, on_phase_change=on_phase_change)

    response_sections = []
    for department_result in response_result.department_results:
        for attempt in department_result.attempts:
            readability, relevance, compliance = _evaluation_dicts(attempt.evaluation)
            rfp_response_generation.record_section_attempt(
                ticket_id,
                department_id=department_result.department_id,
                attempt_number=attempt.attempt_number,
                draft_content=_draft_dict(attempt.draft),
                readability=readability,
                relevance=relevance,
                compliance=compliance,
                overall_pass=attempt.evaluation.overall_pass,
                feedback_for_generator=attempt.evaluation.feedback_for_generator,
            )
        final_attempt = department_result.final_attempt
        readability, relevance, compliance = _evaluation_dicts(final_attempt.evaluation)
        response_sections.append(
            {
                "department_id": department_result.department_id,
                "status": department_result.status,
                "attempts_used": len(department_result.attempts),
                "final_draft": _draft_dict(final_attempt.draft),
                "final_evaluation": {
                    "readability": readability,
                    "relevance": relevance,
                    "compliance": compliance,
                    "overall_pass": final_attempt.evaluation.overall_pass,
                    "feedback_for_generator": final_attempt.evaluation.feedback_for_generator,
                },
            }
        )

    rfp_response_generation.save_response_handoff_and_finalize(
        ticket_id, sections=response_sections, ticket_status=response_result.ticket_status
    )

    ticket = rfp_intake.get_ticket(ticket_id)
    assert ticket["id"] == ticket_id  # still the SAME ticket_id
    assert rfp_intake.API_STATUS_BY_DB_STATUS[ticket["status"]] == "waiting_for_approval"

    operaciones_section = next(s for s in response_sections if s["department_id"] == "operaciones")
    assert operaciones_section["status"] == "approved"
    assert operaciones_section["attempts_used"] == 2  # the retry actually happened
    assert "12 días hábiles" in operaciones_section["final_draft"]["body"]  # the CORRECTED body, not attempt 1's

    # ------------------------------------------------------------------
    # Part 3 — Approval, arbitration, final document. Briefing §2.1/§6
    # (named department approvers), §7 (arbitration triggers/fixed
    # arbiters), §2.3 (FinalDocument format).
    # ------------------------------------------------------------------
    approval_svc.start_approval_workflow(ticket_id)

    ticket = rfp_intake.get_ticket(ticket_id)
    assert ticket["id"] == ticket_id  # still the SAME ticket_id, Part 3 now
    assert rfp_intake.API_STATUS_BY_DB_STATUS[ticket["status"]] == "waiting_for_approval"
    assert approval_svc.get_ceo_approval(ticket_id) is None  # ~12-14k USD/año, well under the 50k threshold (§6)

    marketing_approval = approval_svc.get_section_approval(ticket_id, "marketing")
    approval_svc.resume_department_decision(
        ticket_id, "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=marketing_approval["current_attempt_number"]
    )
    approval_svc.run_arbitration_and_maybe_finalize(ticket_id)

    operaciones_approval = approval_svc.get_section_approval(ticket_id, "operaciones")
    approval_svc.resume_department_decision(
        ticket_id, "operaciones", decision="approve", approver="Felipe Guerrero", notes=None, reviewed_attempt_number=operaciones_approval["current_attempt_number"]
    )
    result = approval_svc.run_arbitration_and_maybe_finalize(ticket_id)
    assert result["finalized"] is True

    ticket = rfp_intake.get_ticket(ticket_id)
    assert ticket["id"] == ticket_id  # still the SAME ticket_id at the very end
    assert rfp_intake.API_STATUS_BY_DB_STATUS[ticket["status"]] == "done"

    final_document = approval_svc.get_final_document(ticket_id)
    assert final_document is not None
    assert final_document["ticket_id"] == ticket_id
    sections_by_department = {s["department_id"]: s for s in final_document["sections"]}
    assert set(sections_by_department) == {"marketing", "operaciones"}
    # The final document must carry the REVISION that was actually
    # approved (attempt 2's corrected body), never the rejected attempt 1.
    assert "12 días hábiles" in sections_by_department["operaciones"]["draft"]["body"]
    assert "5 días hábiles" not in sections_by_department["operaciones"]["draft"]["body"]
    assert sections_by_department["marketing"]["approver"] == "Camila Ospina"
    assert sections_by_department["operaciones"]["approver"] == "Felipe Guerrero"


def test_full_lifecycle_needs_human_review_then_part3_request_changes_then_approve(monkeypatch):
    """Adversarial path for criterion 15: `operaciones` exhausts Part 2's
    OWN retry budget (every attempt there keeps violating §5's 10-day
    SLA rule) and arrives at Part 3 as `needs_human_review` — Part 3 must
    still gate it behind the SAME interrupt (criterion 1), and a human
    `request_changes` there must produce the body that actually gets
    approved and lands in the final document, not Part 2's last failing
    attempt."""
    monkeypatch.setattr(rfp_intake_llm_client, "call_structured", _fake_intake_llm)

    ticket_id = rfp_intake.create_ticket(raw_pdf_path="data/raw/rfp_intake/e2e2/request.pdf", original_filename="andes-tech-request.pdf", created_by=None)
    result = rfp_intake_pipeline.run_intake_from_markdown(_MARKDOWN_RFP)
    rfp_intake.save_metadata_and_readability(
        ticket_id,
        document_style=result.classification.document_style,
        client_name=result.metadata.client_name,
        location=result.metadata.location,
        service_type=result.metadata.service_type,
        scope=result.metadata.scope,
        deadline=result.metadata.deadline,
        budget_range=result.metadata.budget_range,
        departments_needed=result.metadata.departments_needed,
        missing_figures=result.metadata.missing_figures,
        char_count=result.readability.char_count,
        word_count=result.readability.word_count,
        flesch_kincaid_grade=result.readability.flesch_kincaid_grade,
        flesch_kincaid_score=result.readability.flesch_kincaid_score,
        readability_unavailable_reason=result.readability.readability_unavailable_reason,
    )
    for department_result in result.department_results:
        rfp_intake.upsert_department_section(ticket_id, department_id=department_result.department_id, key_aspects=department_result.key_aspects, open_questions=department_result.open_questions)
    rfp_intake.save_handoff_and_complete(
        ticket_id,
        departments_involved=result.handoff.departments_involved,
        summary=result.handoff.summary,
        open_questions_by_department=[{"department_id": item.department_id, "questions": item.questions} for item in result.handoff.open_questions_by_department],
    )
    sections = {s["department_id"]: s for s in rfp_intake.get_department_sections(ticket_id)}

    operaciones_calls = {"n": 0}

    def fake_llm(*, system_prompt: str, user_prompt: str, **kwargs) -> dict:
        if "check whether a proposal section" in system_prompt.lower():
            return {"missing_aspects": []}
        if "operaciones de restaurante" in system_prompt.lower():
            operaciones_calls["n"] += 1
            # Every Part-2 attempt (1-3) keeps violating the SLA rule —
            # Part 2 exhausts its own budget and hands this to Part 3 as
            # needs_human_review. Only the 4th call (Part 3's forced
            # request_changes regeneration) actually fixes it.
            days = 5 if operaciones_calls["n"] <= 3 else 12
            body = (
                f"Montaje e instalación en {days} días hábiles. Calidad consistente, experiencia cálida, "
                "velocidad de servicio. Precio: USD 45 / COP 180000 por evento. Válido por 30 días."
            )
            return {"body": body, "confirmed_items": [], "pending_validation": []}
        body = (
            "Contrato de 12 meses con menú estándar. Calidad consistente, experiencia cálida, velocidad de "
            "servicio. Precio: USD 1100 / COP 4400000 al mes. Válido por 30 días."
        )
        return {"body": body, "confirmed_items": [], "pending_validation": []}

    monkeypatch.setattr(rrg_generator.llm_client, "call_structured", fake_llm)
    monkeypatch.setattr(rrg_evaluators.llm_client, "call_structured", fake_llm)

    department_inputs = [
        rrg_orchestrator.DepartmentSectionInput(department_id=s["department_id"], key_aspects=s["key_aspects"], open_questions=s["open_questions"])
        for s in sections.values()
    ]
    response_result = rrg_orchestrator.run_response_generation(
        department_inputs, on_phase_change=lambda d, p: rfp_response_generation.set_phase_status(ticket_id, p)
    )

    response_sections = []
    for department_result in response_result.department_results:
        for attempt in department_result.attempts:
            readability, relevance, compliance = _evaluation_dicts(attempt.evaluation)
            rfp_response_generation.record_section_attempt(
                ticket_id, department_id=department_result.department_id, attempt_number=attempt.attempt_number,
                draft_content=_draft_dict(attempt.draft), readability=readability, relevance=relevance, compliance=compliance,
                overall_pass=attempt.evaluation.overall_pass, feedback_for_generator=attempt.evaluation.feedback_for_generator,
            )
        final_attempt = department_result.final_attempt
        readability, relevance, compliance = _evaluation_dicts(final_attempt.evaluation)
        response_sections.append({
            "department_id": department_result.department_id, "status": department_result.status,
            "attempts_used": len(department_result.attempts), "final_draft": _draft_dict(final_attempt.draft),
            "final_evaluation": {"readability": readability, "relevance": relevance, "compliance": compliance, "overall_pass": final_attempt.evaluation.overall_pass, "feedback_for_generator": final_attempt.evaluation.feedback_for_generator},
        })
    rfp_response_generation.save_response_handoff_and_finalize(ticket_id, sections=response_sections, ticket_status=response_result.ticket_status)

    operaciones_section = next(s for s in response_sections if s["department_id"] == "operaciones")
    assert operaciones_section["status"] == "needs_human_review"  # Part 2 genuinely exhausted its own budget
    assert operaciones_calls["n"] == 3

    ticket = rfp_intake.get_ticket(ticket_id)
    assert rfp_intake.API_STATUS_BY_DB_STATUS[ticket["status"]] == "needs_human_review"

    # Part 3: the needs_human_review section still goes through the SAME
    # interrupt gate (criterion 1) before ANY decision can apply.
    #
    # §7's own resolution rule for `setup-sla-breach` is "Forzar
    # request_changes... en todas partes" — a deterministic, automatic
    # action, not something that waits for a human to notice first. So
    # `start_approval_workflow` (which always runs one arbitration pass
    # right after seeding every department) detects operaciones' known
    # SLA violation IMMEDIATELY and the fixed arbiter (Felipe Guerrero)
    # forces the correction BEFORE any human ever looks at the ticket —
    # confirmed below: by the time this call returns, the regeneration
    # (call #4, the one that actually fixes the SLA) has already run,
    # and the arbitration event it opened has already been resolved in
    # the SAME pass (see the fix in run_arbitration_and_maybe_finalize's
    # docstring/comment — this E2E test is what surfaced that bug).
    approval_svc.start_approval_workflow(ticket_id)
    operaciones_approval = approval_svc.get_section_approval(ticket_id, "operaciones")
    assert operaciones_approval["approval_status"] == "pendiente"  # still needs a human approve/reject
    assert operaciones_approval["current_attempt_number"] == 4
    assert operaciones_approval["approver"] == "Felipe Guerrero"  # the ARBITER's forced correction, not a human's yet
    assert operaciones_calls["n"] == 4
    events = approval_svc.get_all_arbitration_events(ticket_id)
    assert len(events) == 1 and events[0]["trigger_id"] == "setup-sla-breach"
    assert events[0]["status"] == "resolved"  # the fix already landed — nothing left open to block finalization

    approval_svc.resume_department_decision(
        ticket_id, "operaciones", decision="approve", approver="Felipe Guerrero", notes=None, reviewed_attempt_number=operaciones_approval["current_attempt_number"]
    )
    marketing_approval = approval_svc.get_section_approval(ticket_id, "marketing")
    approval_svc.resume_department_decision(
        ticket_id, "marketing", decision="approve", approver="Camila Ospina", notes=None, reviewed_attempt_number=marketing_approval["current_attempt_number"]
    )
    result = approval_svc.run_arbitration_and_maybe_finalize(ticket_id)
    assert result["finalized"] is True

    final_document = approval_svc.get_final_document(ticket_id)
    operaciones_final = next(s for s in final_document["sections"] if s["department_id"] == "operaciones")
    assert "12 días hábiles" in operaciones_final["draft"]["body"]
    assert "5 días hábiles" not in operaciones_final["draft"]["body"]
    assert rfp_intake.get_ticket(ticket_id)["status"] == rfp_intake.STATUS_DONE


def _draft_dict(draft) -> dict:
    return {"body": draft.body, "confirmed_items": draft.confirmed_items, "pending_validation": draft.pending_validation}


def _evaluation_dicts(evaluation) -> tuple[dict, dict, dict]:
    readability = {"pass": evaluation.readability.passed, "score": evaluation.readability.score, "details": evaluation.readability.details}
    relevance = {"pass": evaluation.relevance.passed, "missing_aspects": evaluation.relevance.missing_aspects}
    compliance = {
        "pass": evaluation.compliance.passed,
        "rule_ids": evaluation.compliance.rule_ids,
        "violations": [{"rule_id": v.rule_id, "reason": v.reason, "excerpt": v.excerpt} for v in evaluation.compliance.violations],
    }
    return readability, relevance, compliance
