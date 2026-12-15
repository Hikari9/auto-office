"""Performance budgets on the large synthetic workspace (`--fixture large`).

Budgets come from measurements recorded in docs/web-ui.md (machine and numbers)
and carry headroom for slower machines. A busy host gives this process only part of
a core, so `measure()` checks each time at its idle-host equivalent (docs/web-ui.md,
"Performance"). `measure()` prints what each test observed, so `pytest -s`
reproduces the table.
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import threading
import time

import pytest

from office import db
from office.web import server

# Wall-clock budgets fail under host load, so they run only with --slow (docs/validation.md "Excluded by default").
pytestmark = [pytest.mark.integration, pytest.mark.slow]

# Budgets: measured medians in docs/web-ui.md ("Performance", Apple M1 Pro, 3 runs) times about 3 to 6,
# so they hold under `pytest -n 2` and on slower machines.
SNAPSHOT_BUILD_S = 2.0       # measured 0.48 s
SNAPSHOT_BYTES = 30_000_000  # measured 15.2 MB
DELTA_LATENCY_S = 2.5        # measured 0.76 s (0.2 s poll interval plus a rebuild)
FIRST_RENDER_S = 3.0         # measured 0.67 s
SCROLL_FRAME_MS = 40.0       # measured 7.5 ms p95
RECONNECT_RESYNC_S = 3.0     # measured 0.56 s
POLL_INTERVAL_S = 0.2        # the poller's interval; a change is seen within one of them


# A slower or busier machine may scale every time budget: OFFICE_PERF_SCALE=2 doubles them.
SCALE = float(os.environ.get("OFFICE_PERF_SCALE") or 1)

# One busy process, like the code under test, logging for each 20 ms slice its start (perf_counter), wall time and
# CPU time. perf_counter is system-wide on macOS, Linux and Windows, so its slices line up with this process's clock.
SAMPLER = """
import os, sys, threading, time
out = open(sys.argv[1], "a", buffering=1)


def leave_with_parent():
    sys.stdin.read()  # the parent holds the other end: EOF means it is gone, even when it was killed
    os._exit(0)


threading.Thread(target=leave_with_parent, daemon=True).start()
while True:
    w0, c0 = time.perf_counter(), time.process_time()
    while time.perf_counter() - w0 < 0.02:
        pass
    print(w0, time.perf_counter() - w0, time.process_time() - c0, file=out)
