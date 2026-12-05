"""office doctor --lock and the runs.db write-lock holder record (db_lock, db.transaction)."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from office import cli, db, db_lock, doctor  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="holds a write lock from a child process")

_HOLD = """
import sqlite3, sys
con = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=30)
con.execute("BEGIN IMMEDIATE")
print("held", flush=True)
sys.stdin.read()
"""


class _Holder:
    """Another process holding runs.db's write lock until release()."""

    def __init__(self, db_path: Path):
        self.proc = subprocess.Popen([sys.executable, "-c", _HOLD, str(db_path)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True)
        assert self.proc.stdout.readline().strip() == "held"

    def release(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=30)


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _write_record(db_path: Path, pid: int, started_at: float, argv: str = "holder") -> None:
    record = db_lock.record_path(db_path)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"pid": pid, "argv": argv, "started_at": started_at}), encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An isolated state home and runs.db. Returns the database path (not yet created)."""
    db_path = tmp_path / "data" / "runs.db"
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(db_path))
    return db_path


def test_a_transaction_records_its_holder_and_removes_the_record_on_commit(home):
    con = db.connect(home)
    record = db_lock.record_path(home)
    with db.transaction(con):
        seen = json.loads(record.read_text(encoding="utf-8"))
        assert seen["pid"] == os.getpid()
        assert seen["argv"] == " ".join(sys.argv)[:300]
        assert abs(seen["started_at"] - time.time()) < 60
    assert not record.exists()
    con.close()


def test_a_failed_transaction_removes_the_record_and_keeps_the_error(home):
    con = db.connect(home)
    record = db_lock.record_path(home)
    with pytest.raises(RuntimeError, match="boom"):
        with db.transaction(con):
            assert record.exists()
            raise RuntimeError("boom")
    assert not record.exists()
    assert not con.in_transaction
    con.close()


def test_a_nested_transaction_leaves_the_outer_record_in_place(home):
    con = db.connect(home)
    record = db_lock.record_path(home)
    with db.transaction(con):
        with db.transaction(con):
            pass
        assert record.exists()
    assert not record.exists()
    con.close()


def test_an_open_transaction_is_reported_held_by_this_process(home):
    con = db.connect(home)
    with db.transaction(con):
        rep = db_lock.inspect(home)
    assert rep["lock"] == "held"
    assert rep["holder"]["pid"] == os.getpid()
    assert 0 <= rep["held_seconds"] < 30
    con.close()


def test_a_free_database_is_reported_free_and_the_probe_writes_nothing(home):
    db.connect(home).close()
    before = home.read_bytes()
    rep = db_lock.inspect(home)
    assert (rep["lock"], rep["holder"], rep["held_seconds"], rep["stale_record"]) == ("free", None, None, None)
    assert home.read_bytes() == before


def test_a_missing_database_is_reported_missing_and_not_created(tmp_path):
    path = tmp_path / "nope" / "runs.db"
    assert db_lock.inspect(path)["lock"] == "missing"
    assert not path.exists()


def test_a_lock_held_by_a_process_with_no_record_has_an_unknown_holder(home):
    db.connect(home).close()
    holder = _Holder(home)
    try:
        rep = db_lock.inspect(home)
    finally:
        holder.release()
    assert rep["lock"] == "held"
    assert rep["holder"] is None and rep["held_seconds"] is None and rep["stale_record"] is None


def test_a_recorded_live_holder_reports_its_pid_argv_and_hold_time(home):
    db.connect(home).close()
    holder = _Holder(home)
    try:
        _write_record(home, holder.proc.pid, time.time() - 120, argv="office _job a1")
        rep = db_lock.inspect(home)
    finally:
        holder.release()
    assert rep["holder"]["pid"] == holder.proc.pid
    assert rep["holder"]["argv"] == "office _job a1"
    assert 115 <= rep["held_seconds"] <= 180


def test_doctor_lock_exits_nonzero_past_the_threshold_and_zero_below_it(home):
    db.connect(home).close()
    holder = _Holder(home)
    try:
        _write_record(home, holder.proc.pid, time.time() - 120)
        over = doctor.lock(threshold=60)
        under = doctor.lock(threshold=300)
    finally:
        holder.release()
    assert over.exit_code == 1 and over.data["over_threshold"] is True
    assert under.exit_code == 0 and under.data["over_threshold"] is False
    assert any("held for" in line for line in over.lines)


def test_a_record_naming_a_dead_pid_is_stale_and_not_counted_as_held(home):
    db.connect(home).close()
    _write_record(home, _dead_pid(), time.time() - 500)
    holder = _Holder(home)
    try:
        res = doctor.lock(threshold=60)
    finally:
        holder.release()
    assert res.exit_code == 0
    assert res.data["lock"] == "held"
    assert res.data["holder"] is None and res.data["held_seconds"] is None
    assert res.data["stale_record"]["reason"] == "pid not running"


def test_a_record_naming_a_dead_pid_on_a_free_lock_is_reported_stale(home):
    db.connect(home).close()
    _write_record(home, _dead_pid(), time.time() - 500)
    res = doctor.lock()
    assert res.exit_code == 0 and res.data["lock"] == "free"
    assert res.data["holder"] is None
    assert res.data["stale_record"]["reason"] == "lock not held"
    assert any(line.startswith("stale holder record") for line in res.lines)


def test_a_live_record_on_a_free_lock_is_stale_not_held(home):
    db.connect(home).close()
    _write_record(home, os.getpid(), time.time())
    rep = db_lock.inspect(home)
    assert rep["lock"] == "free" and rep["holder"] is None
    assert rep["stale_record"]["reason"] == "lock not held"


def test_a_record_is_kept_per_database(home, tmp_path):
    other = tmp_path / "other" / "runs.db"
    assert db_lock.record_path(other) != db_lock.record_path(home)
    _write_record(other, os.getpid(), time.time())
    db.connect(home).close()
    res = doctor.lock()
    assert res.data["lock"] == "free" and res.data["stale_record"] is None


def test_an_unreadable_record_is_treated_as_no_record(home):
    db.connect(home).close()
    record = db_lock.record_path(home)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text('{"pid": 12', encoding="utf-8")  # a write cut short
    holder = _Holder(home)
    try:
        rep = db_lock.inspect(home)
    finally:
        holder.release()
    assert rep["lock"] == "held"
    assert rep["holder"] is None and rep["stale_record"] is None


def test_an_unusable_state_home_does_not_fail_a_transaction(tmp_path, monkeypatch):
    blocker = tmp_path / "state-is-a-file"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setenv("OFFICE_STATE_HOME", str(blocker))
    con = db.connect(tmp_path / "runs.db")
    with db.transaction(con):
        con.execute("CREATE TABLE holder_probe(x)")
    assert con.execute("SELECT name FROM sqlite_master WHERE name='holder_probe'").fetchone() is not None
    con.close()


def test_office_doctor_lock_json_on_a_missing_database_creates_nothing(home, capsys):
    assert cli.main(["doctor", "--lock", "--json"]) == 0
    assert not home.exists()
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["data"]["lock"] == "missing"


def test_office_doctor_lock_json_reports_a_held_lock_past_the_threshold(home, capsys):
    db.connect(home).close()
    holder = _Holder(home)
    try:
        _write_record(home, holder.proc.pid, time.time() - 120)
        code = cli.main(["doctor", "--lock", "--json", "--threshold", "60"])
    finally:
        holder.release()
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["ok"] is False
    assert out["data"]["holder"]["pid"] == holder.proc.pid
    assert out["data"]["over_threshold"] is True
