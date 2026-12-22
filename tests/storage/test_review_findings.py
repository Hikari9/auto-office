"""One test for each defect the self-review found. Modules this change adds are imported inside the tests, so that
with the change reverted each test fails rather than the file failing to load."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from office import db
from tests.storage import helpers
from tests.storage.helpers import add_event, add_run, office, seed, snapshot, target

pytestmark = pytest.mark.integration

_WRITER = """
import sys, time
from pathlib import Path
from office import db
path, gate = sys.argv[1:3]
while not Path(gate).exists():  # so that every process opens at once
    time.sleep(0.005)
con = db.connect(path)
with db.transaction(con, "run-live"):
    con.execute("INSERT INTO events(run_id, kind, audience, summary, office_version, created_at) "
                "VALUES('run-live', 'k', 'a', 'raced', 'v', 'n')")
"""


def prepare(cluster) -> Path:
    path = helpers.home()
    seed(path)
    target(cluster, path)
    return path


def writable(path: Path) -> None:
    con = db.connect(path)
    with db.transaction(con, "run-live"):
        add_event(con, "run-live", "after")
    con.close()


@pytest.mark.parametrize("to", ["postgres", "sqlite"])
def test_commands_started_together_after_a_killed_move_all_work(cluster, tmp_path, to):
    path = prepare(cluster)
    if to == "sqlite":
        helpers.move_to(path, "postgres")
    for number, step in enumerate(("fenced", "switched")):
        assert helpers.cut_move(path, to, step, "kill").returncode != 0
        gate = tmp_path / f"go{number}"
        writers = [subprocess.Popen([sys.executable, "-c", _WRITER, str(path), str(gate)], env=helpers.child_env(),
                                    stderr=subprocess.PIPE, text=True) for _ in range(8)]
        time.sleep(1.0)
        gate.touch()
        failed = [error for error in (w.communicate(timeout=120)[1] for w in writers) if error]
        assert not failed, (step, len(failed), failed[0][-600:])
        if step == "fenced" and helpers.backend(path) != to:
            continue  # undone: the same move is cut again, later
    con = db.connect(path)
    assert con.execute("SELECT count(*) FROM events WHERE summary='raced'").fetchone()[0] == 16
    con.close()


def test_a_reader_that_blocks_the_checkpoint_stalls_no_command(cluster, monkeypatch, capsys):
    from office.storage import move
    path = prepare(cluster)
    monkeypatch.setattr(move, "CHECKPOINT_WAIT", 0.2)
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM events").fetchone()
    moved = helpers.move_to(path, "postgres")
    assert not moved["finished"] and helpers.backend(path) == "postgres"
    assert move.record_path(path).exists()
    monkeypatch.setattr(move, "CHECKPOINT_WAIT", 30.0)  # no command but the mover ever waits it out
    started = time.monotonic()
    writable(path)
    db.connect(path, busy_timeout=1.0).close()
    with move._move_lock(path):  # another command is putting the old file aside: nobody queues behind it
        writable(path)
    assert time.monotonic() - started < 10
    code, out = office("db", "move", "--to", "sqlite", "--yes", capsys=capsys)
    assert code == 4 and "move-unfinished" in out
    reader.close()
    db.connect(path).close()
    assert not move.record_path(path).exists()
    assert path.read_bytes().startswith(b"This is not a database")


def test_a_file_that_cannot_be_replaced_yet_is_put_aside_later(cluster, monkeypatch):
    from office.storage import move
    path = prepare(cluster)
    real = move.os.replace

    def held(source, dest):  # as Windows does while another process has runs.db open
        if Path(dest) == path.resolve():
            raise PermissionError("in use")
        real(source, dest)

    monkeypatch.setattr(move.os, "replace", held)
    moved = helpers.move_to(path, "postgres")
    assert not moved["finished"] and helpers.backend(path) == "postgres"
    writable(path)
    assert move.record_path(path).exists()
    monkeypatch.setattr(move.os, "replace", real)
    db.connect(path).close()
    assert not move.record_path(path).exists() and not list(path.parent.glob("*.tmp"))
    assert path.read_bytes().startswith(b"This is not a database")


def test_the_backup_of_a_move_back_holds_every_row_that_moves(cluster, monkeypatch):
    from office.storage import backup, move
    path = prepare(cluster)
    helpers.move_to(path, "postgres")

    def write_after_the_backup(step):
        if step != "backed-up":
            return
        con = db.connect(path)
        try:
            with db.try_transaction(con, 0.3, "run-live"):
                add_event(con, "run-live", "after the backup")
        except db.LockBusy:
            pass
        finally:
            con.close()

    monkeypatch.setattr(move, "reached", write_after_the_backup)
    moved = helpers.move_to(path, "sqlite")
    config = json.loads(path.with_name("storage-postgres.json").read_text())
    held = backup.dumped_counts(config, Path(moved["backup"]))
    assert held["events"] == snapshot(path)["events"]["rows"]


def test_a_lease_of_any_role_stops_a_move_and_is_named(cluster, capsys):
    path = prepare(cluster)
    con = db.connect(path)
    with db.transaction(con):
        con.execute("INSERT INTO leases(id, run_id, role, scope, holder_id, acquired_at, expires_at, task_id) "
                    "VALUES('L-plan', 'run-live', 'planner', '[]', 'h', 'n', '2999', 'P1')")
    con.close()
    code, out = office("db", "move", "--to", "postgres", "--yes", capsys=capsys)
    assert code == 4 and "planner lease L-plan" in out
    assert helpers.backend(path) == "sqlite"


def test_a_server_that_is_down_is_reported_as_json_by_every_command(cluster, capsys):
    path = prepare(cluster)
    helpers.move_to(path, "postgres")
    config = json.loads(path.with_name("storage.json").read_text())
    path.with_name("storage.json").write_text(json.dumps({**config, "host": "127.0.0.1", "port": 1}))
    for argv in (["move", "--to", "sqlite"], ["move", "--to", "sqlite", "--yes"], ["backup"], ["verify"], ["status"]):
        code, out = office("db", *argv, "--json", capsys=capsys)
        answer = json.loads(out)
        assert code == 4 and answer["ok"] is False and answer["error"]["message"], argv
