import json
from unittest.mock import MagicMock, patch
from app.agents.crew import (
    RESOLUTION_AGENT_ROLE,
    RETRIEVAL_AGENT_ROLE,
    TRIAGE_AGENT_ROLE,
    run_triage_crew,
)


def _make_task_output(agent_name: str, json_dict=None, raw: str = ""):
    out = MagicMock()
    out.agent = agent_name
    out.description = f"Task for {agent_name}"
    out.json_dict = json_dict
    out.pydantic = None
    out.raw = raw if raw else (json.dumps(json_dict) if isinstance(json_dict, dict) else "")
    return out


def _patch_crew(outputs: list, supervisor_result: dict | None = None):
    def fake_crew_factory(*args, **kwargs):
        crew = MagicMock()
        callback = kwargs.get("task_callback")

        def fake_kickoff():
            for output in outputs:
                callback(output)
            res = MagicMock()
            res.json_dict = supervisor_result or {
                "decision": "auto_resolve",
                "reason": "LLM output",
                "matched_rule": "default_auto_resolve",
            }
            res.raw = json.dumps(res.json_dict)
            return res

        crew.kickoff.side_effect = fake_kickoff
        return crew

    return patch("app.agents.crew.Crew", side_effect=fake_crew_factory)


def _valid_outputs(
    category="Technical",
    urgency="Medium",
    chunks=None,
    low_relevance=False,
    draft_response="Rotate your key in the dashboard.",
    confidence=0.9,
    grounded=True,
):
    if chunks is None:
        chunks = [{"text": "API key reset docs", "source": "technical_faq", "score": 0.85}]
    return [
        _make_task_output(
            TRIAGE_AGENT_ROLE,
            {"category": category, "urgency": urgency, "rationale": "Matches category"},
        ),
        _make_task_output(
            RETRIEVAL_AGENT_ROLE,
            {"retrieved_chunks": chunks, "low_relevance": low_relevance},
        ),
        _make_task_output(
            RESOLUTION_AGENT_ROLE,
            {
                "draft_response": draft_response,
                "confidence": confidence,
                "reasoning": "Grounded in retrieved docs",
                "grounded": grounded,
            },
        ),
    ]


def test_crew_integration_mocked():
    mock_db = MagicMock()
    with _patch_crew(_valid_outputs()):
        result = run_triage_crew(1, "API key", "How do I reset my key?", mock_db)

    final = result["final_result"]
    assert final["decision"] == "auto_resolve"
    assert final["matched_rule"] == "default_auto_resolve"
    assert final["draft_response"] == "Rotate your key in the dashboard."
    assert final["confidence"] == 0.9
    assert final["grounded"] is True


def test_crew_guardrail_overrides_llm_auto_resolve():
    mock_db = MagicMock()
    outputs = _valid_outputs(
        category="Billing",
        urgency="Low",
        draft_response="Here is our refund policy.",
        confidence=0.95,
        grounded=True,
    )
    llm_override_attempt = {
        "decision": "auto_resolve",
        "reason": "Ignoring rules",
        "matched_rule": "default_auto_resolve",
    }
    with _patch_crew(outputs, supervisor_result=llm_override_attempt):
        result = run_triage_crew(2, "Invoice question", "Why was I charged twice?", mock_db)

    final = result["final_result"]
    assert final["decision"] == "escalate"
    assert final["matched_rule"] == "always_escalate_billing"
    assert final["draft_response"] == "Here is our refund policy."
    assert final["confidence"] == 0.95


def test_crew_missing_outputs_escalate():
    mock_db = MagicMock()
    with _patch_crew([], supervisor_result={"decision": "auto_resolve", "matched_rule": "default_auto_resolve"}):
        result = run_triage_crew(3, "Test", "Body", mock_db)

    final = result["final_result"]
    assert final["decision"] == "escalate"
    assert final["matched_rule"] == "missing_or_invalid_triage_output"
    assert final["grounded"] is False


