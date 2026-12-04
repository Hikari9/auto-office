"""#1460: one shared supervisor serves every armed root wake instead of one process per run.

The process tests start the real `office _supervisor` under the isolated state home; no Herdr and no model is involved.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time

import pytest

from conftest import approved_run
from office import db, discovery, root_wake, state

PANE = "fake-workspace:p-root"


def arm(env, monkeypatch):
    monkeypatch.setenv("HERDR_PANE_ID", PANE)
    monkeypatch.delenv("OFFICE_DISPATCH_ID", raising=False)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0])
    with db.transaction(con):
        discovery.bind(con, run, [("herdr", PANE)], "resume")
    monkeypatch.setattr(root_wake, "_agent_in_pane", lambda pane: ("root-claude", "idle") if pane == PANE else None)
    assert "enabled" in root_wake.attach(con, run)
    return con, run


def supervisor_children() -> list[int]:
    """Live (not zombie) `office _supervisor` processes this test process started."""
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,stat=,command="], capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and int(parts[1]) == os.getpid() and not parts[2].startswith("Z") \
                and "office _supervisor" in parts[3]:
            pids.append(int(parts[0]))
    return pids


def wait_for(predicate, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    return predicate()


def reap(pid: int, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return True
        if done:
            return True
        time.sleep(0.1)
    return False


def expired_claim(con, run) -> None:
    """A claimed wake whose lease ran out: only a supervisor tick moves it to awaiting_attachment."""
    with db.transaction(con):
        con.execute("INSERT INTO root_wake_intents(run_id, event_seq, kind, state, attempts, token, lease_until, "
                    "created_at) VALUES(?, 999999, 'submit', 'claimed', 1, 'tok', '2000-01-01T00:00:00+00:00', "
                    "'2000-01-01T00:00:00+00:00')", (run["id"],))


def intent_state(con, run) -> str:
    return con.execute("SELECT state FROM root_wake_intents WHERE run_id=? AND event_seq=999999",
                       (run["id"],)).fetchone()[0]


def disarm(con, run, pids):
    root_wake.attach(con, run, off=True)
    for pid in pids:
        if not reap(pid):
            os.kill(pid, signal.SIGKILL)
            reap(pid)


def test_arming_and_ensuring_reuse_one_supervisor_that_does_the_runs_work(env, monkeypatch):
    from office import supervisor
    approved_run(env)
    con, run = arm(env, monkeypatch)
    expired_claim(con, run)
    root_wake.ensure(run)
    first = root_wake._binding(con, run["id"])["supervisor_pid"]
    assert first
    try:
        root_wake.ensure(run)
        root_wake.ensure(run)
        assert supervisor.ensure_running() in (first, None)
        assert wait_for(lambda: supervisor.live_pid() == first), "the first supervisor holds the lock"
        assert root_wake._binding(con, run["id"])["supervisor_pid"] == first
        # Racing starters may each spawn one; every extra exits at once on the held lock.
        assert wait_for(lambda: supervisor_children() == [first]), supervisor_children()
        assert wait_for(lambda: intent_state(con, run) == "awaiting_attachment"), "the supervisor ticked the run"
    finally:
        disarm(con, run, [first])
    assert supervisor.live_pid() is None, "with no armed run left the supervisor exits"


def test_a_killed_supervisor_is_replaced_by_the_next_ensure_and_the_run_is_served(env, monkeypatch):
    from office import supervisor
    approved_run(env)
    con, run = arm(env, monkeypatch)
    root_wake.ensure(run)
    first = root_wake._binding(con, run["id"])["supervisor_pid"]
    assert wait_for(lambda: supervisor.live_pid() == first)
    os.kill(first, signal.SIGKILL)
    assert reap(first)
    assert supervisor.live_pid() is None, "the lock dies with its process"
    expired_claim(con, run)
    root_wake.ensure(run)  # what office status / office wait run
    second = root_wake._binding(con, run["id"])["supervisor_pid"]
    try:
        assert second and second != first
        assert wait_for(lambda: supervisor.live_pid() == second)
        assert wait_for(lambda: intent_state(con, run) == "awaiting_attachment"), "the replacement serves the run"
    finally:
        disarm(con, run, [second])


def test_serve_returns_at_once_while_another_holds_the_lock(env, monkeypatch):
    from office import supervisor
    started = []
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *a, **k: started.append(a))
    held = supervisor._take()
    assert held is not None
    try:
        supervisor.pid_path().write_text(str(os.getpid()))
        assert supervisor.serve() == 0
        assert supervisor.ensure_running() == os.getpid()
        assert supervisor.live_pid() == os.getpid()
        assert started == [], "a held lock never starts a second supervisor"
    finally:
        held.close()
    assert supervisor.live_pid() is None


def test_one_process_serves_every_armed_run_in_its_own_thread_and_exits_when_none_remain(env, monkeypatch):
    from office import supervisor
    armed = ["run-a", "run-b", "run-c"]
    release = threading.Event()
    served: dict[str, str] = {}

    def fake_supervise(run_id):
        served[run_id] = threading.current_thread().name
        release.wait(10)
        return 0

    monkeypatch.setattr(root_wake, "supervise", fake_supervise)
    monkeypatch.setattr(supervisor, "armed_runs", lambda: list(armed))
    real_sleep = time.sleep
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(served) == 3 and not release.is_set():
            armed.clear()  # every run disarmed: their loops end
            release.set()
        real_sleep(0.01)

    monkeypatch.setattr(supervisor.time, "sleep", fake_sleep)
    result = {}
    thread = threading.Thread(target=lambda: result.setdefault("code", supervisor.serve()))
    thread.start()
    thread.join(30)
    assert not thread.is_alive() and result["code"] == 0
    assert sorted(served) == ["run-a", "run-b", "run-c"]
    assert len(set(served.values())) == 3, "each run has its own thread in the one process"
    assert sleeps and min(sleeps) >= root_wake.MIN_POLL, "the scan is never faster than a wake tick"
    assert supervisor.live_pid() is None and not supervisor.pid_path().exists()


def test_a_run_whose_loop_ends_early_is_restarted_with_backoff_not_every_scan(env, monkeypatch):
    """A run a legacy _wake_supervise process still holds ends its thread at once; the scan backs off."""
    from office import supervisor
    starts = []
    monkeypatch.setattr(root_wake, "supervise", lambda run_id: starts.append(time.monotonic()) or 0)
    monkeypatch.setattr(supervisor, "armed_runs", lambda: ["held-elsewhere"])
    real_sleep = time.sleep
    scans = []

    def fake_sleep(seconds):
        scans.append(seconds)
        if len(scans) >= 40:
            raise KeyboardInterrupt
        real_sleep(0.02)

    monkeypatch.setattr(supervisor.time, "sleep", fake_sleep)
    with pytest.raises(KeyboardInterrupt):
        supervisor.serve(scan=0.05)
    assert 1 <= len(starts) < 10, f"{len(starts)} restarts in 40 scans"
    assert supervisor.live_pid() is None


def test_a_run_held_by_a_legacy_per_run_supervisor_is_not_ticked_twice(env, monkeypatch):
    from office import paths, portable
    approved_run(env)
    con, run = arm(env, monkeypatch)
    ticks = []
    monkeypatch.setattr(root_wake, "_supervise_tick", lambda run_id: ticks.append(run_id) or True)
    lock_file = paths.run_dir(run["id"]) / "root-wake.lock"
    with lock_file.open("a+") as held:
        portable.lock_exclusive(held, blocking=False)
        assert root_wake.supervise(run["id"], once=True) == 0
    assert ticks == []


def test_the_watchdog_starts_once_per_run_in_a_process(monkeypatch):
    stop = threading.Event()
    calls = []

    def loop(run_id):
        calls.append(run_id)
        stop.wait(10)

    monkeypatch.setattr(root_wake, "_watchdog_loop", loop)
    try:
        root_wake._start_watchdog("run-w")
        root_wake._start_watchdog("run-w")
        time.sleep(0.1)
        assert calls == ["run-w"]
    finally:
        stop.set()
        root_wake._WATCHDOGS["run-w"].join(5)
        root_wake._WATCHDOGS.pop("run-w", None)


def test_the_supervisor_command_skips_the_rebuild_probe(monkeypatch):
    from office import cli, supervisor, version
    probed = []
    monkeypatch.setattr(version, "rebuilding_reason", lambda: probed.append(1) or "ImportError: partial")
    monkeypatch.setattr(supervisor, "serve", lambda: 0)
    assert cli.main(["_supervisor"]) == 0
    assert probed == []
