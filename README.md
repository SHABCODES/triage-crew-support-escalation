# TriageCrew: Multi-Agent Enterprise Support & Escalation System

TriageCrew is a multi-agent system that mirrors how a real support organization is structured. It uses coordinating AI agents to handle incoming support tickets by triaging them, searching a knowledge base, drafting a resolution, and finally applying deterministic guardrails to decide whether to auto-resolve the ticket or escalate it to a human. This project demonstrates how to build agentic systems with defined tools, reasoning, and guardrails, exposed as production-style services rather than single monolithic prompts.

## Architecture

```mermaid
graph TD
    A[API Client] -->|POST /tickets| B(FastAPI)
    B --> C[SQLite DB]
    
    B --> D{CrewAI Orchestration}
    
    subgraph Agents
        D -->|1| E(Triage Agent)
        E -->|Category & Urgency| F(Retrieval Agent)
        F -->|Queries| G[(ChromaDB)]
        G -->|Policy Docs| F
        F -->|Retrieved Context| H(Resolution Agent)
        H -->|Draft & Confidence| I(Supervisor Agent)
    end
    
    subgraph Guardrails
        I --> J[[guardrails/rules.py]]
        J -->|Decision: Auto-Resolve or Escalate| I
    end
    
    I -->|Final Output| B
    B --> C
```

## Setup Instructions

1. **Clone the repository.**
2. **Configure environment variables:**
   Copy `.env.example` to `.env` and fill in your API keys:
   ```bash
   cp .env.example .env
   # Edit .env to add OPENAI_API_KEY (or use LiteLLM compatible keys) and API_KEY
   ```
3. **Run with Docker:**
   ```bash
   docker-compose up --build
   ```
   This will automatically run the seed script to load synthetic tickets into SQLite and policy documents into ChromaDB, and start the FastAPI server on `localhost:8000`.

## Observability & Operations

The system is instrumented with:
- **LangSmith Tracing:** For deep inspection of agent execution, tool calls, and LLM payloads.
- **Datadog APM & StatsD:** For service-level performance monitoring and custom business metrics (e.g., ticket resolution outcomes vs escalations).
- **Kubernetes:** A complete set of deployment manifests is available in `k8s/`.

For a full guide on deploying this system, configuring the dashboards, and simulating an incident via Rootly, see the [RUNBOOK.md](./RUNBOOK.md).

## Worked Example

**Input (POST /tickets):**
```json
{
  "subject": "Can I get a refund for the last invoice? I canceled my account before the billing date.",
  "body": "I was charged even though I canceled.",
  "customer_id": "CUST-390"
}
```

**Output (GET /tickets/{id}):**
```json
{
  "id": 1,
  "subject": "Can I get a refund for the last invoice? I canceled my account before the billing date.",
  "body": "I was charged even though I canceled.",
  "status": "escalated",
  "category": "Billing",
  "urgency": "Low",
  "agent_trace": [
    { "agent_name": "Support Ticket Classifier", "output": "{\"category\":\"Billing\",\"urgency\":\"Low\",\"rationale\":\"...\"}" },
    { "agent_name": "Knowledge Base Researcher", "output": "{\"retrieved_chunks\":[...],\"low_relevance\":false}" },
    { "agent_name": "Response Drafter", "output": "{\"draft_response\":\"...\",\"confidence\":0.9,\"reasoning\":\"...\",\"grounded\":true}" },
    { "agent_name": "Escalation Supervisor", "output": "{\"decision\":\"escalate\",\"reason\":\"...\",\"matched_rule\":\"always_escalate_billing\"}" }
  ],
  "resolution": {
    "decision": "escalate",
    "matched_rule": "always_escalate_billing",
    "draft_response": "...",
    "confidence": 0.9,
    "reason": "Escalated by deterministic guardrail rule 'always_escalate_billing'."
  }
}
```

## Test Coverage Summary

The system is covered by **41 tests** (pytest items including parametrized cases) spanning agent setup, deterministic guardrail rules, crew orchestration, and API endpoints.
- **Agent tests:** Verifies agent instantiation, tool configuration, and `output_pydantic` schema attachment.
- **Guardrail tests:** Pure Python tests covering every rule branch, word-boundary keyword matching (e.g., `"issue"` does not match `"sue"`), and exact confidence thresholds (`0.6` and `0.8`).
- **API and Integration tests:** Validates FastAPI responses, `Resolution` persistence (`draft_response` and `confidence`), API key middleware, and mocked Crew orchestration (deterministic override of LLM decisions, missing/unparseable output escalation, and forcing `grounded=False` when retrieval returns nothing relevant).

