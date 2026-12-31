"""#1460: one shared supervisor serves every armed root wake instead of one process per run.

The process tests start the real `office _supervisor` under the isolated state home; no Herdr and no model is involved.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from conftest import approved_run
from office import db, discovery, paths, portable, root_wake, state
from office.util import pid_alive

PANE = "fake-workspace:p-root"


def arm(env, monkeypatch):
    monkeypatch.setenv("HERDR_PANE_ID", PANE)
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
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
    if portable.IS_WINDOWS:
        return _windows_supervisors()
    out = subprocess.run(["ps", "-axwwo", "pid=,ppid=,stat=,command="], capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and int(parts[1]) == os.getpid() and not parts[2].startswith("Z") \
                and "office _supervisor" in parts[3]:
            pids.append(int(parts[0]))
    return pids


def _windows_supervisors() -> list[int]:
    """Windows has no `ps` and shows no other process's command line. A supervisor starts in the state home, which
    is this test's own; where a venv's python.exe launcher started it, the interpreter is the launcher's child and
    the one that serves, so a process with a child there is not counted."""
    home = os.path.normcase(os.path.normpath(str(paths.state_home())))
    there = {pid for pid, cwd in (portable.windows_cwds() or {}).items()
             if os.path.normcase(os.path.normpath(cwd)) == home}
    launchers = {ppid for pid, ppid, _start, _name in portable.windows_process_table() or [] if pid in there}
    return sorted(there - launchers)


def bound_pid(con, run) -> int:
    """The supervisor pid the run's binding records. On Windows a starter records the pid it started, which in a
    venv is the python.exe launcher; the supervisor names itself in the pid file once it holds the lock, and the
    next ensure records that pid."""
    from office import supervisor
    if portable.IS_WINDOWS:
        assert wait_for(lambda: supervisor.live_pid() in supervisor_children()), "a supervisor holds the lock"
        root_wake.ensure(run)
    return root_wake._binding(con, run["id"])["supervisor_pid"]


def wait_for(predicate, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    return predicate()


def reap(pid: int, timeout: float = 30.0) -> bool:
    if portable.IS_WINDOWS:
        # No waitpid for a process that is not a Popen child. Its handle is signalled once it has closed its own
        # handles, its file locks with them; its exit code reads a moment before that.
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return not pid_alive(pid)
        try:
            return k32.WaitForSingleObject(ctypes.c_void_p(handle), int(timeout * 1000)) == 0
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))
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


def disarm(con, run, pids) -> bool:
    """Disarm and wait for each supervisor to exit by itself. False when one had to be killed."""
    root_wake.attach(con, run, off=True)
    clean = True
    for pid in pids:
        if not reap(pid, timeout=60):
            clean = False
            portable.kill(pid, portable.SIGKILL)
            reap(pid)
    return clean


def test_arming_and_ensuring_reuse_one_supervisor_that_does_the_runs_work(env, monkeypatch):
    from office import supervisor
    approved_run(env)
    con, run = arm(env, monkeypatch)
    expired_claim(con, run)
    root_wake.ensure(run)
    first = bound_pid(con, run)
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
    except BaseException:
        disarm(con, run, [first])
        raise
    assert disarm(con, run, [first]), "with no armed run left the supervisor exits by itself"
    assert supervisor.live_pid() is None


def test_a_killed_supervisor_is_replaced_by_the_next_ensure_and_the_run_is_served(env, monkeypatch):
    from office import supervisor
    approved_run(env)
    con, run = arm(env, monkeypatch)
    root_wake.ensure(run)
    first = bound_pid(con, run)
    assert wait_for(lambda: supervisor.live_pid() == first)
    portable.kill(first, portable.SIGKILL)
    assert reap(first)
    assert supervisor.live_pid() is None, "the lock dies with its process"
    expired_claim(con, run)
    root_wake.ensure(run)  # what office status / office wait run
    second = bound_pid(con, run)
    try:
        assert second and second != first
        assert wait_for(lambda: supervisor.live_pid() == second)
        assert wait_for(lambda: intent_state(con, run) == "awaiting_attachment"), "the replacement serves the run"
    finally:
        disarm(con, run, [second])


def test_serve_returns_while_another_holds_the_lock(env, monkeypatch):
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


class _SupervisorClock:
    """`time` as the supervisor module sees it: its sleep is `on_sleep`, every other name is the real module's.

    Patching the process-wide time.sleep would also record the sleeps of other threads and of waits on subprocesses."""

    def __init__(self, on_sleep):
        self._on_sleep = on_sleep

    def sleep(self, seconds):
        self._on_sleep(seconds)

    def __getattr__(self, name):
        return getattr(time, name)


def _scan_is_paced(sleeps) -> bool:
    """Every supervisor sleep is at least one wake tick (root_wake.MIN_POLL): a faster scan is a bug."""
    return bool(sleeps) and min(sleeps) >= root_wake.MIN_POLL


def _serve_three_runs(monkeypatch, **serve_kw):
    """Run the shared supervisor over three armed runs until each has its own thread, then disarm them.
    Returns (thread name serving each run, the supervisor's own sleeps, serve's result, the serving thread)."""
    from office import supervisor
    armed = ["run-a", "run-b", "run-c"]
    release = threading.Event()
    served: dict[str, str] = {}

    def fake_supervise(run_id, *, stop):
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

    monkeypatch.setattr(supervisor, "time", _SupervisorClock(fake_sleep))
    result = {}
    thread = threading.Thread(target=lambda: result.setdefault("code", supervisor.serve(**serve_kw)))
    thread.start()
    thread.join(30)
    return served, sleeps, result, thread


def test_one_process_serves_every_armed_run_in_its_own_thread_and_exits_when_none_remain(env, monkeypatch):
    from office import supervisor
    served, sleeps, result, thread = _serve_three_runs(monkeypatch)
    assert not thread.is_alive() and result["code"] == 0
    assert sorted(served) == ["run-a", "run-b", "run-c"]
    assert len(set(served.values())) == 3, "each run has its own thread in the one process"
    assert _scan_is_paced(sleeps), f"the scan is never faster than a wake tick: {sleeps}"
    assert supervisor.live_pid() is None and not supervisor.pid_path().exists()


def test_a_scan_faster_than_a_wake_tick_fails_the_pacing_check(env, monkeypatch):
    served, sleeps, result, thread = _serve_three_runs(monkeypatch, scan=0.01)
    assert not thread.is_alive() and result["code"] == 0 and sorted(served) == ["run-a", "run-b", "run-c"]
    assert sleeps and max(sleeps) < root_wake.MIN_POLL, sleeps
    assert not _scan_is_paced(sleeps)


def test_the_sleep_record_holds_only_the_supervisors_own_sleeps(monkeypatch):
    """A 0.001 s sleep from another thread, or while the test waits on a subprocess, is not a supervisor scan."""
    from office import supervisor
    record = []
    monkeypatch.setattr(supervisor, "time", _SupervisorClock(record.append))
    worker = threading.Thread(target=lambda: [time.sleep(0.001) for _ in range(20)])
    worker.start()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
    try:
        while child.poll() is None:
            time.sleep(0.001)  # the test waits on the subprocess
    finally:
        child.wait(30)
        worker.join(30)
    assert record == [], record
    supervisor.time.sleep(0.5)  # the supervisor's own sleep is recorded
    assert record == [0.5] and _scan_is_paced(record)
    assert not _scan_is_paced([0.001]), "a scan below root_wake.MIN_POLL still fails the pacing check"


def test_a_run_whose_loop_ends_early_is_restarted_with_backoff_not_every_scan(env, monkeypatch):
    """A run a legacy _wake_supervise process still holds ends its thread at once; the scan backs off."""
    from office import supervisor
    starts = []
    monkeypatch.setattr(root_wake, "supervise", lambda run_id, *, stop: starts.append(time.monotonic()) or 0)
    monkeypatch.setattr(supervisor, "armed_runs", lambda: ["held-elsewhere"])
    real_sleep = time.sleep
    scans = []

    def fake_sleep(seconds):
        scans.append(seconds)
        if len(scans) >= 40:
            raise KeyboardInterrupt
        real_sleep(0.02)

    monkeypatch.setattr(supervisor, "time", _SupervisorClock(fake_sleep))
    with pytest.raises(KeyboardInterrupt):
        supervisor.serve(scan=0.05)
    assert 2 <= len(starts) < 10, f"{len(starts)} starts in 40 scans"
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    for n, gap in enumerate(gaps, start=1):
        assert gap >= 0.05 * 2 ** n * 0.9, f"restart {n} after {gap:.3f}s: {gaps}"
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


def test_the_watchdog_starts_once_per_run_in_a_process_and_again_after_it_ended(monkeypatch):
    stop = threading.Event()
    calls = []

    def loop(run_id):
        calls.append(run_id)
        stop.wait(30)

    monkeypatch.setattr(root_wake, "_watchdog_loop", loop)
    try:
        root_wake._start_watchdog("run-w")
        first = root_wake._WATCHDOGS["run-w"]
        root_wake._start_watchdog("run-w")
        assert root_wake._WATCHDOGS["run-w"] is first, "a live watchdog is not started twice"
        assert wait_for(lambda: calls == ["run-w"], 10)
        stop.set()
        first.join(10)
        stop.clear()
        root_wake._start_watchdog("run-w")
        assert root_wake._WATCHDOGS["run-w"] is not first
        assert wait_for(lambda: calls == ["run-w", "run-w"], 10)
    finally:
        stop.set()
        root_wake._WATCHDOGS["run-w"].join(10)
        root_wake._WATCHDOGS.pop("run-w", None)


def test_the_supervisor_command_skips_the_rebuild_probe(monkeypatch):
    from office import cli, supervisor, version
    probed = []
    monkeypatch.setattr(version, "rebuilding_reason", lambda: probed.append(1) or "ImportError: partial")
    monkeypatch.setattr(supervisor, "serve", lambda: 0)
    assert cli.main(["_supervisor"]) == 0
    assert probed == []


def test_armed_runs_serves_only_live_herdr_runs_of_its_runtime_and_herdr_server(env, monkeypatch):
    from office import supervisor
    approved_run(env)
    con, run = arm(env, monkeypatch)
    assert supervisor.armed_runs() == [run["id"]]
    assert supervisor.socket_file(run["id"]).read_text() == "", "arming records the root's Herdr server"

    def without(sql, args=()):
        with db.transaction(con):
            con.execute(sql, args)
        try:
            return supervisor.armed_runs()
        finally:
            with db.transaction(con):
                con.execute("UPDATE root_wake_bindings SET harness='herdr', enabled=1 WHERE run_id=?", (run["id"],))

    assert without("UPDATE root_wake_bindings SET harness='proc' WHERE run_id=?", (run["id"],)) == []
    assert without("UPDATE root_wake_bindings SET enabled=0 WHERE run_id=?", (run["id"],)) == []
    supervisor.record_socket(run["id"], "/elsewhere/herdr.sock")
    assert supervisor.armed_runs() == [], "a run on another Herdr server is that server's supervisor's"
    supervisor.socket_file(run["id"]).unlink()
    assert supervisor.armed_runs() == [], "an unrecorded run waits for root_wake.ensure to record it"
    assert supervisor.record_socket(run["id"], replace=False) == ""
    assert supervisor.record_socket(run["id"], "/other.sock", replace=False) == "", "an existing record is kept"
    pinned = con.execute("SELECT office_version FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
    with db.transaction(con):
        con.execute("UPDATE runs SET office_version='999.0.0' WHERE id=?", (run["id"],))
    assert supervisor.armed_runs() == [], "a run this runtime may not operate is not ticked by it"
    with db.transaction(con):
        con.execute("UPDATE runs SET office_version=? WHERE id=?", (pinned, run["id"]))
    with db.transaction(con):
        con.execute("UPDATE runs SET phase=? WHERE id=?", (sorted(state.TERMINAL_PHASES)[0], run["id"]))
    assert supervisor.armed_runs() == []


def test_each_herdr_server_gets_its_own_supervisor_started_with_that_socket(env, monkeypatch):
    from office import supervisor
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    spawned = []
    real_popen = subprocess.Popen

    def popen(argv, **kw):
        if "_supervisor" not in argv:
            return real_popen(argv, **kw)  # pid_gone's ps
        spawned.append(kw["env"])
        return type("Proc", (), {"pid": os.getpid()})()

    monkeypatch.setattr(supervisor.subprocess, "Popen", popen)
    assert supervisor.lock_path("/a.sock") != supervisor.lock_path("")
    supervisor.ensure_running("/a.sock")
    assert spawned[-1]["HERDR_SOCKET_PATH"] == "/a.sock"
    assert supervisor.ensure_running("/a.sock") == os.getpid() and len(spawned) == 1, "a starting supervisor is reused"
    monkeypatch.setenv("HERDR_SOCKET_PATH", "/b.sock")
    supervisor.ensure_running("")
    assert "HERDR_SOCKET_PATH" not in spawned[-1], "the default server is not the starter's own"
    assert len(spawned) == 2


def test_an_arm_racing_the_supervisors_exit_is_picked_up(env, monkeypatch):
    """The scan sees no run, then a run is armed before the lock is released: the supervisor serves it."""
    from office import supervisor
    answers = [[], ["run-x"], ["run-x"]]
    served = []
    monkeypatch.setattr(supervisor, "armed_runs", lambda: answers.pop(0) if answers else [])
    monkeypatch.setattr(root_wake, "supervise", lambda run_id, *, stop: served.append(run_id) or 0)
    assert supervisor.serve(scan=0.01) == 0
    assert served == ["run-x"]


def test_a_failing_scan_keeps_the_runs_it_serves(env, monkeypatch):
    from office import supervisor
    release = threading.Event()
    starts = []
    calls = {"n": 0}

    def scan():
        calls["n"] += 1
        if calls["n"] == 1:
            return ["run-y"]
        if calls["n"] <= 6:
            raise OSError("runs.db busy")
        release.set()
        return []

    def fake_supervise(run_id, *, stop):
        starts.append(run_id)
        release.wait(30)
        return 0

    monkeypatch.setattr(supervisor, "armed_runs", scan)
    monkeypatch.setattr(root_wake, "supervise", fake_supervise)
    assert supervisor.serve(scan=0.01) == 0
    assert starts == ["run-y"], "a scan failure neither drops nor restarts the served run"
    assert calls["n"] >= 7
