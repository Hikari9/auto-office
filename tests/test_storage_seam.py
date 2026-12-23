"""The storage seam (#1716): one way into runs.db, storage.json, transaction scopes and the slow-wait log."""
from __future__ import annotations

import ast
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from office import cli, db, db_lock  # noqa: E402


class _Lazy:
    """A module imported when first used, so that over an older source these tests fail instead of not loading."""

    def __init__(self, name: str):
        self._name = name

    def __getattr__(self, attr):
        return getattr(importlib.import_module(self._name), attr)


storage, storage_rules = _Lazy("office.storage"), _Lazy("office.storage_rules")


@pytest.fixture(autouse=True)
def _homes(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("AUTO_OFFICE_RUNS_DB", raising=False)


# ------------------------------------------------------------------ contract: one way in

# Files that open a SQLite database which is not runs.db.
_OTHER_DATABASES = {"src/office/transcripts.py": "harness transcript databases",
                    "scripts/coverage_compare.py": "coverage data files"}
_CATALOG_SQL = re.compile(r"\bPRAGMA\s|sqlite_(temp_)?(master|schema)\b")


def _docstrings(tree: ast.AST) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, owners) and node.body and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)}


def _violations(source: str, *, may_connect: bool = False) -> list[str]:
    tree = ast.parse(source)
    modules, names = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.asname or "sqlite3" for a in node.names if a.name.split(".")[0] == "sqlite3")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "sqlite3":
            names.update(a.asname or a.name for a in node.names if a.name in ("connect", "Connection"))
    found, docs = [], _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and not may_connect:
            f = node.func
            direct = isinstance(f, ast.Name) and f.id in names
            dotted = (isinstance(f, ast.Attribute) and f.attr in ("connect", "Connection")
                      and ast.unparse(f.value).split(".")[0] in modules)
            if direct or dotted:
                found.append(f"line {node.lineno}: opens SQLite directly")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            if _CATALOG_SQL.search(node.value):
                found.append(f"line {node.lineno}: SQLite catalog SQL")
    return found


def test_only_the_storage_package_opens_runs_db_or_reads_the_sqlite_catalog():
    package = ROOT / "src" / "office" / "storage"
    files = [p for base in ("src/office", "scripts") for p in sorted((ROOT / base).rglob("*.py"))
             if package not in p.parents]
    assert len(files) > 100  # the scan found the tree
    bad = [f"{rel} {v}" for p in files for rel in [p.relative_to(ROOT).as_posix()]
           for v in _violations(p.read_text(encoding="utf-8"), may_connect=rel in _OTHER_DATABASES)]
    assert not bad, "go through office.db:\n" + "\n".join(bad)


@pytest.mark.parametrize("source", [
    "import sqlite3\nsqlite3.connect('runs.db')",
    "import sqlite3 as s\ns.connect('runs.db')",
    "from sqlite3 import connect\nconnect('runs.db')",
    "from sqlite3 import dbapi2\nimport sqlite3.dbapi2\nsqlite3.dbapi2.connect('runs.db')",
    "con.execute('PRAGMA table_info(runs)')",
    "con.execute(f'PRAGMA table_info({t})')",
    "con.execute(\"SELECT 1 FROM sqlite_master WHERE type='table'\")",
    "con.execute('SELECT name FROM sqlite_schema')",
])
def test_the_contract_scan_catches(source):
    assert _violations(source)


def test_the_contract_scan_ignores_prose_and_other_connects():
    assert not _violations('"""PRAGMA data_version moves."""\nimport db\ndb.connect()  # pragma: no cover')
    assert not _violations("import sqlite3\ndef f(c: sqlite3.Connection) -> sqlite3.Connection:\n    return c")


# ------------------------------------------------------------------ storage.json


def _config(db_path: Path, text: str) -> Path:
    path = db_path.parent / "storage.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _openers(path: Path):
    return [lambda: db.connect(path), lambda: db.connect_readonly(path), lambda: db.connect_plain(path),
            lambda: db_lock.probe(path), lambda: db.backup(path, path.with_name("copy.db"))]


def test_no_storage_json_means_sqlite(tmp_path):
    assert storage.active(tmp_path / "runs.db").name == "sqlite"
    assert db.describe(db.connect(tmp_path / "runs.db")) == "wal"


