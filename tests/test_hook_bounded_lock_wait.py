"""The prompt.submit hook bounds every lock wait (issue #1486).

A long runs.db write transaction elsewhere used to stall every prompt hook for the full 30 s SQLite busy
timeout, past Claude Code's 20 s hook timeout. The hook now spends one small budget across runs.db and the
root-wake flocks, exits 0 when it runs out, and records what it could not write as a pending marker that the
next hook, Stop hook or supervisor tick applies, so no wake invalidation or unread-event advance is lost.
"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from office import db, discovery, hooks, paths, root_wake  # noqa: E402
from office.util import sha256_obj  # noqa: E402
from office import version  # noqa: E402

RUN = "run-1486"
KEY = "claude:4242:sat-dec-05"
SESSION = "native-session-1486"
BUDGET = 1.0  # shortened from the production 3 s so the suite stays fast
SLACK = 5.0  # jitter on a loaded host allowed on top of the budget; still well below the 20 s hook timeout

_HOLD_DB = """
import sqlite3, sys
con = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=30)
con.execute("BEGIN IMMEDIATE")
print("held", flush=True)
sys.stdin.read()
"""
# Held the way root_wake takes it: portable.lock_exclusive is flock on POSIX and a byte-range lock on Windows.
_HOLD_FLOCK = f"""
import os, sys
sys.path.insert(0, {str(ROOT / "src")!r})
from office import portable
os.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)
fh = open(sys.argv[1], "a+")
portable.lock_exclusive(fh)
print("held", flush=True)
sys.stdin.read()
"""


class _Holder:
    """Another process holding a lock until released."""

    def __init__(self, code: str, target: Path):
        self.proc = subprocess.Popen([sys.executable, "-c", code, str(target)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True)
        assert self.proc.stdout.readline().strip() == "held"

    def release(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            self.proc.wait(timeout=30)


@pytest.fixture
def world(tmp_path, monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith(("OFFICE_", "HERDR_", "AUTO_OFFICE_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(tmp_path / "runs.db"))
    repo = tmp_path / "repo"
    (repo / ".office" / "sessions").mkdir(parents=True)
    (repo / ".office" / "sessions" / f"claude-{SESSION}.json").write_text(json.dumps({"run_id": RUN}))
    monkeypatch.setattr(hooks, "_primary_checkout", lambda cwd: repo)
    monkeypatch.setattr(hooks, "_active_runs", lambda primary: [(RUN, "executing")])
    monkeypatch.setattr(hooks, "_disabled", lambda primary: False)
    monkeypatch.setattr(hooks, "_read_stdin", lambda: {"session_id": SESSION, "cwd": str(repo)})
    monkeypatch.setattr(hooks, "PROMPT_HOOK_BUDGET_SECONDS", BUDGET)
    monkeypatch.setattr(discovery, "process_key", lambda: KEY)
    monkeypatch.setattr(root_wake, "_watchdog_loop", lambda _rid: None)
    hooks.proc_index_add(repo, KEY, RUN)  # `office resume` armed the wake: the root is in the stat-only proc index
    con = db.connect()
    with db.transaction(con):
        con.execute("INSERT INTO runs(id, phase, office_version) VALUES(?, 'executing', ?)", (RUN, version.current()))
        con.execute("INSERT INTO session_bindings(harness, session_id, run_id, bound_at, bound_by) "
                    "VALUES('proc', ?, ?, 't', 'test')", (KEY, RUN))
        con.execute("INSERT INTO root_wake_bindings(run_id, harness, session_id, pane_id, agent_name, enabled, "
                    "generation, registered_at, last_event_seq) VALUES(?, 'proc', ?, '', ?, 1, 1, 't', 0)",
                    (RUN, KEY, SESSION))
        con.execute("INSERT INTO root_wake_intents(run_id, event_seq, kind, state, token, lease_until, created_at) "
                    "VALUES(?, 1, 'wake', 'claimed', 'tok', 'later', 't')", (RUN,))
        for n in (1, 2):
            con.execute("INSERT INTO events(run_id, kind, audience, summary, office_version, created_at) "
                        "VALUES(?, 'task.blocked', 'orchestrator', ?, ?, 't')", (RUN, f"event {n}", version.current()))
    yield con
    con.close()


def _generation(con) -> int:
    return con.execute("SELECT generation FROM root_wake_bindings WHERE run_id=?", (RUN,)).fetchone()[0]


def _intent_state(con) -> str:
    return con.execute("SELECT state FROM root_wake_intents WHERE run_id=?", (RUN,)).fetchone()[0]


def _cursor(con) -> int:
    row = con.execute("SELECT last_seq FROM cursors WHERE run_id=? AND consumer='orchestrator'", (RUN,)).fetchone()
    return row[0] if row else 0


def _markers(kind: str) -> list[Path]:
    return sorted(root_wake._pending_dir().glob(f"{kind}.{RUN}.*.json"))


def _timed_hook() -> tuple[int, float]:
    """Run the hook on a thread so a hook that waits without a bound fails the test instead of hanging it."""
    out: list[int] = []
    thread = threading.Thread(target=lambda: out.append(hooks.main(["prompt.submit", "--harness", "claude"])),
                              daemon=True)
    start = time.monotonic()
    thread.start()
    thread.join(BUDGET + SLACK)
    elapsed = time.monotonic() - start
    if thread.is_alive():  # the caller releases the lock in its finally, which lets the thread end
        return -1, elapsed
    return out[0], elapsed


def _flock_path(which: str) -> Path:
    if which == "proc":
        return paths.state_home() / "root-wake-locks" / f"{sha256_obj(('proc', KEY))[:32]}.lock"
    return paths.run_dir(RUN) / "root-wake.deliver.lock"


def test_connect_takes_a_busy_timeout_and_other_callers_keep_thirty_seconds(world, tmp_path):
    assert db.connect().execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    bounded = db.connect(busy_timeout=0.5)  # waits in db.transaction, not in SQLite's coarse busy handler
    assert bounded.execute("PRAGMA busy_timeout").fetchone()[0] == 0
    assert bounded.lock_deadline is not None and db.connect().lock_deadline is None


def test_transaction_on_a_budgeted_connection_gives_up_while_another_process_holds_the_write_lock(world):
    holder = _Holder(_HOLD_DB, paths.runs_db())
    try:
        con = db.connect(busy_timeout=0.4)
        start = time.monotonic()
        with pytest.raises(db.sqlite3.OperationalError):
            with db.transaction(con):
                pytest.fail("the write lock was held elsewhere")
        assert time.monotonic() - start < 0.4 + SLACK
    finally:
        holder.release()


def test_hook_returns_within_budget_while_another_process_holds_the_runs_db_write_lock(world, capsys):
    holder = _Holder(_HOLD_DB, paths.runs_db())
    try:
        rc, elapsed = _timed_hook()
    finally:
        holder.release()
    assert rc == 0
    assert elapsed < BUDGET + SLACK
    assert "office: event 2" in capsys.readouterr().out  # reads still work under the writer's lock
    assert _cursor(world) == 0
    assert len(_markers("cursor")) == 1 and len(_markers("invalidate")) == 1


@pytest.mark.parametrize("which", ["proc", "delivery"])
def test_hook_returns_within_budget_while_another_process_holds_a_root_wake_flock(world, which):
    holder = _Holder(_HOLD_FLOCK, _flock_path(which))
    try:
        rc, elapsed = _timed_hook()
    finally:
        holder.release()
    assert rc == 0
    assert elapsed < BUDGET + SLACK
    assert _generation(world) == 1 and _intent_state(world) == "claimed"  # nothing was written
    assert len(_markers("invalidate")) == 1
    assert _cursor(world) == 2  # the cursor does not need the flocks, so it was advanced in time


def test_deferred_invalidation_is_applied_by_the_next_hook(world, capsys):
    holder = _Holder(_HOLD_FLOCK, _flock_path("delivery"))
    try:
        assert _timed_hook()[0] == 0
    finally:
        holder.release()
    capsys.readouterr()
    assert _generation(world) == 1
    assert _timed_hook()[0] == 0
    assert _generation(world) == 3  # the deferred invalidation, then this prompt's own
    assert _intent_state(world) == "pending"
    assert _markers("invalidate") == []


def test_deferred_cursor_advance_is_applied_by_the_next_hook_and_not_shown_twice(world, capsys):
    holder = _Holder(_HOLD_DB, paths.runs_db())
    try:
        assert _timed_hook()[0] == 0
    finally:
        holder.release()
    assert "event 2" in capsys.readouterr().out
    assert _cursor(world) == 0
    assert _timed_hook()[0] == 0
    assert _cursor(world) == 2
    assert _markers("cursor") == []
    assert capsys.readouterr().out == ""  # the second prompt does not repeat the events


def test_stop_hook_applies_a_deferred_invalidation_before_it_registers(world, monkeypatch):
    monkeypatch.setattr(root_wake, "_native_poll", lambda *a: "no-action")
    root_wake._defer("invalidate", RUN, key=KEY, session_id=SESSION)
    assert root_wake.native_stop_hook({"session_id": SESSION, "cwd": str(Path.cwd())}, timeout=0.05,
                                      poll_seconds=0.01) == 0
    assert _markers("invalidate") == []
    assert _generation(world) == 2
    assert _intent_state(world) == "pending"


def test_a_marker_is_kept_when_its_write_times_out_and_applied_by_the_supervisor_tick(world, monkeypatch):
    root_wake.defer_cursor(RUN, "orchestrator", 2)
    holder = _Holder(_HOLD_DB, paths.runs_db())
    try:
        con = db.connect(busy_timeout=0.3)
        with pytest.raises(db.sqlite3.OperationalError):
            root_wake.apply_pending(con, RUN)
        con.close()
    finally:
        holder.release()
    assert len(_markers("cursor")) == 1 and _cursor(world) == 0
    monkeypatch.setattr(root_wake, "poll", lambda con, run: None)
    monkeypatch.setattr(root_wake, "_recover_reinstall", lambda con, run: None)
    from office import board_card
    monkeypatch.setattr(board_card, "sweep", lambda con, run: None)
    assert root_wake._supervise_tick(RUN) is True
    assert _cursor(world) == 2 and _markers("cursor") == []


def test_cursor_marker_never_moves_the_cursor_backwards(world):
    with db.transaction(world):
        world.execute("INSERT INTO cursors(run_id, consumer, last_seq, updated_at) VALUES(?, 'orchestrator', 5, 't')", (RUN,))
    root_wake.defer_cursor(RUN, "orchestrator", 2)
    assert root_wake.apply_pending(world, RUN) == 1
    assert _cursor(world) == 5


def test_without_a_deadline_prompt_started_still_waits_for_the_lock(world):
    holder = _Holder(_HOLD_FLOCK, _flock_path("proc"))
    done = threading.Event()
    thread = threading.Thread(target=lambda: (root_wake.native_prompt_started({"session_id": SESSION}), done.set()),
                              daemon=True)
    thread.start()
    try:
        assert not done.wait(0.6)  # blocked, as every non-hook caller always was
    finally:
        holder.release()
    assert done.wait(10)
    assert _generation(world) == 2


@pytest.mark.parametrize("exc", [root_wake.LockTimeout("busy"), __import__("sqlite3").OperationalError("database is locked")],
                         ids=["lock-timeout", "locked-runs-db"])
def test_supervisor_tick_postpones_markers_when_apply_pending_cannot_get_a_lock(world, monkeypatch, exc):
    """The tick's connection is unbudgeted, so a runs.db held long enough raises OperationalError after the
    backoff tries. Like the Stop watcher's quiet apply, the tick postpones the markers instead of failing (#1486 F2)."""
    polled = []

    def locked(*_a, **_k):
        raise exc

    monkeypatch.setattr(root_wake, "apply_pending", locked)
    monkeypatch.setattr(root_wake, "poll", lambda con, run: polled.append(run["id"]))
    monkeypatch.setattr(root_wake, "_recover_reinstall", lambda con, run: None)
    from office import board_card
    monkeypatch.setattr(board_card, "sweep", lambda con, run: None)

    assert root_wake._supervise_tick(RUN) is True
    assert polled == [RUN]  # the rest of the tick still ran


