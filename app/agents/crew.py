import json
import re
from typing import Optional
from crewai import Crew, Process
from crewai.tasks.task_output import TaskOutput
from sqlalchemy.orm import Session
from app.db.models import AgentStep
from app.agents.triage_agent import create_triage_agent, create_triage_task
from app.agents.retrieval_agent import create_retrieval_agent, create_retrieval_task
from app.agents.resolution_agent import create_resolution_agent, create_resolution_task
from app.agents.supervisor_agent import create_supervisor_agent_with_tool, create_supervisor_task
from app.guardrails.rules import SupervisorInput, evaluate_guardrails
from app.schemas import CategoryEnum, UrgencyEnum
from app.observability import emit_agent_step_metric, emit_final_decision_metric

TRIAGE_AGENT_ROLE = "Support Ticket Classifier"
RETRIEVAL_AGENT_ROLE = "Knowledge Base Researcher"
RESOLUTION_AGENT_ROLE = "Response Drafter"
RETRIEVAL_RELEVANCE_THRESHOLD = 0.3

_VALID_CATEGORIES = {c.value for c in CategoryEnum}
_VALID_URGENCIES = {u.value for u in UrgencyEnum}


def _parse_json_dict(value: object) -> Optional[dict]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if "```" in text:
        match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE)
        if match:
            text = match.group(1).strip()
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_task_dict(task_output: TaskOutput) -> Optional[dict]:
    json_dict = getattr(task_output, "json_dict", None)
    if isinstance(json_dict, dict):
        return json_dict
    pydantic_obj = getattr(task_output, "pydantic", None)
    if pydantic_obj is not None and callable(getattr(pydantic_obj, "model_dump", None)):
        dumped = pydantic_obj.model_dump()
        if isinstance(dumped, dict):
            return dumped
    return _parse_json_dict(getattr(task_output, "raw", None))


def _is_valid_confidence(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0.0 <= float(value) <= 1.0
    )


def _has_relevant_retrieval(retrieval_data: dict) -> bool:
    chunks = retrieval_data.get("retrieved_chunks")
    low_relevance = retrieval_data.get("low_relevance", False)
    if low_relevance or not isinstance(chunks, list) or len(chunks) == 0:
        return False
    return any(
        isinstance(chunk, dict)
        and isinstance(chunk.get("score"), (int, float))
        and not isinstance(chunk.get("score"), bool)
        and chunk["score"] >= RETRIEVAL_RELEVANCE_THRESHOLD
        for chunk in chunks
    )