def test_storage_json_naming_sqlite_is_accepted(tmp_path):
    _config(tmp_path / "runs.db", '{"backend": "sqlite"}')
    assert db.table_names(db.connect(tmp_path / "runs.db")) >= {"runs", "outbox"}


@pytest.mark.parametrize("text,why", [
    ('{"backend": "postgres"}', "does not have"),
    ('{"backend": "mysql"}', "does not have"),
    ("{}", "does not have"),
    ('["sqlite"]', "not a JSON object"),
    ('{"backend": ', "not valid JSON"),
    ("", "not valid JSON"),
])
def test_an_unusable_storage_json_stops_every_open_without_creating_a_database(tmp_path, text, why):
    path = tmp_path / "home" / "runs.db"
    _config(path, text)
    for opener in _openers(path):
        with pytest.raises(storage.StorageError, match=why):
            opener()
    assert not path.exists()


def test_a_storage_json_that_cannot_be_read_stops(tmp_path):
    (tmp_path / "storage.json").mkdir()
    with pytest.raises(storage.StorageError, match="cannot be read"):
        db.connect(tmp_path / "runs.db")
    assert not (tmp_path / "runs.db").exists()


def test_a_dangling_storage_json_link_is_not_a_missing_file(tmp_path):
    (tmp_path / "storage.json").symlink_to(tmp_path / "gone.json")
    with pytest.raises(storage.StorageError, match="does not exist"):
        db.connect(tmp_path / "runs.db")


def test_storage_json_is_read_beside_the_resolved_database(tmp_path):
    real, linked = tmp_path / "real", tmp_path / "linked"
    real.mkdir()
    linked.mkdir()
    db.connect(real / "runs.db").close()
    (linked / "runs.db").symlink_to(real / "runs.db")
    _config(linked / "runs.db", '{"backend": "nope"}')  # beside the link: not consulted
    db.connect(linked / "runs.db").close()
    _config(real / "runs.db", '{"backend": "nope"}')
    with pytest.raises(storage.StorageError):
        db.connect(linked / "runs.db")


def test_the_cli_reports_an_unusable_storage_json_as_a_refusal(tmp_path, monkeypatch, capsys):
    _config(tmp_path / "data" / "runs.db", '{"backend": "nope"}')
    assert cli.main(["list"]) == 4
    out = capsys.readouterr().out
    assert "blocked: storage-config" in out and "does not fall back to SQLite" in out
    assert not (tmp_path / "data" / "runs.db").exists()


def test_doctor_names_an_unusable_storage_json(tmp_path):
    from office import doctor
    from office.storage import hooks
    from office.result import Result
    _config(tmp_path / "data" / "runs.db", "not json")
    res = Result()
    assert hooks.doctor(res) == (1, False)
    assert any("not valid JSON" in line for line in res.lines)
    report = doctor.doctor()
    assert report.exit_code == 1 and any("database checks skipped" in line for line in report.lines)
    assert not (tmp_path / "data" / "runs.db").exists()


@pytest.mark.parametrize("argv", [["db", "status"], ["db", "query", "--sql", "SELECT 1", "--json"]])
def test_office_db_reaches_the_storage_hook_with_its_arguments(argv, monkeypatch):
    from office.storage import hooks
    seen = []
    monkeypatch.setattr(hooks, "db_command", lambda args, as_json: seen.append(args) or 7)
    assert cli.main(argv) == 7
    assert seen == [argv[1:]]


def test_office_db_says_it_has_no_commands_yet(capsys):
    assert cli.main(["db", "status"]) == 1
    assert "db-unavailable" in capsys.readouterr().out


# ------------------------------------------------------------------ transaction scope and catalog


@pytest.mark.parametrize("opener", [db.transaction, lambda con, *a, **k: db.try_transaction(con, 1.0, *a, **k)])
def test_scoped_transactions_commit_nest_and_roll_back_as_unscoped_ones_do(tmp_path, opener):
    con = db.connect(tmp_path / "runs.db")
    other = db.connect(tmp_path / "runs.db", busy_timeout=0)
    insert = "INSERT INTO schema_meta(key, value) VALUES(?, 'x')"
    with opener(con, "run-a", rules=(storage_rules.QUEUE,)):
        con.execute(insert, ("kept",))
        with pytest.raises(db.LockBusy), db.transaction(other, "run-b"):  # SQLite ignores the scope: one writer
            pass
        with opener(con, "run-b"):
            con.execute(insert, ("nested",))
    assert not con.in_transaction
    with pytest.raises(KeyError), opener(con, "run-a"):
        con.execute(insert, ("lost",))
        raise KeyError("boom")
    keys = {r["key"] for r in other.execute("SELECT key FROM schema_meta")}
    assert {"kept", "nested"} <= keys and "lost" not in keys


