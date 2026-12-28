"""#1786: an in-place upgrade must not leave the old wake supervisor holding the lock.

The upgrade tests run a real install: a venv whose site-packages hold a copy of this source, replaced in place while its
`office _supervisor` runs. A fake `herdr` on PATH records the prompts; no model and no real Herdr is involved.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import venv
from pathlib import Path

import pytest

from conftest import approved_run
from host_tools import write_launcher
from office import db, discovery, paths, portable, root_wake, state, version
from office.util import pid_alive

ROOT = Path(__file__).resolve().parents[2]
RESOURCES = ("config", "schemas", "catalog", "adapters", "skills")
MAJOR, MINOR = version.release_key(version.base_version())[:2]
OLD, NEW = f"{MAJOR}.{MINOR}.0", f"{MAJOR}.{MINOR + 1}.0"
PANES = {"root-a": "fake:p-a", "root-b": "fake:p-b"}
HERDR = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args, log = sys.argv[1:], Path(os.environ["FAKE_PROMPTS"])
panes = json.loads(os.environ["FAKE_PANES"])
prompted = [json.loads(line)["agent"] for line in log.read_text().splitlines()] if log.exists() else []
result = {}
if args[:2] == ["agent", "list"]:
    result = {"agents": [{"name": n, "agent": "claude", "pane_id": p} for n, p in panes.items()]}
elif args[:2] == ["agent", "get"]:
    result = {"agent": {"name": args[2], "agent": "claude", "pane_id": panes[args[2]], "status": "idle"}}
elif args[:2] == ["agent", "read"]:
    print("esc to interrupt\\nctx: 22k" if args[2] in prompted else "idle")
    sys.exit(0)
elif args[:2] == ["agent", "prompt"]:
    with log.open("a") as fh:
        fh.write(json.dumps({"agent": args[2], "message": args[3]}) + "\\n")
    result = {"ok": True}
print(json.dumps({"result": result}))
'''


def wait_for(predicate, timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    return predicate()


class Install:
    """A non-editable Office install that `put` replaces at the same path, as `uv tool install --force` does."""

    def __init__(self, root: Path):
        venv.create(root, with_pip=False)
        scripts = root / ("Scripts" if portable.IS_WINDOWS else "bin")
        self.python = str(scripts / ("python.exe" if portable.IS_WINDOWS else "python"))
        self.site = Path(subprocess.run([self.python, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                                        check=True, capture_output=True, text=True, env=self.env()).stdout.strip())
        # The dependencies come from the test interpreter; a path file does not process that directory's own .pth files,
        # so its editable auto-office stays out.
        (self.site / "deps.pth").write_text("\n".join(p for p in sys.path if "site-packages" in p) + "\n")

    @staticmethod
    def env() -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OFFICE_VERSION_OVERRIDE")}

    def put(self, ver: str) -> None:
        for old in (self.site / "office", *self.site.glob("auto_office-*.dist-info")):
            shutil.rmtree(old, ignore_errors=True)
        package = self.site / "office"
        shutil.copytree(ROOT / "src" / "office", package, ignore=shutil.ignore_patterns("__pycache__"))
        for name in RESOURCES:
            shutil.copytree(ROOT / name, package / "_resources" / name)
        shutil.copy(ROOT / "SKILL.md", package / "_resources" / "SKILL.md")
        (package / "_version.py").write_text(f'__version__ = "{ver}"\n')
        info = self.site / f"auto_office-{ver}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: auto-office\nVersion: {ver}\n")

    def office(self, env, *args) -> str:
        proc = subprocess.run([self.python, "-m", "office", *args], cwd=env.repo, env=self.env(), capture_output=True,
                              text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout


def supervisor_pid() -> int | None:
    for path in (paths.state_home() / "supervisors").glob("*.pid"):
        try:
            pid = int(path.read_text())
        except (OSError, ValueError):
            continue
        if pid_alive(pid):
            return pid
    return None


def served(run_id: str) -> bool:
    """Some process runs this run's wake loop."""
    with (paths.run_dir(run_id) / "root-wake.lock").open("a+") as fh:
        try:
            portable.lock_exclusive(fh, blocking=False)
        except (BlockingIOError, PermissionError):
            return True
    return False