def evaluate_crew_outputs(subject: str, body: str, trace: list) -> dict:
    """Applies deterministic guardrails to real agent outputs; fails closed."""
    outputs_by_role = {}
    for step in trace:
        outputs_by_role[step.get("agent_name")] = _parse_json_dict(step.get("output"))

    triage_out = outputs_by_role.get(TRIAGE_AGENT_ROLE)
    retrieval_out = outputs_by_role.get(RETRIEVAL_AGENT_ROLE)
    resolution_out = outputs_by_role.get(RESOLUTION_AGENT_ROLE)

    saved_draft = None
    saved_confidence = None
    if isinstance(resolution_out, dict):
        raw_draft = resolution_out.get("draft_response")
        if isinstance(raw_draft, str):
            saved_draft = raw_draft
        raw_confidence = resolution_out.get("confidence")
        if _is_valid_confidence(raw_confidence):
            saved_confidence = float(raw_confidence)

    if (
        not isinstance(triage_out, dict)
        or triage_out.get("category") not in _VALID_CATEGORIES
        or triage_out.get("urgency") not in _VALID_URGENCIES
    ):
        return {
            "decision": "escalate",
            "matched_rule": "missing_or_invalid_triage_output",
            "reason": "Triage output missing or unparseable; escalated by code.",
            "draft_response": saved_draft,
            "confidence": saved_confidence,
            "grounded": False,
        }

    if (
        not isinstance(retrieval_out, dict)
        or not isinstance(retrieval_out.get("retrieved_chunks"), list)
        or not isinstance(retrieval_out.get("low_relevance", False), bool)
    ):
        return {
            "decision": "escalate",
            "matched_rule": "missing_or_invalid_retrieval_output",
            "reason": "Retrieval output missing or unparseable; escalated by code.",
            "draft_response": saved_draft,
            "confidence": saved_confidence,
            "grounded": False,
        }

    if (
        not isinstance(resolution_out, dict)
        or saved_draft is None
        or saved_confidence is None
        or not isinstance(resolution_out.get("grounded"), bool)
    ):
        return {
            "decision": "escalate",
            "matched_rule": "missing_or_invalid_resolution_output",
            "reason": "Resolution output missing or unparseable; escalated by code.",
            "draft_response": saved_draft,
            "confidence": saved_confidence,
            "grounded": False,
        }

    has_relevant = _has_relevant_retrieval(retrieval_out)
    reported_grounded = resolution_out["grounded"]
    grounded = reported_grounded and has_relevant
    forced_ungrounded = reported_grounded and not has_relevant

    supervisor_input = SupervisorInput(
        category=triage_out["category"],
        urgency=triage_out["urgency"],
        confidence=saved_confidence,
        grounded=grounded,
        draft_response=saved_draft,
        ticket_text=f"{subject}\n{body}",
    )
    decision, matched_rule = evaluate_guardrails(supervisor_input)

    if forced_ungrounded and matched_rule == "ungrounded_response":
        reason = "Retrieval returned no relevant context; grounded forced to False and escalated by guardrail rule 'ungrounded_response'."
    elif decision == "auto_resolve":
        reason = f"Auto-resolved by deterministic guardrail rule '{matched_rule}'."
    else:
        reason = f"Escalated by deterministic guardrail rule '{matched_rule}'."

    return {
        "decision": decision,
        "matched_rule": matched_rule,
        "reason": reason,
        "draft_response": saved_draft,
        "confidence": saved_confidence,
        "grounded": grounded,
    }


def run_triage_crew(ticket_id: int, subject: str, body: str, db: Session) -> dict:
    triage_agent = create_triage_agent()
    retrieval_agent = create_retrieval_agent()
    resolution_agent = create_resolution_agent()
    supervisor_agent = create_supervisor_agent_with_tool()

    trace = []

    def task_callback(task_output: TaskOutput):
        step = AgentStep(
            ticket_id=ticket_id,
            agent_name=task_output.agent,
            input_json=task_output.description,
            output_json=task_output.raw
        )
        db.add(step)
        db.commit()
        parsed_output = _extract_task_dict(task_output)
        trace.append({
            "agent_name": task_output.agent,
            "output": parsed_output if parsed_output is not None else task_output.raw
        })
        emit_agent_step_metric(task_output.agent)

    triage_task = create_triage_task(triage_agent, subject, body)
    retrieval_task = create_retrieval_task(retrieval_agent, subject, body, "The category determined by the previous task")
    resolution_task = create_resolution_task(resolution_agent, subject, body, "The category determined by the triage task", "The chunks retrieved by the retrieval task")
    supervisor_task = create_supervisor_task(supervisor_agent, subject + "\n" + body, "Category from triage", "Urgency from triage", 0.0, False, "Draft response from resolution task")

    retrieval_task.context = [triage_task]
    resolution_task.context = [triage_task, retrieval_task]
    supervisor_task.context = [triage_task, retrieval_task, resolution_task]

    crew = Crew(
        agents=[triage_agent, retrieval_agent, resolution_agent, supervisor_agent],
        tasks=[triage_task, retrieval_task, resolution_task, supervisor_task],
        process=Process.sequential,
        task_callback=task_callback,
        verbose=True
    )

    crew.kickoff()

    # Deterministic Python guardrails are final; LLM supervisor output cannot override them.
    final_result = evaluate_crew_outputs(subject, body, trace)
    emit_final_decision_metric(final_result["decision"], final_result["matched_rule"])

    return {
        "final_result": final_result,
        "trace": trace
    }
