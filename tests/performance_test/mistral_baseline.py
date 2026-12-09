"""Measure feedback endpoints with finite sequential and concurrent requests."""

import argparse
import json
import os
import platform
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import gevent
from gevent.event import Event
from locust.clients import HttpSession
from locust.event import EventHook
from requests.exceptions import Timeout

from diagnosis_baseline import git_revision, summarize


STARTER_CODE = (
    "public static bool IsOvenReady(int temperature) { "
    "if (temperature >= 150 && temperature <= 250) { return true; } "
    "else { return false; } }"
)
CORRECT_CODE = (
    "public static bool IsOvenReady(int temperature) "
    "{ return temperature >= 150 && temperature <= 250; }"
)
INCORRECT_CODE = (
    "public static bool IsOvenReady(int temperature) "
    "{ return temperature > 150 && temperature <= 250; }"
)
SCENARIOS = {
    "correct": {
        "endpoint": "/rpt-plus/correct_feedback",
        "payload": {"exercise_id": "0.Oven", "submitted_code": CORRECT_CODE, "previous_code": STARTER_CODE},
    },
    "hint": {
        "endpoint": "/rpt-plus/hint_tree",
        "payload": {"exercise_id": "0.Oven", "submitted_code": STARTER_CODE, "hint_group": "STATE-BASED", "code_diagnosis": "correct"},
    },
    "notequiv": {
        "endpoint": "/rpt-plus/notequiv_feedback",
        "payload": {
            "exercise_id": "0.Oven", "submitted_code": INCORRECT_CODE,
            "previous_code": CORRECT_CODE, "hint_group": "STATE-BASED",
            "test_case_failure": "IsOvenReady(150) expected true, got false",
        },
    },
}


def classify_response(scenario, response):
    if response.status_code == 0:
        return "client_timeout" if isinstance(getattr(response, "error", None), Timeout) else "connection_error"
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    if error:
        error_text = str(error).lower()
        if "429" in error_text or "rate limit" in error_text:
            return "rate_limit"
        if "timeout" in error_text or "timed out" in error_text:
            return "provider_timeout"
        return "application_error"
    if response.status_code == 429:
        return "rate_limit"
    if not 200 <= response.status_code < 300:
        return "http_error"
    if not isinstance(body, dict):
        return "invalid_response"
    if scenario == "correct":
        valid = isinstance(body.get("present_refactorings"), bool) and isinstance(body.get("refactor_steps"), list)
    elif scenario == "hint":
        valid = body.get("status") == "correct" and isinstance(body.get("hint_tree"), dict) and isinstance(body.get("suggestions"), list)
    else:
        valid = all(isinstance(body.get(field), str) for field in ("summary", "incorrect_code", "failed_test", "fix_suggestion"))
    return "correct" if valid else "invalid_response"


def request_feedback(host, scenario, timeout, gate=None):
    if gate is not None:
        gate.wait()
    session = HttpSession(base_url=host, request_event=EventHook(), user=None)
    try:
        definition = SCENARIOS[scenario]
        with session.post(definition["endpoint"], json=definition["payload"], timeout=timeout, catch_response=True) as response:
            duration = response.request_meta["response_time"] / 1000
            outcome = classify_response(scenario, response)
            if outcome != "correct":
                response.failure(outcome)
            return {"seconds": duration, "outcome": outcome, "http_status": response.status_code}
    finally:
        session.close()


def run_batch(host, scenario, count, timeout, concurrent):
    started = time.perf_counter()
    if concurrent:
        gate = Event()
        jobs = [gevent.spawn(request_feedback, host, scenario, timeout, gate) for _ in range(count)]
        gevent.sleep(0)
        gate.set()
        gevent.joinall(jobs, raise_error=True)
        results = [job.value for job in jobs]
    else:
        results = [request_feedback(host, scenario, timeout) for _ in range(count)]
    duration = time.perf_counter() - started
    return {"summary": summarize(results, duration), "requests": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, required=True)
    parser.add_argument("--host", default="http://127.0.0.1:8000")
    parser.add_argument("--sequential-count", type=int, default=1)
    parser.add_argument("--concurrent-count", type=int, default=30)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--environment", default="Not specified; record backend and Mistral configuration separately")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    parsed_host = urlsplit(args.host)
    if args.sequential_count < 0 or args.concurrent_count < 0 or args.timeout <= 0:
        parser.error("counts must be nonnegative and --timeout must be positive")
    if parsed_host.scheme not in {"http", "https"} or not parsed_host.netloc or parsed_host.username or parsed_host.password or parsed_host.path not in {"", "/"} or parsed_host.query or parsed_host.fragment:
        parser.error("--host must be an HTTP(S) origin without credentials or a path")

    started_at = datetime.now(timezone.utc)
    output = args.output or Path(__file__).parent / "results" / f"mistral-{args.scenario}-{started_at.strftime('%Y%m%dT%H%M%SZ')}.json"
    report = {
        "metadata": {
            "started_at_utc": started_at.isoformat(), "host": args.host,
            "scenario": args.scenario, "endpoint": SCENARIOS[args.scenario]["endpoint"],
            "exercise_id": "0.Oven", "sequential_count": args.sequential_count,
            "concurrent_count": args.concurrent_count, "request_timeout_seconds": args.timeout,
            "environment": args.environment, "git_revision": git_revision(),
            "load_generator_platform": platform.platform(), "load_generator_cpu_count": os.cpu_count(),
            "load_generator_python": platform.python_version(),
        },
        "warmup": run_batch(args.host, args.scenario, 1, args.timeout, False),
    }
    if report["warmup"]["requests"][0]["outcome"] == "correct":
        if args.sequential_count:
            print(f"Warm-up succeeded. Running {args.sequential_count} sequential requests...", flush=True)
            report["sequential"] = run_batch(args.host, args.scenario, args.sequential_count, args.timeout, False)
        if args.concurrent_count:
            print(f"Running {args.concurrent_count} concurrent requests...", flush=True)
            report["concurrent"] = run_batch(args.host, args.scenario, args.concurrent_count, args.timeout, True)
    else:
        print("Warm-up failed; batches were not started.", flush=True)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for phase in ("warmup", "sequential", "concurrent"):
        if phase in report:
            print(f"{phase}: {json.dumps(report[phase]['summary'])}")
    print(f"Report: {output}")
    return 0 if all(result["outcome"] == "correct" for phase in ("warmup", "sequential", "concurrent") if phase in report for result in report[phase]["requests"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())