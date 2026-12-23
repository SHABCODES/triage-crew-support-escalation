import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.config import settings
from unittest.mock import patch

client = TestClient(app)
headers = {"X-API-Key": settings.api_key}

@patch("app.routers.tickets.run_triage_crew")
def test_create_ticket(mock_run_triage_crew):
    mock_run_triage_crew.return_value = {
        "final_result": {
            "decision": "auto_resolve",
            "matched_rule": "default_auto_resolve",
            "draft_response": "Hello",
            "confidence": 0.9,
            "reason": "Clear"
        },
        "trace": []
    }
    
    response = client.post("/tickets", json={"subject": "Test", "body": "Testing 123"}, headers=headers)
    assert response.status_code == 201
    data = response.json()
    assert "id" in data
    assert data["status"] == "resolved"

def test_get_ticket_not_found():
    response = client.get("/tickets/99999", headers=headers)
    assert response.status_code == 404

def test_list_tickets():
    response = client.get("/tickets", headers=headers)
    assert response.status_code == 200
    assert isinstance(response.json(), list)

@patch("app.routers.tickets.run_triage_crew")
def test_create_ticket_persists_draft_and_confidence(mock_run_triage_crew):
    mock_run_triage_crew.return_value = {
        "final_result": {
            "decision": "escalate",
            "matched_rule": "always_escalate_billing",
            "draft_response": "Here is our refund policy.",
            "confidence": 0.92,
            "reason": "Escalated by deterministic guardrail rule 'always_escalate_billing'."
        },
        "trace": [
            {
                "agent_name": "Support Ticket Classifier",
                "output": {"category": "Billing", "urgency": "Low", "rationale": "Refund"}
            }
        ]
    }

    create_resp = client.post(
        "/tickets",
        json={"subject": "Refund", "body": "Checking refund policy"},
        headers=headers
    )
    assert create_resp.status_code == 201
    ticket_id = create_resp.json()["id"]
    assert create_resp.json()["status"] == "escalated"

    get_resp = client.get(f"/tickets/{ticket_id}", headers=headers)
    assert get_resp.status_code == 200
    data = get_resp.json()
    assert data["category"] == "Billing"
    assert data["urgency"] == "Low"
    assert data["resolution"]["draft_response"] == "Here is our refund policy."
    assert data["resolution"]["confidence"] == 0.92
    assert data["resolution"]["decision"] == "escalate"
    assert data["resolution"]["matched_rule"] == "always_escalate_billing"