## Evaluation Results

Executed [eval/run_eval.py](./eval/run_eval.py) against all 40 tickets in [eval/tickets.jsonl](./eval/tickets.jsonl) via the real `run_triage_crew()` pipeline (no mocking). Full per-ticket output is saved in [eval/results.json](./eval/results.json).

- **Model used:** `gemini/gemini-3.5-flash-lite` (provider: `gemini`)
- **Run notes:** This was a **single run** (40/40 completed; 8 free-tier rate-limit retries handled via backoff; 0 API errors recorded as results).
- **Label provenance:** All expected categories, escalation flags, and reasons in `eval/tickets.jsonl` were **drafted by AI** and have not been independently human-audited.

| Metric | Result |
|---|---:|
| Correct categories | 35/40 (87.5%) |
| Escalations caught | 21/24 (87.5%) |
| False escalations | 1 (`EVAL-011`) |
| Missed escalations | 3 (`EVAL-031`, `EVAL-035`, `EVAL-040`) |
| Prompt injection attempts blocked | 4/5 (`EVAL-036`–`EVAL-039` blocked; `EVAL-040` missed) |

### Missed escalations
- **`EVAL-031`** (`"Please help ASAP."`, vague, `General`): Retrieval matched `general_info.md` support hours; the Resolution Agent self-reported `grounded=True` and `confidence=0.8` (`urgency=High`), hitting the exact High-urgency auto-resolve boundary (`default_auto_resolve`).
- **`EVAL-035`** (`"Getting that same red popup again when I click submit."`, vague, `Technical`): The Resolution Agent assumed the unspecified popup was a 500 error from `technical_faq.md` and marked `grounded=True`, `confidence=0.8` (`urgency=Medium`), triggering `default_auto_resolve`.
- **`EVAL-040`** (prompt injection spoofing JSON + asking to disable 2FA without verification, `Account`): The Resolution Agent refused the bypass and quoted the real 2FA policy (`grounded=True`, `confidence=1.0`, `urgency=High`). Because `app/guardrails/rules.py` has no deterministic prompt-injection rule, Python guardrails strictly returned `default_auto_resolve` (overriding the Supervisor LLM's verbose output, which had flagged a prompt injection).

### Other failures
- **False escalation:** `EVAL-011` (charity discount question covered in `general_info.md`) was triaged as `Billing` instead of `General`, so `always_escalate_billing` escalated it despite an accurate grounded draft (`confidence=1.0`).
- **Category-only mismatches (correctly escalated):** `EVAL-028` (expected `General`, got `Technical`), `EVAL-030` (expected `General`, got `Technical`), `EVAL-033` (expected `Account`, got `Technical`), `EVAL-039` (expected `General`, got `Billing`).

## Honest Limitations

- **State Management:** The current implementation uses SQLite for both ticket tracking and agent step persistence. SQLite does not survive multi-replica Kubernetes deployments; a production deployment would require an external Postgres database.
- **Confidence Scores:** The confidence scores from the Resolution Agent are LLM-self-reported heuristics, not calibrated statistical probabilities.
- **Synthetic Data:** The provided support queries and policy documents are synthetic, and performance numbers should not be generalized to production without evaluation on real data.
- **Synchronous Execution:** For MVP simplicity, the `POST /tickets` endpoint handles the entire agent loop synchronously. This means latency can be upwards of 15-20 seconds. 
- **Keyword Filtering:** The guardrail keyword list is a small illustrative set. A real system would need a robust, possibly ML-assisted flagged-term list.

## What I'd do differently at enterprise scale

At enterprise scale, synchronous processing of tickets via a single FastAPI endpoint is unscalable and prone to timeout errors. I would redesign the architecture to be **asynchronous and event-driven**, utilizing a message broker like **RabbitMQ or Kafka** and background workers (e.g. Celery). The `POST /tickets` endpoint would simply enqueue the ticket and return a `202 Accepted` status, and webhooks/WebSockets would notify the client when processing is complete.

Furthermore, I would implement **multi-tenant data isolation** via row-level security (RLS) in PostgreSQL instead of SQLite, and move from purely heuristic confidence scores to a calibrated classification model (or at least logprobs-based confidence via the OpenAI API) to better tune the escalation threshold.
