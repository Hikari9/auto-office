"""#1500: bounded visual readiness and private evidence for owned startup."""
from __future__ import annotations

import os
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from office import db, gates, inspect_cmd, paths, planfile, submit, visual


def test_ready_timeout_parses_and_preserves_defaults():
    plan = planfile.parse("""# Plan
## Tasks
### T1: Visual preview
visual:
  url: http://127.0.0.1:8765/
  start: serve
  ready_timeout: 145
""")
    spec = plan.tasks[0]["visual"]
    assert spec["ready_timeout"] == "145"
    assert visual._ready_timeout(spec) == 145
    assert visual._ready_timeout({"start": "serve"}) == 90
    assert visual._ready_timeout({}) == 10
    assert visual._ready_timeout({"ready_timeout": "600"}) == 600
    errors, _ = visual.preflight(plan.tasks)
    assert errors == []


@pytest.mark.parametrize("invalid", ["", "0", "-1", "60.5", "601", "999999999999999", "1m", "true"])
def test_preflight_rejects_invalid_timeout(invalid):
    spec = {"url": "http://127.0.0.1:8765/", "start": "serve", "ready_timeout": invalid}
    errors, _ = visual.preflight([{"id": "T1", "visual": spec}])
    assert errors == ["T1: visual ready_timeout must be whole seconds from 1 to 600"]


@pytest.fixture
def capture(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "run_dir", lambda *_: tmp_path)
    monkeypatch.setattr(submit, "matches_revision", lambda *a: True)
    monkeypatch.setattr(submit, "restore_tracked_paths", lambda *a: [])
    monkeypatch.setattr(visual, "capture_backend_missing", lambda: None)
    monkeypatch.setattr(visual, "reference_path", lambda *a: None)
    monkeypatch.setattr(gates, "_check_env", lambda *_: {})
    con = db.connect(tmp_path / "runs.db")
    try:
        def run(script, timeout):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            monkeypatch.setattr(visual.portable, "shell_run_args", lambda *_: {
                "args": [sys.executable, "-u", "-c", script, str(port)],
            })
            run = {"id": "r" * 32, "office_version": "test", "repo_root": str(tmp_path)}
            spec = {"start": "synthetic fixture", "url": f"http://127.0.0.1:{port}/", "ready_timeout": timeout}
            outcome = visual.capture_all(con, run, {"id": "T1", "title": "test", "visual": spec},
                                         {"id": "V1", "commit_sha": "abc"},
                                         {"id": "G1", "recaptures": 0}, tmp_path)
            inspected = inspect_cmd._evidence(con, run, "G1")
            (log,) = [row for row in inspected.data["evidence"] if row["kind"] == "visual_start_log"]
            assert log["task_id"] == "T1" and log["revision_id"] == "V1" and log["sha256"]
            path = Path(log["path"])
            assert tmp_path / "jobs" / "visual-start" == path.parent
            if os.name != "nt":
                assert path.stat().st_mode & 0o777 == 0o600
            return outcome, path, inspected.lines
        yield run
    finally:
        con.close()


def test_early_start_exit_records_private_stdout_stderr_without_exposing_them(capture, monkeypatch):
    def forbidden(*_):
        pytest.fail("must not launch a browser when startup failed")
    monkeypatch.setattr(visual, "_playwright_capture", forbidden)
    outcome, path, inspect_lines = capture(
        "import sys; print('synthetic stdout marker'); "
        "print('synthetic stderr marker', file=sys.stderr); sys.exit(23)", "30")
    assert outcome["evidence_status"] == "CAPTURE_BLOCKED"
    assert "preview start exited with code 23 before readiness" in outcome["cause"]
    assert str(path) in outcome["cause"] and str(path) in "\n".join(inspect_lines)
    for marker in ("synthetic stdout marker", "synthetic stderr marker"):
        assert marker in path.read_text()
        assert marker not in str(outcome) and marker not in "\n".join(inspect_lines)


def test_slow_owned_process_hits_configured_window(capture, monkeypatch):
    def forbidden(*_):
        pytest.fail("must not launch a browser when startup timed out")
    monkeypatch.setattr(visual, "_playwright_capture", forbidden)
    outcome, path, _ = capture("import time; print('booting fixture'); time.sleep(20)", "1")
    assert outcome["evidence_status"] == "CAPTURE_BLOCKED"
    assert "not ready for visual capture within 1s" in outcome["cause"]
    assert str(path) in outcome["cause"]


def test_delayed_healthy_preview_can_still_be_captured(capture, monkeypatch):
    captures = []

    def captured(url, *_):
        captures.append(url)
        return {"frames": [{"viewport": "mobile", "state": "default", "http_status": 200,
                            "failures": []}], "environment": {"engine": "fake"}}

    monkeypatch.setattr(visual, "_playwright_capture", captured)
    script = """import sys, time
from http.server import HTTPServer, SimpleHTTPRequestHandler
time.sleep(0.35)
print('delayed preview listening')
HTTPServer(('127.0.0.1', int(sys.argv[1])), SimpleHTTPRequestHandler).serve_forever()
"""
    outcome, path, _ = capture(script, "3")
    assert outcome["evidence_status"] == "COMPARABLE"
    assert len(captures) == 1
    assert "delayed preview listening" in path.read_text()

def test_launch_failure_omits_raw_exception_text(capture, monkeypatch):
    monkeypatch.setattr(visual, "_capture_port_conflict", lambda *_: None)

    def launch_failure(*_, **__):
        raise FileNotFoundError(2, "synthetic secret marker", "not-present")

    monkeypatch.setattr(visual.subprocess, "Popen", launch_failure)
    outcome, path, inspect_lines = capture("", "30")
    assert outcome["evidence_status"] == "CAPTURE_BLOCKED"
    assert "could not launch preview start (FileNotFoundError, errno 2)" in outcome["cause"]
    assert str(path) in outcome["cause"]
    assert "synthetic secret marker" not in str(outcome) + "\n".join(inspect_lines)


def test_http_success_returned_at_the_deadline_is_not_ready(monkeypatch):
    now = [0.0]

    def probe(*args, **kwargs):
        now[0] = 1.0
        return 200, None

    monkeypatch.setattr(visual.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(visual, "_probe_readiness", probe)
    assert visual._wait_url("http://127.0.0.1:8765/", 1, require_success=True) == (
        "HTTP 200 response arrived after the readiness deadline")


def test_dripped_response_cannot_pass_its_wall_clock_deadline():
    class SlowHeaders(BaseHTTPRequestHandler):
        def do_GET(self):
            self.wfile.write(b"HTTP/1.1 200 OK\r\n")
            time.sleep(0.55)
            self.wfile.write(b"Content-Length: 0\r\n")
            time.sleep(0.75)
            try:
                self.wfile.write(b"X-Warmup: pending\r\n")
                time.sleep(0.75)
                self.wfile.write(b"Connection: close\r\n\r\n")
            except BrokenPipeError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHeaders)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        start = time.monotonic()
        result = visual._wait_url(f"http://127.0.0.1:{server.server_port}/", 1, require_success=True)
        assert time.monotonic() - start < 1.7
        assert result == "not reachable: HTTP probe timed out"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
