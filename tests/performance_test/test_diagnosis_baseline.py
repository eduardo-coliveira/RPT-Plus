import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


SCRIPT = Path(__file__).with_name("diagnosis_baseline.py")


@pytest.mark.parametrize("scenario", ["correct", "warmup_timeout", "client_timeout", "batch_failures"])
def test_finite_batches_and_warmup_failure(tmp_path, scenario):
    requests_seen = []
    active_requests = 0
    maximum_active_requests = 0
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal active_requests, maximum_active_requests
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                requests_seen.append((self.path, payload))
                request_number = len(requests_seen)
                active_requests += 1
                maximum_active_requests = max(maximum_active_requests, active_requests)
            time.sleep(0.05)
            with lock:
                active_requests -= 1
            status = "correct"
            if scenario == "warmup_timeout" and request_number == 1:
                status = "timeout"
            elif scenario == "batch_failures" and request_number in (2, 3, 4):
                status = ("compile_error", "timeout", "error")[request_number - 2]
            body = json.dumps({"status": status}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    output = tmp_path / "report.json"
    try:
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--host", f"http://127.0.0.1:{server.server_port}",
             "--count", "3", "--timeout", "0.01" if scenario == "client_timeout" else "5",
             "--output", str(output)],
            capture_output=True, text=True, timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    report = json.loads(output.read_text())
    assert all(path == "/rpt-plus/diagnose" and payload["exercise_id"] == "0.Oven" for path, payload in requests_seen)
    if scenario not in {"warmup_timeout", "client_timeout"}:
        assert completed.returncode == (0 if scenario == "correct" else 1), completed.stderr
        assert len(requests_seen) == 7
        assert maximum_active_requests > 1
        expected = {"correct": 3} if scenario == "correct" else {"compile_error": 1, "timeout": 1, "error": 1}
        assert report["sequential"]["summary"]["outcomes"] == expected
        assert report["concurrent"]["summary"]["requests"] == 3
    else:
        assert completed.returncode == 1
        assert len(requests_seen) == 1
        expected_outcome = "client_timeout" if scenario == "client_timeout" else "timeout"
        assert report["warmup"]["summary"]["outcomes"] == {expected_outcome: 1}
        assert "sequential" not in report