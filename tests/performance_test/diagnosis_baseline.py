"""Run finite sequential and concurrent diagnosis benchmarks using Locust."""

import argparse
import json
import math
import os
import platform
import statistics
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import gevent
from gevent.event import Event
from locust.clients import HttpSession
from locust.event import EventHook
from requests.exceptions import Timeout


PAYLOAD = {
    "exercise_id": "0.Oven",
    "submitted_code": (
        "public static bool IsOvenReady(int temperature) "
        "{ return temperature >= 150 && temperature <= 250; }"
    ),
}
ENDPOINT = "/rpt-plus/diagnose"


def diagnose(host, timeout, gate=None):
    if gate is not None:
        gate.wait()
    session = HttpSession(base_url=host, request_event=EventHook(), user=None)
    try:
        with session.post(ENDPOINT, json=PAYLOAD, timeout=timeout, catch_response=True) as response:
            duration = response.request_meta["response_time"] / 1000
            if response.status_code == 0:
                outcome = "client_timeout" if isinstance(getattr(response, "error", None), Timeout) else "connection_error"
            elif not 200 <= response.status_code < 300:
                outcome = "http_error"
            else:
                try:
                    body = response.json()
                except ValueError:
                    body = None
                status = body.get("status") if isinstance(body, dict) else None
                outcome = status if status in {"correct", "compile_error", "notequiv", "timeout", "error"} else "invalid_response"
            if outcome != "correct":
                response.failure(outcome)
            return {"seconds": duration, "outcome": outcome, "http_status": response.status_code}
    finally:
        session.close()


def summarize(results, duration):
    timings = sorted(result["seconds"] for result in results)
    return {
        "requests": len(results),
        "outcomes": dict(Counter(result["outcome"] for result in results)),
        "batch_seconds": duration,
        "median_seconds": statistics.median(timings) if timings else None,
        "p95_seconds": timings[math.ceil(0.95 * len(timings)) - 1] if timings else None,
        "slowest_seconds": timings[-1] if timings else None,
        "requests_per_second": len(results) / duration if duration else None,
    }


def run_batch(host, count, timeout, concurrent):
    started = time.perf_counter()
    if concurrent:
        gate = Event()
        jobs = [gevent.spawn(diagnose, host, timeout, gate) for _ in range(count)]
        gevent.sleep(0)
        gate.set()
        gevent.joinall(jobs, raise_error=True)
        results = [job.value for job in jobs]
    else:
        results = [diagnose(host, timeout) for _ in range(count)]
    duration = time.perf_counter() - started
    return {"summary": summarize(results, duration), "requests": results}


def git_revision():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[2],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="http://127.0.0.1:8000")
    parser.add_argument("--count", type=int, default=30)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--environment", default="Not specified; record server and Judge0 configuration separately")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    parsed_host = urlsplit(args.host)
    if args.count < 1 or args.timeout <= 0:
        parser.error("--count and --timeout must be positive")
    if parsed_host.scheme not in {"http", "https"} or not parsed_host.netloc or parsed_host.username or parsed_host.password or parsed_host.path not in {"", "/"} or parsed_host.query or parsed_host.fragment:
        parser.error("--host must be an HTTP(S) origin without credentials or a path")

    started_at = datetime.now(timezone.utc)
    output = args.output or Path(__file__).parent / "results" / f"diagnosis-{started_at.strftime('%Y%m%dT%H%M%SZ')}.json"
    report = {
        "metadata": {
            "started_at_utc": started_at.isoformat(),
            "host": args.host,
            "endpoint": ENDPOINT,
            "exercise_id": PAYLOAD["exercise_id"],
            "count_per_batch": args.count,
            "request_timeout_seconds": args.timeout,
            "environment": args.environment,
            "git_revision": git_revision(),
            "load_generator_platform": platform.platform(),
            "load_generator_cpu_count": os.cpu_count(),
            "load_generator_python": platform.python_version(),
        },
        "warmup": run_batch(args.host, 1, args.timeout, False),
    }
    if report["warmup"]["requests"][0]["outcome"] == "correct":
        print("Warm-up succeeded. Running sequential batch...", flush=True)
        report["sequential"] = run_batch(args.host, args.count, args.timeout, False)
        print("Running concurrent batch...", flush=True)
        report["concurrent"] = run_batch(args.host, args.count, args.timeout, True)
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