def test_prompt_hook_budget_sits_below_the_hook_timeout_with_a_startup_margin():
    import importlib
    real = importlib.reload(hooks)  # the module's own constants, not this file's shortened budget
    try:
        assert real.PROMPT_HOOK_STARTUP_MARGIN_S > 0
        assert real.PROMPT_HOOK_WALL_CLOCK_SECONDS + real.PROMPT_HOOK_STARTUP_MARGIN_S <= real.PROMPT_HOOK_TIMEOUT_S
        assert real.PROMPT_HOOK_BUDGET_SECONDS < real.PROMPT_HOOK_WALL_CLOCK_SECONDS < real.PROMPT_HOOK_TIMEOUT_S
    finally:
        importlib.reload(hooks)
    from office import install
    assert install.PROMPT_HOOK_TIMEOUT_S == real.PROMPT_HOOK_TIMEOUT_S == 5
    assert "timeout is 20" not in Path(hooks.__file__).read_text()


def test_the_wall_clock_cap_exits_zero_when_a_call_on_the_hook_path_hangs(world, monkeypatch, capsys):
    release = threading.Event()
    monkeypatch.setattr(hooks, "PROMPT_HOOK_WALL_CLOCK_SECONDS", 0.5)

    def hang(payload, **kw):
        release.wait(30)  # a call that does not return inside the cap
        hooks._say("claude", "prompt.submit", "late output of an abandoned worker")

    monkeypatch.setattr(root_wake, "native_prompt_started", hang)
    start = time.monotonic()
    try:
        assert hooks.main(["prompt.submit", "--harness", "claude"]) == 0
        elapsed = time.monotonic() - start
        assert _generation(world) == 1  # the hung call had written nothing when the cap answered
    finally:
        release.set()
    assert 0.5 <= elapsed < 0.5 + SLACK
    time.sleep(0.3)  # the abandoned worker finishes now; the cap already answered
    assert "late output" not in capsys.readouterr().out


def test_the_wall_clock_cap_also_covers_reading_a_stdin_that_never_closes(world, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(hooks, "PROMPT_HOOK_WALL_CLOCK_SECONDS", 0.4)
    monkeypatch.setattr(hooks, "_read_stdin", lambda: release.wait(30) and {})
    start = time.monotonic()
    try:
        assert hooks.main(["prompt.submit", "--harness", "claude"]) == 0
    finally:
        release.set()
    assert time.monotonic() - start < 0.4 + SLACK
