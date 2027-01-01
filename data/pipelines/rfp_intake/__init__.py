"""RFP Intake pipeline — Brasaland Milestone 9, Part 1
(docs/brasaland-BRIEFING-arbitraje.es.md).

A dedicated agentic pipeline, separate from the CX LangGraph agent
(app/services/rag_agent/): classifier -> metadata/readability extraction
-> per-department orchestrator/workers -> synthesizer -> handoff.

`pipeline.run_intake(ticket_id, pdf_path)` is the single entry point
called by `app/tasks/rfp_intake.py` (the Celery task) — the FastAPI
router (`app/routers/rfp_intake.py`) never imports this package directly,
only the task does, so all agent logic stays out of the HTTP layer.
"""