def arm(con, run_id: str, agent: str, monkeypatch) -> dict:
    monkeypatch.setenv("HERDR_PANE_ID", PANES[agent])
    run = state.get_run(con, run_id)
    with db.transaction(con):
        discovery.bind(con, run, [("herdr", PANES[agent])], "resume")
    assert "enabled" in root_wake.attach(con, run)
    return run


def event(con, run_id: str, text: str) -> None:
    """An event that always carries a wake of its own."""
    with db.transaction(con):
        state.emit(con, state.get_run(con, run_id), "ctx.high", text)


@pytest.fixture
def host(env, monkeypatch):
    """The install on the old line, a fake Herdr, and this process answering as the new line."""
    monkeypatch.setattr(version, "current", lambda: NEW)
    write_launcher(env.bin / "herdr", HERDR)
    log = env.tmp / "prompts.jsonl"
    monkeypatch.setenv("FAKE_PROMPTS", str(log))
    monkeypatch.setenv("FAKE_PANES", json.dumps(PANES))
    install = Install(env.tmp / "tool")
    install.put(OLD)
    install.prompts = lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    yield install
    con = env.con()
    with db.transaction(con):
        con.execute("UPDATE root_wake_bindings SET enabled=0")
    if not wait_for(lambda: supervisor_pid() is None):
        portable.kill(supervisor_pid(), portable.SIGKILL)  # this test's own: its state home is this test's


def test_an_in_place_upgrade_hands_every_armed_run_to_the_new_version(env, host, monkeypatch):
    approved_run(env)
    con = env.con()
    first = con.execute("SELECT id FROM runs").fetchone()[0]
    with db.transaction(con):
        con.execute("UPDATE runs SET office_version=?", (version.release_line(OLD),))
    arm(con, first, "root-a", monkeypatch)
    assert "wake: armed" in host.office(env, "--run", first, "status")
    assert wait_for(lambda: served(first)), "the old supervisor serves the first run"
    old_pid = supervisor_pid()

    host.put(NEW)
    event(con, first, "written during the upgrade")
    monkeypatch.setenv("HERDR_PANE_ID", PANES["root-b"])  # starting a run binds the caller's pane to it
    env.office("start", "second goal", "--planner", "inline", check=0)
    second = con.execute("SELECT id FROM runs WHERE id!=?", (first,)).fetchone()[0]
    assert con.execute("SELECT office_version FROM runs WHERE id=?", (second,)).fetchone()[0] == version.release_line(NEW)
    arm(con, second, "root-b", monkeypatch)
    host.office(env, "--run", second, "status")
    event(con, second, "written on the new line")

    assert wait_for(lambda: {p["agent"] for p in host.prompts()} == {"root-a", "root-b"}), host.prompts()
    assert wait_for(lambda: supervisor_pid() not in (None, old_pid) and not pid_alive(old_pid)), "the old one is gone"
    assert wait_for(lambda: served(first) and served(second))
    time.sleep(3)  # several ticks of the new supervisor: nothing is sent twice
    texts = {agent: [p["message"] for p in host.prompts() if p["agent"] == agent] for agent in PANES}
    assert [len(t) for t in texts.values()] == [1, 1], texts
    assert "written during the upgrade" in texts["root-a"][0]
    assert "written on the new line" in texts["root-b"][0]
    assert "wake: armed" in host.office(env, "--run", second, "status")


# --- status tells a run no supervisor serves -------------------------------------------------------------------------


@pytest.fixture
def armed_run(env, monkeypatch):
    approved_run(env)
    con = env.con()
    monkeypatch.setattr(root_wake, "_agent_in_pane", lambda pane: ("root-a", "idle"))
    run = arm(con, con.execute("SELECT id FROM runs").fetchone()[0], "root-a", monkeypatch)
    return con, run


@pytest.fixture
def holder(armed_run):
    """This process holds the supervisor lock and records `ver` as a live supervisor of that version does."""
    from office import supervisor
    held = supervisor._take()
    supervisor._write_pid()
    os.utime(supervisor.pid_path(), (1, 1))  # long past the startup grace
    yield lambda ver: supervisor._write(supervisor.version_path(), f"{os.getpid()} {ver}")
    held.close()


