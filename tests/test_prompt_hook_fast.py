"""The prompt.submit hook is stat-only for an unmanaged pane, and a native root's proc index stays honest.

`office install` gives the prompt hook a 5 s timeout; the hook itself bounds its lock waits and wall clock below it
(tests/test_hook_bounded_lock_wait.py). Here: a pane Office does not manage never opens runs.db, the `.office/proc`
index that tells it apart is written on bind and healed on unbind, and a stale index never overrides runs.db.
"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from office import db, discovery, hooks, install, paths, root_wake, version  # noqa: E402

RUN = "run-prompt-fast"
KEY = "claude:4242:sat-dec-05"
OTHER_KEY = "claude:9999:sat-dec-05"
SESSION = "native-session-fast"


@pytest.fixture
def world(tmp_path, monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith(("OFFICE_", "HERDR_", "AUTO_OFFICE_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(tmp_path / "runs.db"))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".office" / "active").mkdir(parents=True)
    (repo / ".office" / "active" / RUN).write_text("executing\t\n")  # an active run in this checkout
    monkeypatch.setattr(hooks, "_read_stdin", lambda: {"session_id": SESSION, "cwd": str(repo)})
    monkeypatch.setattr(discovery, "process_key", lambda: KEY)
    monkeypatch.setattr(root_wake, "_watchdog_loop", lambda _rid: None)
    monkeypatch.setattr(root_wake, "_native_hook_installed", lambda: True)
    monkeypatch.setattr(root_wake, "_authoritative_action_signature", lambda con, run: "sig")
    return repo


def _seed(repo: Path, *, bound: bool = True):
    """The run, its proc session binding and its native root wake binding, as `office resume` leaves them."""
    con = db.connect()
    with db.transaction(con):
        con.execute("INSERT INTO runs(id, phase, office_version, git_common_dir) VALUES(?, 'executing', ?, ?)",
                    (RUN, version.current(), str(repo / ".git")))
        con.execute("INSERT INTO session_bindings(harness, session_id, run_id, bound_at, bound_by) "
                    "VALUES('proc', ?, ?, 't', 'test')", (KEY, RUN))
        con.execute("INSERT INTO root_wake_bindings(run_id, harness, session_id, pane_id, agent_name, enabled, "
                    "generation, registered_at, last_event_seq) VALUES(?, 'proc', ?, '', ?, 1, 1, 't', 0)",
                    (RUN, KEY, SESSION))
    return con


def _generation(con) -> int:
    return con.execute("SELECT generation FROM root_wake_bindings WHERE run_id=?", (RUN,)).fetchone()[0]


def _end_binding(con):
    with db.transaction(con):
        con.execute("UPDATE session_bindings SET ended_at='t' WHERE harness='proc' AND session_id=?", (KEY,))


def _hook(capsys) -> str:
    assert hooks.main(["prompt.submit", "--harness", "claude"]) == 0
    return capsys.readouterr().out


def _error_log() -> Path:
    return paths.state_home() / "hook-errors.jsonl"


def _no_db(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("an unmanaged pane opened runs.db")

    monkeypatch.setattr(db, "connect", refuse)
    return refuse


def test_unmanaged_pane_never_opens_runs_db(world, monkeypatch, capsys):
    _no_db(monkeypatch)
    monkeypatch.setattr(discovery, "process_key", lambda: pytest.fail("no index entry: no process lookup either"))
    assert _hook(capsys) == ""
    assert not _error_log().exists()  # fails open silently: nothing went wrong


def _no_run_projection_reads(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("an unmanaged pane read the run projections")

    monkeypatch.setattr(hooks, "_active_runs", refuse)


def test_unmanaged_pane_never_reads_the_run_projections(world, monkeypatch, capsys):
    _no_run_projection_reads(monkeypatch)
    assert _hook(capsys) == ""
    assert not _error_log().exists()


def test_unmanaged_pane_beside_a_managed_root_never_reads_the_run_projections(world, monkeypatch, capsys):
    hooks.proc_index_add(world, OTHER_KEY, RUN)
    _no_run_projection_reads(monkeypatch)
    assert _hook(capsys) == ""
    assert not _error_log().exists()


def test_unmanaged_pane_beside_a_managed_root_never_opens_runs_db(world, monkeypatch, capsys):
    hooks.proc_index_add(world, OTHER_KEY, RUN)  # another Claude process in this checkout is a managed root
    _no_db(monkeypatch)

    def refuse_root_wake(*_a, **_k):
        raise AssertionError("an unmanaged pane was sent on to root_wake")

    monkeypatch.setattr(root_wake, "native_prompt_started", refuse_root_wake)
    assert _hook(capsys) == ""
    assert not _error_log().exists()


def test_unmanaged_pane_beside_a_managed_root_imports_neither_root_wake_nor_db(world, tmp_path):
    hooks.proc_index_add(world, OTHER_KEY, RUN)
    script = (
        "import sys, json\n"
        "from office import discovery, hooks\n"
        f"discovery.process_key = lambda: {KEY!r}\n"
        f"hooks._read_stdin = lambda: {{'session_id': {SESSION!r}, 'cwd': {str(world)!r}}}\n"
        "rc = hooks.main(['prompt.submit', '--harness', 'claude'])\n"
        "print(json.dumps([rc, 'office.root_wake' in sys.modules, 'office.db' in sys.modules]))\n")
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.splitlines()[-1]) == [0, False, False], proc.stdout + proc.stderr


def test_unmanaged_pane_does_not_need_a_readable_runs_db(world, capsys):
    paths.runs_db().parent.mkdir(parents=True, exist_ok=True)
    paths.runs_db().write_bytes(b"not a database")
    assert _hook(capsys) == ""
    assert not _error_log().exists()


def test_binding_a_native_root_writes_the_index_and_the_next_prompt_uses_the_db_path(world, capsys):
    con = _seed(world)
    run = db.row_dict(con.execute("SELECT * FROM runs WHERE id=?", (RUN,)).fetchone())
    assert not hooks.proc_index_populated(world)
    root_wake._attach_native(con, run)  # what `office resume` runs when it arms the native wake
    assert hooks.proc_index_file(world, KEY).exists() and hooks.proc_index_populated(world)
    with db.transaction(con):  # the Stop watcher names the session when it registers
        con.execute("UPDATE root_wake_bindings SET agent_name=? WHERE run_id=?", (SESSION, RUN))
    before = _generation(con)
    assert _hook(capsys) == ""
    assert _generation(con) == before + 1  # the prompt invalidated the idle Stop watcher: runs.db was used


def test_a_prompt_after_the_binding_ended_drops_the_index_entry(world, capsys):
    con = _seed(world)
    hooks.proc_index_add(world, KEY, RUN)
    _end_binding(con)
    before = _generation(con)
    assert _hook(capsys) == ""
    assert _generation(con) == before  # runs.db decides: no live binding, nothing invalidated
    assert not hooks.proc_index_file(world, KEY).exists() and not hooks.proc_index_populated(world)
    assert not _error_log().exists()


def test_a_stale_index_entry_never_overrides_runs_db(world, capsys):
    con = _seed(world)
    hooks.proc_index_add(world, KEY, RUN)
    _end_binding(con)
    before = _generation(con)
    for _ in range(2):  # stays correct however often the stale entry is hit
        hooks.proc_index_add(world, KEY, RUN)
        assert _hook(capsys) == ""
    assert _generation(con) == before


def test_the_stop_watcher_restores_an_entry_an_older_runtime_never_wrote(world, monkeypatch):
    con = _seed(world)
    assert not hooks.proc_index_populated(world)
    monkeypatch.setattr(root_wake, "_native_poll", lambda *a: "no-action")
    assert root_wake.native_stop_hook({"session_id": SESSION, "cwd": str(world)}, timeout=0.05, poll_seconds=0.01) == 0
    assert hooks.proc_index_file(world, KEY).exists()
    con.close()


def test_a_managed_root_still_gets_its_invalidation_after_the_index_is_rebuilt(world, capsys):
    con = _seed(world)
    hooks.proc_index_add(world, KEY, RUN)
    before = _generation(con)
    assert _hook(capsys) == ""
    assert _generation(con) == before + 1


def test_adding_an_entry_prunes_entries_of_long_dead_processes(world):
    import os, time
    hooks.proc_index_add(world, OTHER_KEY, RUN)
    old = hooks.proc_index_file(world, OTHER_KEY)
    stamp = time.time() - hooks.PROC_INDEX_MAX_AGE_S - 60
    os.utime(old, (stamp, stamp))
    hooks.proc_index_add(world, KEY, RUN)
    assert hooks.proc_index_file(world, KEY).exists() and not old.exists()


def test_index_tmp_files_do_not_count_as_entries(world):
    directory = hooks._proc_index_dir(world)
    directory.mkdir(parents=True)
    (directory / "abc.123.tmp").write_text("partial")
    assert not hooks.proc_index_populated(world)


# ---- install: the prompt hook's timeout ----

@pytest.fixture
def claude_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setattr(install.frontdoor, "register_current", lambda: {"office_version": version.current()})
    monkeypatch.setattr(install, "office_command", lambda: "office")
    from office import gc_schedule, spotlight
    monkeypatch.setattr(gc_schedule, "ensure", lambda: "gc: skipped")
    monkeypatch.setattr(spotlight, "install_line", lambda: None)
    return home / ".claude" / "settings.json"


def _timeouts(settings: Path) -> dict[str, int]:
    data = json.loads(settings.read_text())
    return {event: hook["timeout"] for event, groups in data["hooks"].items() for g in groups for hook in g["hooks"]
            if install.MARKER in hook["command"]}


def test_install_writes_a_5s_timeout_for_the_prompt_hook_only(claude_home):
    assert install.install(only=["claude"], hooks=True).lines
    assert _timeouts(claude_home) == {"SessionStart": 20, "UserPromptSubmit": 5, "PreToolUse": 20, "Stop": 86400}
    assert install.PROMPT_HOOK_TIMEOUT_S == hooks.PROMPT_HOOK_TIMEOUT_S == 5


def test_install_repairs_an_existing_prompt_hook_with_timeout_20_to_5(claude_home):
    install.install(only=["claude"], hooks=True)
    data = json.loads(claude_home.read_text())
    for group in data["hooks"]["UserPromptSubmit"]:
        for hook in group["hooks"]:
            hook["timeout"] = 20  # an install from before the change
    claude_home.write_text(json.dumps(data))
    status = install.integration_status("claude")
    assert {i["id"]: i["state"] for i in status["items"]}["prompt.submit"] == "stale"
    res = install.install(only=["claude"], hooks=True)
    assert "claude: hooks installed" in "\n".join(res.lines)
    assert _timeouts(claude_home)["UserPromptSubmit"] == 5
    assert install.integration_status("claude")["state"] == "installed"
    assert "hooks already current" in "\n".join(install.install(only=["claude"], hooks=True).lines)


# ---- db: a budgeted connect does no write work ----

def test_a_budgeted_connect_skips_the_audit_index_build_and_the_migration(tmp_path):
    from office import route_learning
    path = tmp_path / "runs.db"
    con = db.connect(path)
    route_learning.ensure_schema(con)
    for ddl in route_learning.AUDIT_INDEXES:
        con.execute(ddl.replace("CREATE INDEX IF NOT EXISTS", "DROP INDEX IF EXISTS").split(" ON ")[0])
    with db.transaction(con):  # an older database: stamp below the current schema
        con.execute("UPDATE schema_meta SET value='1' WHERE key='office_schema'")
    assert route_learning.audit_indexes_missing(con)
    con.close()

    budgeted = db.connect(path, busy_timeout=1.0)
    assert route_learning.audit_indexes_missing(budgeted)  # not built
    assert db._schema_version(budgeted) == 1  # the migration's slow path did not run
    budgeted.close()

    full = db.connect(path)
    assert not route_learning.audit_indexes_missing(full)  # an unbudgeted connect builds them
    assert db._schema_version(full) == db.SCHEMA_VERSION
    full.close()
