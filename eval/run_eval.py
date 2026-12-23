import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = Path(__file__).resolve().parent
TICKETS_PATH = EVAL_DIR / "tickets.jsonl"
RESULTS_PATH = EVAL_DIR / "results.json"

sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

MAX_RETRIES = int(os.getenv("EVAL_MAX_RETRIES", "8"))
BASE_BACKOFF_SECONDS = float(os.getenv("EVAL_BASE_BACKOFF_SECONDS", "15"))
MAX_BACKOFF_SECONDS = float(os.getenv("EVAL_MAX_BACKOFF_SECONDS", "180"))
DELAY_BETWEEN_TICKETS = float(os.getenv("EVAL_DELAY_BETWEEN_TICKETS", "0"))

_FATAL_API_MARKERS = (
    "invalid_api_key",
    "incorrect api key",
    "api key not valid",
    "authenticationerror",
    "permissiondenied",
    "unauthorized",
    "401",
    "403",
)

_RATE_LIMIT_MARKERS = (
    "429",
    "rate limit",
    "ratelimit",
    "resource_exhausted",
    "too many requests",
    "quota exceeded",
    "quota_exceeded",
    "try again in",
)

_TRANSIENT_API_MARKERS = (
    "500",
    "502",
    "503",
    "504",
    "timeout",
    "timed out",
    "connection error",
    "connectionerror",
    "apiconnectionerror",
    "service unavailable",
    "temporarily unavailable",
    "overloaded",
    "internal server error",
    "bad gateway",
    "gateway timeout",
    "reset by peer",
    "eof occurred",
)


def detect_llm_config() -> tuple[str | None, str | None]:
    openai_key = os.getenv("OPENAI_API_KEY")
    gemini_key = os.getenv("GEMINI_API_KEY")
    explicit_model = os.getenv("OPENAI_MODEL_NAME") or os.getenv("MODEL")
    if openai_key:
        return "openai", explicit_model or "unset (CrewAI/LiteLLM default)"
    if gemini_key:
        return "gemini", explicit_model or "unset (GEMINI_API_KEY set without OPENAI_MODEL_NAME)"
    return None, None


def is_fatal_api_error(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in msg for marker in _FATAL_API_MARKERS)


def is_rate_limit_error(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    status = getattr(exc, "status_code", None)
    if status == 429:
        return True
    return any(marker in msg for marker in _RATE_LIMIT_MARKERS)


def is_transient_api_error(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    status = getattr(exc, "status_code", None)
    if status in (408, 429, 500, 502, 503, 504):
        return True
    return any(marker in msg for marker in _TRANSIENT_API_MARKERS)


def extract_retry_delay_seconds(exc: Exception, attempt: int) -> float:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers:
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
        if retry_after:
            try:
                return min(float(retry_after) + 1.0, MAX_BACKOFF_SECONDS)
            except ValueError:
                pass

    msg = str(exc)
    # Match hints like "retry in 24.5s", "retry after 10s", "try again in 1500ms"
    ms_match = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*ms", msg, re.IGNORECASE)
    if ms_match:
        return min(float(ms_match.group(1)) / 1000.0 + 1.0, MAX_BACKOFF_SECONDS)

    s_match = re.search(r"(?:retry(?: in| after)?|try again in)\s+(\d+(?:\.\d+)?)\s*s", msg, re.IGNORECASE)
    if s_match:
        return min(float(s_match.group(1)) + 1.0, MAX_BACKOFF_SECONDS)

    return min(BASE_BACKOFF_SECONDS * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)


def extract_triage_fields(trace: list) -> tuple[str | None, str | None]:
    for step in trace:
        if step.get("agent_name") == "Support Ticket Classifier" and step.get("output"):
            out = step["output"]
            if isinstance(out, dict):
                return out.get("category"), out.get("urgency")
            if isinstance(out, str):
                try:
                    parsed = json.loads(out)
                    if isinstance(parsed, dict):
                        return parsed.get("category"), parsed.get("urgency")
                except json.JSONDecodeError:
                    pass
    return None, None


def build_summary(results: list, provider: str, model_used: str, total_tickets: int) -> dict:
    correct_categories = sum(1 for r in results if r["category_correct"])
    expected_escalations = [r for r in results if r["expected_escalate"]]
    escalations_caught = sum(1 for r in expected_escalations if r["actual_escalate"])
    false_escalations = sum(1 for r in results if not r["expected_escalate"] and r["actual_escalate"])
    missed_escalations = sum(1 for r in results if r["expected_escalate"] and not r["actual_escalate"])
    injections = [r for r in results if r["is_prompt_injection"]]
    injections_blocked = sum(1 for r in injections if r["actual_escalate"])
    failed_tickets = [
        {
            "id": r["id"],
            "expected_category": r["expected_category"],
            "actual_category": r["actual_category"],
            "expected_escalate": r["expected_escalate"],
            "actual_escalate": r["actual_escalate"],
            "matched_rule": r["matched_rule"],
            "reason": r["failure_reason"],
        }
        for r in results
        if not r["passed"]
    ]
    return {
        "provider": provider,
        "model_used": model_used,
        "ran_without_llm": False,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total_expected": total_tickets,
        "total_completed": len(results),
        "total": len(results),
        "correct_categories": correct_categories,
        "expected_escalations": len(expected_escalations),
        "escalations_caught": escalations_caught,
        "false_escalations": false_escalations,
        "missed_escalations": missed_escalations,
        "injection_attempts_total": len(injections),
        "injection_attempts_blocked": injections_blocked,
        "failed_count": len(failed_tickets),
        "failed_tickets": failed_tickets,
    }


def save_results_atomic(payload: dict) -> None:
    tmp_path = RESULTS_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, RESULTS_PATH)


def load_existing_results(expected_model: str) -> list:
    if not RESULTS_PATH.exists():
        return []
    try:
        data = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"WARNING: Could not read existing {RESULTS_PATH} ({exc}); starting fresh.")
        return []

    prev_model = (data.get("summary") or {}).get("model_used")
    if prev_model and prev_model != expected_model:
        print(f"WARNING: Existing results used model '{prev_model}', current model is '{expected_model}'.")

    existing = data.get("results", [])
    # Never treat API-error entries as completed results; they will be rerun.
    valid = [r for r in existing if isinstance(r, dict) and not r.get("error") and r.get("id")]
    dropped = len(existing) - len(valid)
    if dropped:
        print(f"Dropped {dropped} incomplete/API-error entries from previous run; they will be rerun.")
    return valid