def test_status_does_not_say_armed_while_the_supervisor_is_too_old_for_the_run(armed_run, holder):
    con, run = armed_run
    holder(OLD)
    with db.transaction(con):
        con.execute("UPDATE runs SET office_version=?", (version.release_line(NEW),))
    run = state.get_run(con, run["id"])
    (line,) = root_wake.lines(con, run)
    assert line.startswith(f"wake: not served (wake supervisor pid {os.getpid()} runs Office {OLD}"), line
    assert not root_wake.armed(con, run), "guidance must send the root to office wait"
    assert root_wake.metrics(con, run)["listener_active"] is False
    root_wake.ensure(run)
    assert root_wake._binding(con, run["id"])["supervisor_pid"] is None, "it is not recorded as serving the run"

    with (paths.run_dir(run["id"]) / "root-wake.lock").open("a+") as fh:  # its loop runs all the same
        portable.lock_exclusive(fh, blocking=False)
        assert root_wake.lines(con, run)[0].startswith("wake: armed")

    holder(NEW)
    assert root_wake.armed(con, run) and root_wake.lines(con, run)[0].startswith("wake: armed")


def test_status_does_not_say_armed_for_a_supervisor_without_a_version_record_or_with_none_running(armed_run, holder):
    from office import supervisor
    con, run = armed_run
    assert "has not recorded its version" in root_wake.lines(con, run)[0]
    supervisor._write(supervisor.version_path(), f"999999999 {NEW}")
    assert "has not recorded its version" in root_wake.lines(con, run)[0], "a record of an ended process says nothing"


def test_status_says_when_no_supervisor_runs(armed_run):
    con, run = armed_run
    assert root_wake.lines(con, run)[0].startswith("wake: not served (no wake supervisor is running)")
    assert not root_wake.armed(con, run)


# --- leaving for the successor ---------------------------------------------------------------------------------------


@pytest.fixture
def upgrade(env, monkeypatch):
    """`serve` in this process with one served run; the version on disk and the health probe are switches."""
    from office import supervisor
    box = {"disk": OLD, "healthy": True, "probes": 0, "successors": 0, "scans": 0}

    def healthy():
        box["probes"] += 1
        return box["healthy"]

    def successor():
        box["lock_free"] = (fh := supervisor._take()) is not None
        fh.close()
        box["successors"] += 1

    monkeypatch.setattr(version, "LOADED", OLD, raising=False)
    monkeypatch.setattr(version, "on_disk", lambda: box["disk"])
    monkeypatch.setattr(root_wake, "_install_healthy", healthy)
    monkeypatch.setattr(supervisor, "ensure_running", successor)
    monkeypatch.setattr(supervisor, "armed_runs", lambda: box.update(scans=box["scans"] + 1) or ["run-x"])
    return box


def serve_in_thread() -> threading.Thread:
    from office import supervisor
    thread = threading.Thread(target=lambda: supervisor.serve(scan=0.01), daemon=True)
    thread.start()
    return thread


def test_an_install_replaced_before_the_lock_is_taken_is_still_left_for_the_successor(upgrade, monkeypatch):
    """The supervisor's code was loaded from the old install, so what is on disk when it gets the lock is not its own."""
    monkeypatch.setattr(root_wake, "supervise", lambda run_id, *, stop: stop.wait(30))
    upgrade["disk"] = NEW
    thread = serve_in_thread()
    thread.join(10)
    assert not thread.is_alive() and upgrade["successors"] == 1


def test_a_tick_in_flight_finishes_before_the_successor_starts(upgrade, monkeypatch):
    from office import supervisor
    ticking, finish, log = threading.Event(), threading.Event(), []

    def supervise(run_id, *, stop):
        ticking.set()
        finish.wait(30)
        log.append(("tick ended", upgrade["successors"], stop.is_set()))

    monkeypatch.setattr(root_wake, "supervise", supervise)
    thread = serve_in_thread()
    assert ticking.wait(10)
    upgrade["disk"] = NEW
    time.sleep(0.5)
    assert upgrade["successors"] == 0 and supervisor.live_pid() == os.getpid(), "it waits, still holding the lock"
    finish.set()
    thread.join(10)
    assert not thread.is_alive()
    assert log == [("tick ended", 0, True)]
    assert upgrade["successors"] == 1 and upgrade["lock_free"], "the successor finds the lock free"
    assert not supervisor.version_path().exists()


def test_a_hung_tick_does_not_keep_the_other_runs_from_the_successor(upgrade, monkeypatch):
    from office import supervisor
    release = threading.Event()
    monkeypatch.setattr(supervisor, "HANDOVER_SECONDS", 0.2)
    monkeypatch.setattr(root_wake, "supervise", lambda run_id, *, stop: release.wait(30))
    thread = serve_in_thread()
    assert wait_for(lambda: upgrade["scans"] > 1, 10)
    upgrade["disk"] = NEW
    thread.join(10)
    release.set()
    assert not thread.is_alive() and upgrade["successors"] == 1