"""
_host_log: str | None = None


@pytest.fixture(scope="module", autouse=True)
def host_sampler(tmp_path_factory):
    """Run the sampler for this module; `host_share()` reads its log for each measurement window."""
    global _host_log
    _host_log = str(tmp_path_factory.mktemp("host") / "share.log")
    proc = subprocess.Popen([sys.executable, "-c", SAMPLER, _host_log], stdin=subprocess.PIPE)
    try:
        yield
    finally:
        proc.kill()
        proc.wait()
        _host_log = None


def host_share(start: float, end: float) -> float:
    """The share of a core the host gave this process in [start, end): sampler CPU over sampler wall time.

    Other processes make wall time longer but not the CPU time of the code under test, so budgets compare
    time at this share. Returns 1 when the log has no slice in the window (no scaling).
    """
    wall = cpu = 0.0
    with open(_host_log) as log:
        for line in log:
            try:
                began, slice_wall, slice_cpu = map(float, line.split())
            except ValueError:  # a slice still being written
                continue
            if start <= began < end:
                wall += slice_wall
                cpu += slice_cpu
    return min(1.0, cpu / wall) if wall else 1.0


def measure(name: str, value: float, budget: float, unit: str, window: tuple[float, float] | None = None,
            waits: float = 0.0) -> None:
    """Assert a measurement fits its budget, at its idle-host equivalent.

    `waits` is the part of `value` that is a sleep, which host load does not stretch; it counts as measured. The rest
    is scaled by the host share of `window`.
    """
    budget = budget if unit == "bytes" else budget * SCALE
    share = 1.0 if unit == "bytes" else host_share(*window)
    waited = min(waits, value)
    equiv = waited + (value - waited) * share
    print(f"perf {name}: {value:.3f} {unit} at host share {share:.2f} "
          f"(idle-equivalent {equiv:.3f} {unit}; budget {budget:g} {unit})")
    assert equiv <= budget, f"{name} {equiv:.3f} {unit} idle-equivalent exceeds the {budget:g} {unit} budget"


@pytest.fixture
def page():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary installed
            pytest.skip(f"chromium unavailable: {str(exc).splitlines()[0]}")
        try:
            yield browser.new_page()
        finally:
            browser.close()


@pytest.fixture
def large(tmp_path, monkeypatch):
    """Per test, so no environment change outlives it on a shared xdist worker."""
    home = tmp_path
    for var, path in (("OFFICE_USER_CONFIG", "user.yaml"), ("OFFICE_STATE_HOME", "state"), ("OFFICE_DATA_HOME", "data")):
        monkeypatch.setenv(var, str(home / path))
    svc = server.build_fixture("large", home=home / "fx").start()
    svc.run_poller(interval=POLL_INTERVAL_S)
    httpd = server.make_server(svc, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield svc, httpd, f"http://127.0.0.1:{httpd.server_address[1]}/"
    svc.close()
    httpd.shutdown()
    httpd.server_close()


def test_snapshot_build_time_and_payload_size(large):
    svc, _, _ = large
    times = []
    begin = time.perf_counter()
    for _ in range(3):
        t0 = time.perf_counter()
        svc.poll(force=True)
        times.append(time.perf_counter() - t0)
    measure("snapshot build", statistics.median(times), SNAPSHOT_BUILD_S, "s", (begin, time.perf_counter()))
    snap = svc.snapshot()
    assert len(snap["entities"]["issues"]) >= 2000
    size = len(json.dumps(snap, separators=(",", ":")).encode())
    measure("snapshot payload", size, SNAPSHOT_BYTES, "bytes")


def test_delta_latency(large):
    svc, _, _ = large
    run_id = next(r["run_id"] for r in svc.snapshot()["entities"]["runs"].values() if r["liveness"] == "live")
    samples = []
    begin = time.perf_counter()
    for i in range(3):
        rev = svc.rev
        t0 = time.perf_counter()
        con = db.connect(svc.db_path)
        try:
            with db.transaction(con):
                con.execute("UPDATE runs SET goal=? WHERE id=?", (f"perf goal {i}", run_id))
        finally:
            con.close()
        deltas = []
        while not deltas and time.perf_counter() - t0 < DELTA_LATENCY_S * 3:
            deltas = [d for d in svc.wait_for(rev, 0.5) if (d["upserts"].get("runs") or {})]
        samples.append(time.perf_counter() - t0)
        assert deltas, "no delta for the changed run"
    measure("delta latency", max(samples), DELTA_LATENCY_S, "s", (begin, time.perf_counter()), waits=POLL_INTERVAL_S)


def test_first_render_scroll_and_reconnect_in_chromium(large, page):
    svc, httpd, url = large
    page.set_viewport_size({"width": 1440, "height": 900})
    t0 = time.perf_counter()
    page.goto(url)
    page.wait_for_selector("[data-testid=issue-row]", timeout=60000)
    measure("first render", time.perf_counter() - t0, FIRST_RENDER_S, "s", (t0, time.perf_counter()))
    scroll_t0 = time.perf_counter()
    frames = page.evaluate("""() => {
        const el = document.getElementById('issue-table');
        const out = [];
        for (let i = 1; i <= 60; i += 1) {
            const t0 = performance.now();
            el.scrollTop = i * (el.scrollHeight / 60);
            el.dispatchEvent(new Event('scroll'));
            out.push(performance.now() - t0);
        }
        return out.sort((a, b) => a - b);
    }""")
    measure("table scroll p95 frame", frames[int(len(frames) * 0.95) - 1], SCROLL_FRAME_MS, "ms",
            (scroll_t0, time.perf_counter()))
    # A dropped stream that cannot resume: reconnect from scratch and wait for the full snapshot.
    before = page.evaluate("window.officeStore.stats.snapshots + window.officeStore.stats.resyncs")
    t0 = time.perf_counter()
    page.evaluate("window.officeStore.connect({ fresh: true })")
    page.wait_for_function("(n) => window.officeStore.stats.snapshots + window.officeStore.stats.resyncs > n"
                           " && window.officeStore.status === 'live'", arg=before, timeout=int(RECONNECT_RESYNC_S * 3000))
    page.wait_for_selector("[data-testid=issue-row]")
    measure("reconnect to resync", time.perf_counter() - t0, RECONNECT_RESYNC_S, "s", (t0, time.perf_counter()))


def test_host_share_scales_time_and_still_fails_a_slowdown(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "host_share", lambda start, end: 0.2)
    measure("busy host", 2.5, 2.0, "s", (0.0, 1.0))  # 0.5 s on an idle host: within budget
    with pytest.raises(AssertionError, match="idle-equivalent"):
        measure("slow code", 12.0, 2.0, "s", (0.0, 1.0))  # 2.4 s on an idle host: over budget
    measure("busy host waits", 2.5, 2.5, "s", (0.0, 1.0), waits=0.2)  # 0.2 + 2.3 * 0.2 = 0.66 s: within budget
    with pytest.raises(AssertionError, match="idle-equivalent"):
        measure("slow waits", 6.0, 2.5, "s", (0.0, 1.0), waits=2.0)  # 2.0 + 4.0 * 0.2 = 2.8 s: over budget


def test_effective_config_is_resolved_once_until_a_config_file_changes(tmp_path, monkeypatch):
    """Every snapshot build reads the effective config, so an unchanged config must not be parsed again."""
    from office import config as cfg
    from office.web import service

    user = tmp_path / "user.yaml"
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(user))
    monkeypatch.setattr(service, "_config_memo", None, raising=False)
    first = service._effective_config()
    parsed = []
    real_safe_load = cfg.yaml.safe_load
    monkeypatch.setattr(cfg.yaml, "safe_load", lambda text: parsed.append(text) or real_safe_load(text))
    assert service._effective_config() == first
    assert parsed == [], "an unchanged config was parsed again"
    user.write_text("quota:\n  reserve_percent: 9\n", encoding="utf-8")
    assert service._effective_config()["quota"]["reserve_percent"] == 9
    service._effective_config()["quota"]["reserve_percent"] = -1  # a caller's edit must not reach the next call
    assert service._effective_config()["quota"]["reserve_percent"] == 9


def test_sampler_exits_when_its_parent_is_gone(tmp_path):
    """A sampler whose pytest was killed must not keep spinning: it would load the host and skew later runs."""
    proc = subprocess.Popen([sys.executable, "-c", SAMPLER, str(tmp_path / "share.log")], stdin=subprocess.PIPE)
    proc.stdin.close()  # what the parent's death does to its end of the pipe
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pytest.fail("the sampler kept running after its parent closed the pipe")
    finally:
        proc.kill()
        proc.wait()