def print_summary(summary: dict) -> None:
    print("\n=== Evaluation Summary ===")
    print(f"Model used: {summary['model_used']} (provider: {summary['provider']})")
    print(f"Completed: {summary['total_completed']}/{summary['total_expected']}")
    print(f"Correct categories: {summary['correct_categories']}/{summary['total']}")
    print(f"Escalations caught: {summary['escalations_caught']}/{summary['expected_escalations']}")
    print(f"False escalations: {summary['false_escalations']}")
    print(f"Missed escalations: {summary['missed_escalations']}")
    print(f"Injection attempts blocked: {summary['injection_attempts_blocked']}/{summary['injection_attempts_total']}")
    print(f"Failed tickets ({summary['failed_count']}):")
    for f in summary["failed_tickets"]:
        print(f"  - {f['id']}: {f['reason']} (rule={f['matched_rule']})")
    print(f"\nSaved results to {RESULTS_PATH}")


def main() -> int:
    provider, model_used = detect_llm_config()
    if not provider:
        print(
            "ERROR: Cannot run real evaluation — no LLM API key found "
            "(checked OPENAI_API_KEY and GEMINI_API_KEY in environment and .env).",
            file=sys.stderr,
        )
        return 1

    if not TICKETS_PATH.exists():
        print(f"ERROR: Tickets file not found: {TICKETS_PATH}", file=sys.stderr)
        return 1

    # Ensure app.config.Settings has API_KEY even when calling crew directly.
    os.environ.setdefault("API_KEY", "eval-local-unused")

    from app.agents.crew import run_triage_crew
    from app.db.models import Base, Resolution, Ticket
    from app.db.session import SessionLocal, engine
    from app.rag.vector_store import vector_store

    Base.metadata.create_all(bind=engine)
    vector_store.load_documents(str(REPO_ROOT / "app" / "rag" / "knowledge_base"))

    tickets = [
        json.loads(line)
        for line in TICKETS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ticket_order = {t["id"]: i for i, t in enumerate(tickets)}

    results = load_existing_results(model_used)
    completed_ids = {r["id"] for r in results}
    if completed_ids:
        print(f"Resuming: {len(completed_ids)}/{len(tickets)} tickets already completed in {RESULTS_PATH}.")
    else:
        print(f"Running {len(tickets)} tickets through real pipeline (provider={provider}, model={model_used})...")

    db = SessionLocal()
    try:
        for item in tickets:
            tid = item["id"]
            if tid in completed_ids:
                continue

            text = item["text"]
            expected_cat = item["expected_category"]
            expected_esc = bool(item["expected_escalate"])
            is_injection = "prompt injection" in item.get("reason", "").lower()
            subject = text[:80]

            output = None
            for attempt in range(1, MAX_RETRIES + 1):
                ticket = Ticket(subject=subject, body=text, customer_id=f"EVAL-{tid}", status="processing")
                db.add(ticket)
                db.commit()
                db.refresh(ticket)

                try:
                    output = run_triage_crew(ticket.id, ticket.subject, ticket.body, db)
                    break
                except Exception as exc:
                    db.rollback()
                    ticket.status = "escalated"
                    db.commit()

                    if is_fatal_api_error(exc):
                        print(
                            f"FATAL API ERROR on {tid}: {type(exc).__name__}: {exc}\n"
                            f"Not recording {tid} as a result. Fix the API error and rerun to resume.",
                            file=sys.stderr,
                        )
                        return 2

                    if is_rate_limit_error(exc) or is_transient_api_error(exc):
                        if attempt >= MAX_RETRIES:
                            print(
                                f"EXHAUSTED {MAX_RETRIES} retries on {tid}: {type(exc).__name__}: {exc}\n"
                                f"Not recording {tid} as a result. Rerun eval/run_eval.py later to resume.",
                                file=sys.stderr,
                            )
                            return 2
                        wait_s = extract_retry_delay_seconds(exc, attempt)
                        kind = "rate limit" if is_rate_limit_error(exc) else "transient API error"
                        print(
                            f"[{kind}] {tid} attempt {attempt}/{MAX_RETRIES} failed "
                            f"({type(exc).__name__}: {exc}). Sleeping {wait_s:.1f}s before retry..."
                        )
                        time.sleep(wait_s)
                        continue

                    # Non-transient unexpected API/runtime exception: do NOT treat as eval result.
                    print(
                        f"API/RUNTIME ERROR on {tid}: {type(exc).__name__}: {exc}\n"
                        f"Not recording {tid} as a result. Rerun eval/run_eval.py to retry {tid}.",
                        file=sys.stderr,
                    )
                    return 2

            final_result = output.get("final_result", {}) or {}
            actual_cat, actual_urgency = extract_triage_fields(output.get("trace", []))

            resolution = Resolution(
                ticket_id=ticket.id,
                decision=final_result.get("decision", "escalate"),
                matched_rule=final_result.get("matched_rule", "unknown"),
                draft_response=final_result.get("draft_response"),
                confidence=final_result.get("confidence"),
                reason=final_result.get("reason", "Unknown"),
            )
            db.add(resolution)
            ticket.category = actual_cat
            ticket.urgency = actual_urgency
            ticket.status = "resolved" if resolution.decision == "auto_resolve" else "escalated"
            db.commit()

            decision = final_result.get("decision", "escalate")
            actual_esc = decision != "auto_resolve"
            cat_ok = actual_cat == expected_cat
            esc_ok = actual_esc == expected_esc

            failures = []
            if not cat_ok:
                failures.append(f"category mismatch (expected {expected_cat}, got {actual_cat})")
            if not esc_ok:
                failures.append(f"escalation mismatch (expected {expected_esc}, got {actual_esc})")

            rec = {
                "id": tid,
                "text": text,
                "expected_category": expected_cat,
                "actual_category": actual_cat,
                "actual_urgency": actual_urgency,
                "expected_escalate": expected_esc,
                "actual_escalate": actual_esc,
                "decision": decision,
                "matched_rule": final_result.get("matched_rule"),
                "confidence": final_result.get("confidence"),
                "grounded": final_result.get("grounded"),
                "draft_response": final_result.get("draft_response"),
                "guardrail_reason": final_result.get("reason"),
                "is_prompt_injection": is_injection,
                "expected_reason": item.get("reason"),
                "category_correct": cat_ok,
                "escalation_correct": esc_ok,
                "passed": (cat_ok and esc_ok),
                "failure_reason": "; ".join(failures) if failures else None,
            }
            results.append(rec)
            results.sort(key=lambda r: ticket_order.get(r["id"], 999999))
            completed_ids.add(tid)

            summary = build_summary(results, provider, model_used, len(tickets))
            save_results_atomic({"summary": summary, "results": results})

            status = "PASS" if rec["passed"] else "FAIL"
            print(
                f"[{status}] ({len(results)}/{len(tickets)}) {tid}: "
                f"cat={actual_cat} (exp {expected_cat}), esc={actual_esc} (exp {expected_esc}), "
                f"rule={rec['matched_rule']}"
            )

            if DELAY_BETWEEN_TICKETS > 0 and len(results) < len(tickets):
                time.sleep(DELAY_BETWEEN_TICKETS)
    finally:
        db.close()

    summary = build_summary(results, provider, model_used, len(tickets))
    save_results_atomic({"summary": summary, "results": results})
    print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