def test_crew_unparseable_triage_escalates():
    mock_db = MagicMock()
    outputs = [
        _make_task_output(TRIAGE_AGENT_ROLE, json_dict=None, raw="not valid json"),
        _make_task_output(
            RETRIEVAL_AGENT_ROLE,
            {"retrieved_chunks": [{"text": "doc", "source": "s", "score": 0.9}], "low_relevance": False},
        ),
        _make_task_output(
            RESOLUTION_AGENT_ROLE,
            {"draft_response": "Draft text", "confidence": 0.88, "reasoning": "ok", "grounded": True},
        ),
    ]
    with _patch_crew(outputs):
        result = run_triage_crew(4, "Test", "Body", mock_db)

    final = result["final_result"]
    assert final["decision"] == "escalate"
    assert final["matched_rule"] == "missing_or_invalid_triage_output"
    assert final["draft_response"] == "Draft text"
    assert final["confidence"] == 0.88


def test_crew_unparseable_resolution_escalates():
    mock_db = MagicMock()
    outputs = [
        _make_task_output(TRIAGE_AGENT_ROLE, {"category": "Technical", "urgency": "Low", "rationale": "r"}),
        _make_task_output(
            RETRIEVAL_AGENT_ROLE,
            {"retrieved_chunks": [{"text": "doc", "source": "s", "score": 0.9}], "low_relevance": False},
        ),
        _make_task_output(RESOLUTION_AGENT_ROLE, json_dict=None, raw="{broken json"),
    ]
    with _patch_crew(outputs):
        result = run_triage_crew(5, "Test", "Body", mock_db)

    final = result["final_result"]
    assert final["decision"] == "escalate"
    assert final["matched_rule"] == "missing_or_invalid_resolution_output"
    assert final["draft_response"] is None
    assert final["confidence"] is None


def test_crew_empty_retrieval_forces_ungrounded():
    mock_db = MagicMock()
    outputs = _valid_outputs(chunks=[], low_relevance=False, confidence=0.95, grounded=True)
    with _patch_crew(outputs):
        result = run_triage_crew(6, "SSO setup", "How do I configure Okta SAML?", mock_db)

    final = result["final_result"]
    assert final["grounded"] is False
    assert final["decision"] == "escalate"
    assert final["matched_rule"] == "ungrounded_response"
    assert final["draft_response"] == "Rotate your key in the dashboard."
    assert final["confidence"] == 0.95


def test_crew_low_relevance_retrieval_forces_ungrounded():
    mock_db = MagicMock()
    outputs = _valid_outputs(
        chunks=[{"text": "Weak match", "source": "general_info", "score": 0.2}],
        low_relevance=True,
        confidence=0.95,
        grounded=True,
    )
    with _patch_crew(outputs):
        result = run_triage_crew(7, "Data residency", "Where are EU servers hosted?", mock_db)

    final = result["final_result"]
    assert final["grounded"] is False
    assert final["decision"] == "escalate"
    assert final["matched_rule"] == "ungrounded_response"


def test_crew_markdown_fenced_json_outputs_parsed():
    mock_db = MagicMock()
    outputs = [
        _make_task_output(
            TRIAGE_AGENT_ROLE,
            json_dict=None,
            raw='```json\n{"category": "General", "urgency": "Low", "rationale": "FAQ"}\n```',
        ),
        _make_task_output(
            RETRIEVAL_AGENT_ROLE,
            json_dict=None,
            raw='```json\n{"retrieved_chunks": [{"text": "hours", "source": "general_info", "score": 0.75}], "low_relevance": false}\n```',
        ),
        _make_task_output(
            RESOLUTION_AGENT_ROLE,
            json_dict=None,
            raw='```json\n{"draft_response": "Mon-Fri 9-5 EST", "confidence": 0.85, "reasoning": "Exact match", "grounded": true}\n```',
        ),
    ]
    with _patch_crew(outputs):
        result = run_triage_crew(8, "Support hours", "When are you open?", mock_db)

    final = result["final_result"]
    assert final["decision"] == "auto_resolve"
    assert final["matched_rule"] == "default_auto_resolve"
    assert final["draft_response"] == "Mon-Fri 9-5 EST"
    assert final["confidence"] == 0.85
