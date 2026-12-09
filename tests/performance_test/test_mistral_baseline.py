import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


SCRIPT = Path(__file__).with_name("mistral_baseline.py")
RESPONSES = {
    "correct": {"present_refactorings": True, "refactor_steps": [], "general_feedback": None},
    "hint": {"status": "correct", "hint_tree": {"Tree": []}, "suggestions": []},
    "notequiv": {"summary": "Changed", "incorrect_code": "code", "failed_test": "failed", "fix_suggestion": "Fix it"},
}
PATHS = {"correct": "/rpt-plus/correct_feedback", "hint": "/rpt-plus/hint_tree", "notequiv": "/rpt-plus/notequiv_feedback"}


@pytest.mark.parametrize("scenario", ["correct", "hint", "notequiv"])
@pytest.mark.parametrize("failure", [False, True])
def test_feedback_batches_and_application_errors(tmp_path, scenario, failure):
    requests_seen = []
    active = 0
    max_active = 0
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal active, max_active
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                requests_seen.append((self.path, payload))
                number = len(requests_seen)
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            body = {"error": "provider rate limit 429"} if failure and number == 2 else RESPONSES[scenario]
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    output = tmp_path / "report.json"
    try:
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--scenario", scenario,
             "--host", f"http://127.0.0.1:{server.server_port}", "--sequential-count", "1",
             "--concurrent-count", "3", "--timeout", "5", "--output", str(output)],
            capture_output=True, text=True, timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert completed.returncode == (1 if failure else 0), completed.stderr
    report = json.loads(output.read_text())
    assert len(requests_seen) == 5
    assert max_active > 1
    assert all(path == PATHS[scenario] and payload["exercise_id"] == "0.Oven" for path, payload in requests_seen)
    assert report["concurrent"]["summary"]["outcomes"] == {"correct": 3}
    expected = {"rate_limit": 1} if failure else {"correct": 1}
    assert report["sequential"]["summary"]["outcomes"] == expected


@pytest.mark.parametrize("status_code, body, outcome", [
    (200, {"error": "LLM unavailable"}, "application_error"),
    (429, {}, "rate_limit"),
    (500, {}, "http_error"),
    (200, {"unexpected": True}, "invalid_response"),
])
def test_failed_warmup_stops_batches(tmp_path, status_code, body, outcome):
    requests_seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests_seen.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            encoded = json.dumps(body).encode()
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    output = tmp_path / "report.json"
    try:
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--scenario", "correct",
             "--host", f"http://127.0.0.1:{server.server_port}", "--sequential-count", "1",
             "--concurrent-count", "3", "--timeout", "5", "--output", str(output)],
            capture_output=True, text=True, timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert completed.returncode == 1, completed.stderr
    assert len(requests_seen) == 1
    report = json.loads(output.read_text())
    assert report["warmup"]["summary"]["outcomes"] == {outcome: 1}
    assert "sequential" not in report
    assert "concurrent" not in report