def test_an_unhealthy_or_unreadable_install_keeps_the_running_supervisor(upgrade, monkeypatch):
    from office import supervisor
    monkeypatch.setattr(supervisor, "UPGRADE_PROBE_SECONDS", 0.3)
    monkeypatch.setattr(root_wake, "supervise", lambda run_id, *, stop: stop.wait(30))
    thread = serve_in_thread()
    assert wait_for(lambda: upgrade["scans"] > 1, 10)
    upgrade["disk"] = None
    seen = upgrade["scans"]
    assert wait_for(lambda: upgrade["scans"] > seen + 5, 10)
    assert upgrade["probes"] == 0, "a missing version file is not a new version"
    upgrade.update(disk=NEW, healthy=False)
    seen = upgrade["scans"]
    assert wait_for(lambda: upgrade["probes"] >= 2, 10)
    assert thread.is_alive() and upgrade["successors"] == 0
    assert upgrade["scans"] - seen > upgrade["probes"], "it scans on between probes"
    upgrade["healthy"] = True
    thread.join(10)
    assert not thread.is_alive() and upgrade["successors"] == 1


def test_a_stopped_loop_runs_no_further_tick_and_frees_the_run(env, monkeypatch):
    approved_run(env)
    run_id = env.con().execute("SELECT id FROM runs").fetchone()[0]
    stop, ticks = threading.Event(), []
    monkeypatch.setattr(root_wake, "_start_watchdog", lambda run_id: None)
    monkeypatch.setattr(root_wake, "_supervise_tick", lambda run_id: ticks.append(1) or stop.set() or True)
    assert root_wake.supervise(run_id, stop=stop) == 0
    assert ticks == [1] and not served(run_id)


def test_the_version_on_disk_is_read_fresh_and_none_while_the_file_is_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "PACKAGE_ROOT", tmp_path)
    assert version.on_disk() is None
    for ver in (OLD, NEW):
        (tmp_path / "_version.py").write_text(f'"""doc"""\n__version__ = "{ver}"\n')
        assert version.on_disk() == ver
    monkeypatch.undo()
    assert version.on_disk() == version.base_version()


# --- an update into an install of its own (#1803) ----------------------------------------------------------------------


def _root(name: str) -> tuple[Path, Path]:
    """(install root, its office entry), as `office update` lays them out."""
    from office import self_update
    root = self_update.install_roots() / name
    (root / "bin").mkdir(parents=True)
    os.symlink(root / "tools" / "auto-office" / "bin" / "office", root / "bin" / "office")
    return root, root / "bin" / "office"


@pytest.mark.skipif(portable.IS_WINDOWS, reason="the update's launcher is POSIX only")
def test_1803_an_update_into_its_own_install_hands_the_runs_over_once(env, host, monkeypatch):
    from office import self_update
    approved_run(env)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    with db.transaction(con):
        con.execute("UPDATE runs SET office_version=?", (version.release_line(OLD),))
    (old_root, old_office), (new_root, new_office) = _root("20260101-old"), _root("20260102-new")
    old, new = Install(old_root / "tools" / "auto-office"), Install(new_root / "tools" / "auto-office")
    old.put(OLD)
    new.put(NEW)
    entry = env.tmp / "entry" / "office"
    self_update._swap(entry, old_office)
    arm(con, run_id, "root-a", monkeypatch)
    old.office(env, "--run", run_id, "status")
    assert wait_for(lambda: served(run_id)), "the old install's supervisor serves the run"
    old_pid = supervisor_pid()
    time.sleep(1.5)
    assert pid_alive(old_pid), "without an update it stays"

    self_update._swap(entry, new_office)
    self_update._record_current(entry, new_office, old_office)
    assert old_root in self_update._running_roots(self_update.install_roots())
    event(con, run_id, "written during the update")
    assert wait_for(lambda: not pid_alive(old_pid)), "the old supervisor left"
    assert wait_for(lambda: served(run_id) and supervisor_pid() not in (None, old_pid)), "the new one serves the run"
    assert wait_for(host.prompts)
    time.sleep(3)
    assert [("written during the update" in p["message"]) for p in host.prompts()] == [True], host.prompts()
    # The old root is free now, so the next update removes it; the root in use stays although nobody names it.
    monkeypatch.setattr(self_update, "_protected_roots", lambda: set())
    assert self_update._prune(set()) == [old_root] and new_root.is_dir()