def test_the_rules_are_ordered_and_unknown_names_are_refused():
    assert storage_rules.ordered(["queue", "route-cooldowns", "queue"]) == ("route-cooldowns", "queue")
    assert len(storage_rules.ORDER) == len(set(storage_rules.ORDER)) == 12
    with pytest.raises(ValueError, match="nope"):
        storage_rules.ordered(["nope"])


def test_catalog_helpers(tmp_path):
    con = db.connect(tmp_path / "runs.db")
    assert "office_version" in db.column_names(con, "runs")
    assert db.column_names(con, "no_such_table") == set()
    assert "runs_repo" in db.index_names(con) and "runs_repo" in db.index_names(con, "runs")
    assert "runs_repo" not in db.index_names(con, "findings")
    assert db.integrity_check(con) == ["ok"]


def test_a_readonly_connection_cannot_write_or_create(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        db.connect_readonly(tmp_path / "runs.db")
    assert not (tmp_path / "runs.db").exists()
    db.connect(tmp_path / "runs.db").close()
    ro = db.connect_readonly(tmp_path / "runs.db")
    with pytest.raises(sqlite3.OperationalError, match="readonly|read-only|query_only"):
        ro.execute("DELETE FROM runs")


def test_a_backup_is_a_copy_with_the_same_tables(tmp_path):
    con = db.connect(tmp_path / "runs.db")
    db.backup(tmp_path / "runs.db", tmp_path / "copy.db")
    assert db.table_names(db.connect_readonly(tmp_path / "copy.db")) == db.table_names(con)


# ------------------------------------------------------------------ slow lock waits


def _waits() -> list[dict]:
    path = db_lock.waits_path()
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _hold(path: Path, seconds: float) -> threading.Thread:
    held = threading.Event()

    def run():
        con = db.connect(path)
        with db.transaction(con):
            held.set()
            time.sleep(seconds)
        con.close()

    thread = threading.Thread(target=run)
    thread.start()
    assert held.wait(10)
    return thread


def _runs(con, *phases):
    with db.transaction(con):
        for i, phase in enumerate(phases):
            con.execute("INSERT INTO runs(id, phase) VALUES(?, ?)", (f"r{i}", phase))


def test_a_wait_over_one_second_is_recorded_with_the_command_and_active_runs(tmp_path, monkeypatch):
    path = tmp_path / "runs.db"
    con = db.connect(path)
    _runs(con, "executing", "planning", "closed", "abandoned", None)
    monkeypatch.setattr(sys, "argv", ["office", "status"])
    thread = _hold(path, 1.3)
    with db.transaction(con):
        pass
    thread.join()
    [wait] = _waits()
    assert wait["waited_seconds"] > 1 and wait["command"] == "office status"
    assert wait["active_runs"] == 2 and wait["gave_up"] is False


def test_a_command_that_gives_up_after_a_second_is_recorded(tmp_path):
    path = tmp_path / "runs.db"
    db.connect(path).close()
    thread = _hold(path, 2.0)
    con = db.connect(path, busy_timeout=1.2)
    with pytest.raises(db.LockBusy), db.transaction(con):
        pass
    thread.join()
    [wait] = _waits()
    assert wait["gave_up"] is True and wait["waited_seconds"] > 1


def test_a_short_wait_is_not_recorded(tmp_path):
    path = tmp_path / "runs.db"
    con = db.connect(path)
    thread = _hold(path, 0.2)
    with db.transaction(con):
        pass
    thread.join()
    assert _waits() == []


def test_the_record_is_written_after_the_lock_is_released(tmp_path, monkeypatch):
    path = tmp_path / "runs.db"
    con = db.connect(path)
    monkeypatch.setattr(db_lock, "SLOW_WAIT", -1.0)
    states = []
    monkeypatch.setattr(db_lock, "note_wait", lambda *a, **k: states.append(db_lock.probe(path)))
    with db.transaction(con):
        pass
    assert states == ["free"]


@pytest.mark.parametrize("broken", ["record", "count"])
def test_a_failing_record_never_fails_the_command(tmp_path, monkeypatch, broken):
    con = db.connect(tmp_path / "runs.db")
    monkeypatch.setattr(db_lock, "SLOW_WAIT", -1.0)
    if broken == "record":
        db_lock.waits_path().mkdir(parents=True)  # a directory where the file goes
    else:
        def refuse(*a, **k):
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(db, "connect_readonly", refuse)
    with db.transaction(con):
        con.execute("INSERT INTO schema_meta(key, value) VALUES('k', 'v')")
    assert con.execute("SELECT value FROM schema_meta WHERE key='k'").fetchone()[0] == "v"
    if broken == "count":
        assert _waits()[-1]["active_runs"] is None


def test_the_wait_log_stays_small_and_keeps_the_newest(monkeypatch):
    monkeypatch.setattr(db_lock, "WAITS_LIMIT", 2000)
    for i in range(100):
        db_lock.note_wait(None, float(i), active_runs=1, gave_up=False)
        assert db_lock.waits_path().stat().st_size <= 2000
    waits = [w["waited_seconds"] for w in _waits()]
    assert waits[-1] == 99.0 and waits == sorted(waits) and len(waits) > 3
    assert not list(db_lock.waits_path().parent.glob("*.tmp"))


# ------------------------------------------------------------------ the backend interface and its callers


def test_every_backend_method_the_callers_use_is_declared_on_the_interface():
    base = importlib.import_module("office.storage.base")
    used = set()
    for name in ("db.py", "db_lock.py"):
        for node in ast.walk(ast.parse((ROOT / "src" / "office" / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute):
                owner = ast.unparse(node.value)
                if owner == "backend" or owner.startswith(("storage.active(", "storage.backend_of(")):
                    used.add(node.attr)
    assert "lock_state" in used and len(used) > 8
    assert used <= set(dir(base.Backend)), f"undeclared: {sorted(used - set(dir(base.Backend)))}"


def test_a_drift_check_reads_each_table_once(tmp_path):
    con = db.connect(tmp_path / "runs.db")
    seen: list[str] = []
    con.set_trace_callback(seen.append)
    assert not storage.backend_of(con).drifted(con)
    con.set_trace_callback(None)
    reads = [s for s in seen if "table_info" in s]
    assert len(reads) == len(set(reads)) == len(db.SHARED_COLUMNS)


def test_a_refused_trim_leaves_no_temporary_file(monkeypatch):
    monkeypatch.setattr(db_lock, "WAITS_LIMIT", 200)

    def refuse(*a, **k):
        raise PermissionError("in use")
    monkeypatch.setattr(os, "replace", refuse)
    for i in range(10):
        db_lock.note_wait(None, float(i), active_runs=1, gave_up=False)
    assert db_lock.waits_path().exists()
    assert not list(db_lock.waits_path().parent.glob("*.tmp"))


def test_a_running_web_service_reports_an_unusable_storage_json(tmp_path):
    from office.web.service import Service
    path = tmp_path / "data" / "runs.db"
    db.connect(path).close()
    service = Service(path, tmp_path / "state", host_probe=lambda: {}, config=lambda: {}).start()
    try:
        service.observer.close()  # as after an earlier read error: the next poll opens the database again
        _config(path, "not json")
        service.poll()
        assert service.last_error and "StorageError" in service.last_error[1]
    finally:
        service.close()


# ------------------------------------------------------------------ the report scripts


@pytest.mark.parametrize("script", ["review_no_verdict_rate.py", "routing_evidence_report.py"])
def test_a_report_script_beats_an_older_installed_office_and_names_a_bad_storage_json(tmp_path, script):
    stale = tmp_path / "stale" / "office"
    stale.mkdir(parents=True)
    (stale / "__init__.py").write_text("")
    (stale / "db.py").write_text("")  # an older release: no connect_readonly
    (stale / "route_learning.py").write_text("")
    path = tmp_path / "data" / "runs.db"
    db.connect(path).close()

    def run():
        return subprocess.run([sys.executable, str(ROOT / "scripts" / script), "--db", str(path)],
                              env={**os.environ, "PYTHONPATH": str(stale.parent)}, capture_output=True,
                              text=True, timeout=120)
    proc = run()
    assert proc.returncode == 0, proc.stderr
    _config(path, "not json")
    proc = run()
    assert proc.returncode == 2 and "is not valid JSON" in proc.stderr, proc.stderr


# ------------------------------------------------------------------ a machine where office is a uv tool

_REPORTS = ("review_no_verdict_rate.py", "routing_evidence_report.py", "issue809_rollout_report.py")


def _without_checkout(tmp_path: Path, script: str) -> Path:
    """The script as plugin-dist ships it: beside its helper, with no src/ next to it."""
    folder = tmp_path / "dist" / "scripts"
    folder.mkdir(parents=True, exist_ok=True)
    for name in (script, "_office_python.py"):
        source = ROOT / "scripts" / name
        if source.exists():
            (folder / name).write_bytes(source.read_bytes())
    return folder / script


def _command(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_isolated(script: Path, db_path: Path, bin_dir: Path):
    flag = "--runs-db" if script.name.startswith("issue809") else "--db"
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OFFICE_SCRIPT_RERUN")}
    # -S: no site-packages, as for a system python3 beside a uv tool install
    return subprocess.run([sys.executable, "-S", str(script), flag, str(db_path)],
                          env={**env, "PATH": str(bin_dir)}, capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(sys.platform == "win32", reason="a shebang office command")
@pytest.mark.parametrize("script", _REPORTS)
def test_a_report_script_reruns_under_the_interpreter_of_the_office_command(tmp_path, script):
    path = tmp_path / "data" / "runs.db"
    db.connect(path).close()
    bin_dir = tmp_path / "bin"
    _command(bin_dir / "office", f"#!{sys.executable}\n")
    proc = _run_isolated(_without_checkout(tmp_path, script), path, bin_dir)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip()


@pytest.mark.skipif(sys.platform == "win32", reason="a shebang office command")
@pytest.mark.parametrize("office", [None, "stuck"])
def test_a_report_script_with_no_usable_office_says_so_once(tmp_path, office):
    path = tmp_path / "data" / "runs.db"
    db.connect(path).close()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if office:  # an interpreter that cannot import office either: one rerun, no loop
        python = _command(bin_dir / "python-stuck", f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
        _command(bin_dir / "office", f"#!{python}\n")
    proc = _run_isolated(_without_checkout(tmp_path, "review_no_verdict_rate.py"), path, bin_dir)
    assert proc.returncode == 2
    assert proc.stderr.count("cannot import Auto Office") == 1 and "Traceback" not in proc.stderr, proc.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="shebang and launcher office commands")
def test_the_interpreter_behind_every_kind_of_office_command_is_found(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    finder = importlib.import_module("_office_python")
    python = _command(tmp_path / "tool env" / "bin" / "python", "#!/bin/sh\n")
    plain = _command(tmp_path / "plain" / "office", f"#!{sys.executable}\nimport sys\n")
    spaced = _command(tmp_path / "tool env" / "bin" / "office",
                      f"#!/bin/sh\n'''exec' \"{python}\" \"$0\" \"$@\"\n' '''\n")
    launcher = _command(tmp_path / "launcher" / "office",
                        f'#!/bin/sh\n# auto-office launcher\n# target: {plain}\nexec {plain} "$@"\n')
    link = tmp_path / "link" / "office"
    link.parent.mkdir()
    link.symlink_to(spaced)
    for command, expected in ((plain, sys.executable), (spaced, str(python)), (launcher, sys.executable),
                              (link, str(python))):
        monkeypatch.setenv("PATH", str(command.parent))
        assert finder.office_python() == expected, command
    _command(tmp_path / "other" / "office", "#!/bin/bash\necho no\n")
    monkeypatch.setenv("PATH", str(tmp_path / "other"))
    assert finder.office_python() is None


def test_the_five_modules_still_find_their_tables_columns_and_indexes(tmp_path):
    from office import cooldowns, economics, inspect_cmd, route_learning, route_override
    con = db.connect(tmp_path / "runs.db")
    assert cooldowns._has_marks(con) is ("route_cooldown_resets" in db.table_names(con))
    assert economics.has_table(con) is False
    economics.ensure_schema(con)
    assert economics.has_table(con) is True
    assert "NULL AS" not in inspect_cmd._optional_cols(con)
    route_override.ensure_schema(con)
    route_override.ensure_schema(con)  # the later columns are seen, so none is added twice
    assert route_learning._table(con, "runs") and not route_learning._has_table(con, "nope")
    assert "harness" in route_learning._cols(con, "dispatches")
    route_learning.ensure_schema(con)
    route_learning.ensure_audit_indexes(con)
    assert route_learning.audit_indexes_missing(con) is False
