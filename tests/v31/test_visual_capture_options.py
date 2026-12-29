"""Visual capture contracts for intended 4xx responses and bounded screenshots."""
from __future__ import annotations

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import struct
from pathlib import Path
from threading import Thread

import pytest

from office import planfile, visual


def test_plan_retains_capture_and_state_status_contract():
    parsed = planfile.parse("""# Plan
## Tasks
### T1: Capture a designed not-found view
visual:
  url: http://127.0.0.1:8000/
  start: python3 -m http.server
  capture: element #show-older
  states: default; missing = navigate /missing -> expect-status 404 ;; expect main h1
""")
    spec = parsed.tasks[0]["visual"]
    assert spec["capture"] == "element #show-older"
    default, expected = visual.states(spec)
    assert "expect_status" not in default
    assert expected == {"name": "missing", "steps": [{"verb": "navigate", "arg": "/missing"}],
                        "expect": "main h1", "expect_status": "404"}
    errors, _ = visual.preflight(parsed.tasks)
    assert errors == []


@pytest.mark.parametrize("status", ["", "200", "500", "40x", "404 405"])
def test_preflight_rejects_non_4xx_assertions(status):
    spec = {"url": "http://127.0.0.1:8000/", "start": "serve",
            "states": f"missing = navigate /missing -> expect-status {status}"}
    errors, _ = visual.preflight([{"id": "T1", "visual": spec}])
    assert len(errors) == 1 and "expect-status must be a 4xx status" in errors[0]


@pytest.mark.parametrize("arg", ["2500", "500ms", "2.5s", "2 s"])
def test_1671_preflight_rejects_a_time_as_the_wait_target(arg):
    spec = {"url": "http://127.0.0.1:8000/", "start": "serve", "states": f"loaded = wait {arg}"}
    errors, _ = visual.preflight([{"id": "T1", "visual": spec}])
    assert len(errors) == 1 and "wait takes a CSS selector" in errors[0], errors


@pytest.mark.parametrize("arg", ["main", "#s2500", "[data-ready='1']"])
def test_1671_preflight_accepts_a_selector_as_the_wait_target(arg):
    spec = {"url": "http://127.0.0.1:8000/", "start": "serve", "states": f"loaded = wait {arg}"}
    assert visual.preflight([{"id": "T1", "visual": spec}])[0] == []


@pytest.mark.parametrize("capture", ["crop", "viewport #target", "element", "full-page main"])
def test_preflight_rejects_invalid_capture_target(capture):
    spec = {"url": "http://127.0.0.1:8000/", "start": "serve", "capture": capture}
    errors, _ = visual.preflight([{"id": "T1", "visual": spec}])
    assert len(errors) == 1 and "element <selector>" in errors[0]


class _VisualHandler(SimpleHTTPRequestHandler):
    """Synthetic server with a real designed error view and a tall success view."""
    def do_GET(self):
        if self.path == "/missing":
            self.send_response(404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"""<!doctype html><header style="width:160px;height:36px;background:#dceaf5">
Shared header</header><main id="missing"><h1>Not found</h1>
                <p>Return to the main page and try again.</p></main>""")
        else:
            super().do_GET()

    def log_message(self, *args):
        pass


@pytest.fixture
def visual_server(tmp_path):
    (tmp_path / "index.html").write_text("""<!doctype html><html><body>
        <header style="width:160px;height:36px;background:#dceaf5">Shared header</header>
        <main><h1>Timeline</h1><p>Latest events</p></main>
        <section style="height:4300px;background:linear-gradient(to bottom,#edf3fa,#e9cced)"></section>
        <button id="show-older" style="width:150px;height:48px;background:#345b88;color:white">Show older</button>
        </body></html>""")
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_VisualHandler, directory=tmp_path))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def chromium():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(**visual.launch_args())
        except playwright.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Install Playwright chromium-headless-shell for real captures")
            raise
        try:
            yield browser
        finally:
            browser.close()


def _png_size(frame):
    return struct.unpack("!II", Path(frame["screenshot"]).read_bytes()[16:24])


@pytest.mark.integration
def test_matching_404_is_comparable_but_mismatches_still_fail(chromium, visual_server, tmp_path):
    spec = {
        "viewports": "390x844",
        "states": "matching = navigate /missing -> expect-status 404 ;; expect main h1; "
                  "ordinary = navigate /missing -> expect main h1; "
                  "wrong = navigate /missing -> expect-status 403 ;; expect main h1; "
                  "ok-response = navigate / -> expect-status 404 ;; expect main h1",
    }
    frames = visual._capture_frames(chromium, visual_server, spec, tmp_path, None)["frames"]
    matching, ordinary, wrong, ok_response = frames
    assert all(not f.get("invalid") for f in frames), frames
    assert matching["http_status"] == matching["expected_http_status"] == 404
    assert matching["failures"] == [] and _png_size(matching) == (390, 844)
    assert ordinary["failures"][0]["summary"] == "page returned HTTP 404"
    assert wrong["failures"][0]["summary"] == "page returned HTTP 404; expected HTTP 403"
    assert ok_response["failures"][0]["summary"] == "page returned HTTP 200; expected HTTP 404"


@pytest.mark.integration
def test_viewport_and_element_modes_bound_a_tall_page(chromium, visual_server, tmp_path):
    def capture(mode):
        spec = {"viewports": "390x844", "states": "older = scroll 99999 -> expect #show-older"}
        if mode:
            spec["capture"] = mode
        dest = tmp_path / (mode or "default")
        dest.mkdir()
        frame, = visual._capture_frames(chromium, visual_server, spec, dest, None)["frames"]
        assert not frame.get("invalid") and not frame.get("failures"), frame
        return _png_size(frame)

    assert capture(None)[1] > 4300
    assert capture("viewport") == (390, 844)
    # Fractional layout coordinates can add one pixel at the capture boundary.
    width, height = capture("element #show-older")
    assert 150 <= width <= 151 and 48 <= height <= 49


@pytest.mark.integration
def test_explicit_distinct_status_can_share_a_crop_with_default(chromium, visual_server, tmp_path):
    def capture(states, dirname):
        spec = {"viewports": "390x844", "capture": "element header", "states": states}
        dest = tmp_path / dirname
        dest.mkdir()
        frames = visual._capture_frames(chromium, visual_server, spec, dest, None)["frames"]
        # The shared shell has precisely the same captured pixels in both states.
        assert len({Path(f["screenshot"]).read_bytes() for f in frames}) == 1
        return frames

    default, not_found, unchanged = capture(
        "default; not-found = navigate /missing -> expect-status 404 ;; expect #missing; "
        "unchanged = navigate / -> expect main h1", "distinct")
    assert default["http_status"] == 200
    assert not_found["http_status"] == not_found["expected_http_status"] == 404
    assert not not_found.get("invalid") and not not_found["failures"]
    assert "screenshot identical to default" in unchanged["invalid"]

    default, unchanged = capture(
        "default = navigate /missing -> expect-status 404 ;; expect #missing; "
        "unchanged = navigate /missing -> expect-status 404 ;; expect #missing", "same")
    assert default["http_status"] == unchanged["http_status"] == unchanged["expected_http_status"] == 404
    assert "screenshot identical to default" in unchanged["invalid"]