@pytest.fixture
def replaced(upgrade, monkeypatch):
    """`upgrade`, with the install replaced by one of its own; `python` is what `_next_install` finds."""
    from office import self_update, supervisor
    upgrade.update(python=None, started=[])
    monkeypatch.setattr(self_update, "replaced_by", lambda python: "new-python")
    monkeypatch.setattr(supervisor, "_next_install", lambda runs: upgrade["python"])
    monkeypatch.setattr(supervisor, "_spawn", lambda python, socket: upgrade["started"].append(python))
    monkeypatch.setattr(supervisor, "UPGRADE_PROBE_SECONDS", 0.05)
    monkeypatch.setattr(root_wake, "supervise", lambda run_id, *, stop: stop.wait(30))
    return upgrade


def test_1803_a_supervisor_stays_until_the_new_install_can_take_over(replaced):
    thread = serve_in_thread()
    assert wait_for(lambda: replaced["scans"] > 5, 10)
    assert thread.is_alive() and not replaced["started"]
    replaced["python"] = ("new-python", NEW)
    thread.join(10)
    assert not thread.is_alive() and replaced["started"] == ["new-python"] and replaced["successors"] == 0


@pytest.mark.parametrize("unknown", [False, True], ids=["incompatible", "unreadable"])
def test_1803_a_run_armed_during_the_handover_that_the_new_install_may_not_operate_is_kept(replaced, monkeypatch, unknown):
    """It was armed after the check and before the lock was free: its starter found the lock held and relies on us."""
    from office import supervisor
    answers = iter([False])

    def may_operate(ver, runs):
        answer = next(answers, True)
        if not answer and unknown:
            raise OSError("runs.db cannot be read")
        return answer

    monkeypatch.setattr(supervisor, "_may_operate", may_operate)
    replaced["python"] = ("new-python", NEW)
    served = []
    monkeypatch.setattr(root_wake, "supervise", lambda run_id, *, stop: (served.append(run_id), stop.wait(30)))
    thread = serve_in_thread()
    thread.join(10)
    assert not thread.is_alive() and replaced["started"] == ["new-python"], "it leaves once the new one may take over"
    assert supervisor._take() is not None


def test_1803_a_run_the_new_install_may_not_operate_keeps_its_supervisor(env, monkeypatch):
    from office import self_update, supervisor
    approved_run(env)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    monkeypatch.setattr(self_update, "replaced_by", lambda python: sys.executable)
    answer = {"code": 0, "out": f"{NEW}\n"}
    monkeypatch.setattr(supervisor.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, answer["code"], answer["out"], ""))
    with db.transaction(con):
        con.execute("UPDATE runs SET office_version=?", (version.release_line(OLD),))
    assert supervisor._next_install([run_id]) == (sys.executable, NEW)
    answer["out"] = f"{MAJOR + 1}.0.0\n"
    assert supervisor._next_install([run_id]) is None, "a major version needs office upgrade: nobody else would wake the run"
    answer.update(code=1, out=f"{NEW}\n")
    assert supervisor._next_install([run_id]) is None, "an install that does not start is no successor"


def test_1803_only_an_install_that_an_update_replaced_is_ever_left(env):
    from office import self_update
    (old_root, old_office), (_, new_office) = _root("20260101-old"), _root("20260102-new")
    old_python = str(old_root / "tools" / "auto-office" / "bin" / "python")
    entry = env.tmp / "entry" / "office"
    assert self_update.replaced_by(old_python) is None, "no update recorded"
    self_update._swap(entry, new_office)
    self_update._record_current(entry, new_office, old_office)
    new_python = str(Path(os.path.realpath(new_office)).with_name("python"))
    assert self_update.replaced_by(old_python) == new_python
    shutil.rmtree(old_root)
    assert self_update.replaced_by(old_python) == new_python, "a deleted root still knows that it was replaced"
    assert self_update.replaced_by(new_python) is None
    assert self_update.replaced_by(sys.executable) is None, "a checkout or a test run is no replaced install"
    entry.write_text("#!/bin/sh\nexec something-else\n")
    assert self_update.replaced_by(old_python) is None, "the entry point was changed by hand since"
