"""`office db move`: what it refuses, what it copies, and that a cut-off move loses nothing."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from office import db, jobs
from office.state import Refused
from office.storage import StorageError, backup, move, transfer
from tests.storage import helpers
from tests.storage.helpers import add_event, add_run, office, seed, snapshot, target

pytestmark = pytest.mark.integration

STEPS = ("started", "locked", "backed-up", "copying", "copied", "fenced", "switched", "placed")
AFTER_SWITCH = ("switched", "placed")


@pytest.fixture
def path(cluster) -> Path:
    path = helpers.home()
    seed(path)
    target(cluster, path)
    return path


def writable(path: Path, text: str) -> None:
    con = db.connect(path)
    with db.transaction(con, "run-live"):
        add_event(con, "run-live", text)
    con.close()


def leftovers(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.iterdir()
                  if p.name == "storage-move.json" or ".incoming" in p.name or p.name.endswith(".tmp"))


def test_a_round_trip_keeps_every_row_rowid_and_sequence_position(path):
    before = snapshot(path)
    assert before["events"]["position"] == 6 and before["events"]["rows"] == 4
    moved = helpers.move_to(path, "postgres")
    assert helpers.backend(path) == "postgres"
    assert snapshot(path) == before
    assert moved["rows"] == sum(t["rows"] for t in before.values()) and moved["finished"]
    assert backup.verify(Path(moved["backup"]))["differences"] == []

    writable(path, "written on postgres")  # the sequence goes on from where SQLite left it
    con = db.connect(path)
    with db.transaction(con):
        assert con.execute("SELECT seq FROM events WHERE summary='written on postgres'").fetchone()[0] == 7
        con.execute("INSERT INTO route_cooldowns VALUES('d', '7', '8')")
        con.execute("INSERT INTO stray_notes(id, body) VALUES(8, 'later')")
    rowids = [r[0] for r in con.execute("SELECT rowid FROM route_cooldowns ORDER BY route")]
    assert rowids == [1, 3, 4]
    con.close()
    after = snapshot(path)

    back = helpers.move_to(path, "sqlite")
    assert helpers.backend(path) == "sqlite" and back["finished"]
    assert snapshot(path) == after
    assert backup.dumped_counts(helpers_config(path), Path(back["backup"]))["events"] == 5
    writable(path, "written back on sqlite")
    with sqlite3.connect(path) as raw:
        assert raw.execute("SELECT max(seq) FROM events").fetchone()[0] == 8
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw.execute("DELETE FROM hydrogen_trial_opportunities")  # the triggers came back
        with pytest.raises(sqlite3.DatabaseError, match="unrecorded dispatch"):
            raw.execute("INSERT INTO findings(id, run_id, dispatch_id) VALUES('f2', 'run-live', 'nope')")

    latest = snapshot(path)  # and a second time, into a database that holds the fenced copy of the first
    helpers.move_to(path, "postgres")
    assert snapshot(path) == latest
    with pytest.raises(sqlite3.Error, match="append-only"), db.transaction(con := db.connect(path)):
        con.execute("DELETE FROM hydrogen_trial_opportunities")
    con.close()


def helpers_config(path: Path) -> dict:
    return json.loads(path.with_name("storage-postgres.json").read_text())


@pytest.mark.parametrize("how", ["kill", "fail"])
@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("to", ["postgres", "sqlite"])
def test_a_move_cut_off_at_any_step_leaves_one_working_database_with_every_row(path, to, step, how):
    source = "sqlite" if to == "postgres" else "postgres"
    if to == "sqlite":
        helpers.move_to(path, "postgres")
    before = snapshot(path)
    done = helpers.cut_move(path, to, step, how)
    assert done.returncode != 0, done.stderr
    if how == "fail":
        assert f"failed at {step}" in done.stderr

    expected = to if step in AFTER_SWITCH else source
    assert snapshot(path) == before  # the next command settles the move before it reads
    assert helpers.backend(path) == expected
    assert leftovers(path) == []
    writable(path, "after")
    if expected == source:  # and the move still works
        helpers.move_to(path, to)
        assert helpers.backend(path) == to
        writable(path, "moved")


def test_a_record_a_reader_holds_open_is_removed_on_a_retry(path, monkeypatch):
    real, held = Path.unlink, []

    def unlink(self, missing_ok=False):  # as Windows answers while another process has the file open
        if self.name == "storage-move.json" and not held:
            held.append(self)
            raise PermissionError("held")
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert helpers.move_to(path, "postgres")["finished"]
    assert held and leftovers(path) == []


def test_a_cut_off_second_move_puts_the_fence_back(path, cluster):
    helpers.move_to(path, "postgres")
    helpers.move_to(path, "sqlite")
    before = snapshot(path)
    helpers.cut_move(path, "postgres", "copied", "kill")
    assert snapshot(path) == before and leftovers(path) == []
    with cluster.admin(helpers_config(path)["database"]) as admin:
        names = [r[0] for r in admin.execute("SELECT tablename FROM pg_tables WHERE schemaname='office'")]
    assert names == ["office_fence"]  # or a process still on Postgres could make tables there and fill them


def test_the_target_is_never_left_holding_a_half_copy(path, cluster):
    helpers.cut_move(path, "postgres", "copied", "kill")
    snapshot(path)
    with cluster.admin(helpers_config(path)["database"]) as admin:
        tables = admin.execute("SELECT count(*) FROM pg_tables WHERE schemaname='office'").fetchone()[0]
    assert tables == 0


@pytest.mark.parametrize("to", ["postgres", "sqlite"])
def test_no_write_lands_between_the_copy_and_the_fence(path, to, monkeypatch):
    if to == "sqlite":
        helpers.move_to(path, "postgres")
    refused = {}

    def writer(step):
        if step not in ("backed-up", "locked", "copying", "copied"):
            return
        con = db.connect(path)
        try:
            with db.try_transaction(con, 0.3, "run-live"):
                add_event(con, "run-live", "slipped in")
            refused[step] = False
        except db.LockBusy:
            refused[step] = True
        finally:
            con.close()

    monkeypatch.setattr(move, "reached", writer)
    helpers.move_to(path, to)
    assert refused == {"backed-up": True, "locked": True, "copying": True, "copied": True}


# A process that holds one connection open and does what each line of its input says.
_HOLDER = r"""
import sqlite3, sys
kind, path = sys.argv[1:3]
if kind == "release":
    from office import db
    con = db.connect(path)
elif kind == "psycopg":
    import json, psycopg
    c = json.load(open(path))
    con = psycopg.connect(host=c["host"], port=c["port"], user=c["role"], dbname=c["database"], autocommit=True,
                          options="-c search_path=office")
else:
    con = sqlite3.connect(path, isolation_level=None)
if kind == "old":  # what a release from before storage.json does on every open
    from office.storage import schema
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("SELECT count(*) FROM runs").fetchone()
for line in sys.stdin:
    what, _, route = line.strip().partition(" ")
    try:
        if what == "read":
            out = con.execute("SELECT count(*) FROM events").fetchone()[0]
        elif what == "write":
            con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES('held', '1', '2')")
            out = "written"
        elif what == "prepared":
            con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(%s, '1', '2')", (route,),
                        prepare=True)
            out = con.execute("SELECT count(*) FROM pg_prepared_statements").fetchone()[0]
        elif what in ("begin", "commit"):
            con.execute(what)
            out = what
        else:  # a release opening the database creates what it finds missing
            for statement in ("CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, summary TEXT)",
                              "CREATE TABLE IF NOT EXISTS route_cooldown_resets(route TEXT PRIMARY KEY)",
                              "INSERT INTO route_cooldown_resets VALUES('held')"):
                con.execute(statement)
            out = "created"
        print("ok", out, flush=True)
    except Exception as exc:
        print("err", str(exc).replace("\n", " "), flush=True)
"""


class Holder:
    def __init__(self, kind: str, path: Path):
        self.proc = subprocess.Popen([sys.executable, "-c", _HOLDER, kind, str(path)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, env=helpers.child_env())

    def do(self, what: str) -> str:
        self.proc.stdin.write(what + "\n")
        self.proc.stdin.flush()
        answer = self.proc.stdout.readline().strip()
        assert answer, f"the holder died: {self.proc.wait(30)}"
        return answer

    def close(self) -> None:
        self.proc.stdin.close()
        self.proc.wait(60)


def refuses(holder: Holder) -> None:
    for what in ("read", "write", "create"):
        assert holder.do(what).startswith("err "), what


def test_after_a_move_to_postgres_every_older_way_in_gets_an_error(path):
    holders = [Holder(kind, path) for kind in ("release", "old", "reader")]
    try:
        for holder in holders:
            assert holder.do("read") == "ok 4"
        helpers.move_to(path, "postgres")
        for holder in holders:
            refuses(holder)
        for kind in ("old", "reader"):  # opened after the switch
            late = Holder(kind, path)
            if kind == "old":
                assert late.proc.wait(60) != 0  # it cannot even open
            else:
                refuses(late)
                late.close()
        assert path.read_bytes().startswith(b"This is not a database")
        with pytest.raises(sqlite3.DatabaseError):
            sqlite3.connect(path).execute("SELECT 1 FROM sqlite_master").fetchone()

        writable(path, "on postgres")
        helpers.move_to(path, "sqlite")
        written = snapshot(path)
        for holder in holders:  # they hold the old file: still an error, and closing them harms nothing
            assert holder.do("read").startswith("err ")
            assert holder.do("write").startswith("err ")
            holder.close()
        assert snapshot(path) == written
    finally:
        for holder in holders:
            holder.proc.kill()


def test_after_a_move_to_sqlite_a_held_postgres_connection_gets_an_error(path, cluster):
    helpers.move_to(path, "postgres")
    config = path.with_name("storage-postgres.json")
    holders = [Holder("release", path), Holder("psycopg", config)]
    try:
        for holder in holders:
            assert holder.do("read") == "ok 4"
        helpers.move_to(path, "sqlite")
        assert holders[0].do("read").startswith("err ")
        assert holders[0].do("write").startswith("err ")
        for statement in ("read", "write"):
            assert holders[1].do(statement).startswith("err "), statement
        # A release still holding Postgres cannot make tables there again and write into them.
        assert holders[0].do("create").startswith("err ")
        with cluster.admin(helpers_config(path)["database"]) as admin:
            names = [r[0] for r in admin.execute("SELECT tablename FROM pg_tables WHERE schemaname='office'")]
        assert names == ["office_fence"]
    finally:
        for holder in holders:
            holder.close()


def test_a_command_opened_between_the_fence_and_the_switch_cannot_write(path, monkeypatch):
    seen = []

    def open_during(step):
        if step != "fenced":
            return
        try:
            db.connect(path).close()
        except (StorageError, sqlite3.Error) as exc:
            seen.append(str(exc))

    monkeypatch.setattr(move, "reached", open_during)
    helpers.move_to(path, "postgres")
    helpers.move_to(path, "sqlite")
    assert len(seen) == 2 and all("moved" in message for message in seen)


def waits_on_a_lock(admin) -> bool:
    return admin.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                         "AND wait_event_type = 'Lock'").fetchone()[0] > 0


@pytest.mark.parametrize("prepared", [False, True], ids=["plain", "prepared"])
@pytest.mark.parametrize("step", ["locked", "copying", "copied"])
def test_a_writer_that_is_not_office_cannot_slip_a_row_past_the_copy(path, cluster, monkeypatch, step, prepared):
    helpers.move_to(path, "postgres")
    writer = Holder("psycopg", path.with_name("storage-postgres.json"))  # takes none of Office's advisory locks
    answers: list[str] = []
    what = "prepared held" if prepared else "write"
    thread = threading.Thread(target=lambda: answers.append(writer.do(what)), daemon=True)
    waited = []

    def write_during(name):
        if name != step:
            return
        thread.start()
        deadline = time.monotonic() + 20
        with cluster.admin(helpers_config(path)["database"]) as admin:
            while thread.is_alive() and not waits_on_a_lock(admin):
                assert time.monotonic() < deadline, "the writer neither answered nor waited"
                time.sleep(0.02)
        waited.append(thread.is_alive())

    try:
        assert writer.do("read") == "ok 4"
        if prepared:  # the server holds the statement, planned against the table the move is about to rename
            assert writer.do("prepared warm") == "ok 1"
        monkeypatch.setattr(move, "reached", write_during)
        helpers.move_to(path, "sqlite")
        thread.join(30)
        assert waited == [True] and answers and answers[0].startswith("err "), (waited, answers)
        with cluster.admin(helpers_config(path)["database"]) as admin:
            (moved,), = admin.execute("SELECT nspname FROM pg_namespace WHERE nspname LIKE 'office\\_moved\\_%'")
            rows = [r[0] for r in admin.execute(f"SELECT route FROM {moved}.route_cooldowns")]
        assert "held" not in rows and ("warm" in rows) == prepared, rows
        con = db.connect(path)
        copied = [r[0] for r in con.execute("SELECT route FROM route_cooldowns")]
        con.close()
        assert sorted(copied) == sorted(rows)
    finally:
        writer.proc.kill()


def test_an_uncommitted_row_from_another_writer_stops_the_move_until_it_ends(path, monkeypatch):
    """Its insert holds a table lock the move cannot take; the row is not in any dump yet."""
    from office.storage import postgres

    helpers.move_to(path, "postgres")
    before = snapshot(path)
    writer = Holder("psycopg", path.with_name("storage-postgres.json"))
    try:
        assert writer.do("begin") == "ok begin" and writer.do("write") == "ok written"
        started = time.monotonic()
        with monkeypatch.context() as patch:  # undo() would also drop the fixtures' isolated homes
            patch.setitem(postgres.Connection.__init__.__kwdefaults__, "lock_wait", 2.0)
            with pytest.raises(Refused, match="open transaction on the Office tables") as refused:
                helpers.move_to(path, "sqlite")
        assert time.monotonic() - started < 30 and "run the move again" in refused.value.next_step
        assert helpers.backend(path) == "postgres" and leftovers(path) == []
        assert snapshot(path) == before
        writable(path, "still on postgres")  # the move let go of its own locks
        assert writer.do("commit") == "ok commit"
        written = snapshot(path)
        helpers.move_to(path, "sqlite")
        assert helpers.backend(path) == "sqlite" and snapshot(path) == written
        con = db.connect(path)
        assert con.execute("SELECT count(*) FROM route_cooldowns WHERE route='held'").fetchone()[0] == 1
        con.close()
    finally:
        writer.proc.kill()


def test_a_row_another_writer_adds_after_the_dump_stops_the_move(path, monkeypatch):
    helpers.move_to(path, "postgres")
    writer = Holder("psycopg", path.with_name("storage-postgres.json"))

    def write_after_dump(name):
        if name == "backed-up":
            assert writer.do("write") == "ok written"

    try:
        with monkeypatch.context() as patch:
            patch.setattr(move, "reached", write_after_dump)
            with pytest.raises(StorageError, match="changed while it was being backed up.*route_cooldowns"):
                helpers.move_to(path, "sqlite")
    finally:
        writer.close()
    written = snapshot(path)
    assert helpers.backend(path) == "postgres" and leftovers(path) == []
    helpers.move_to(path, "sqlite")  # the row is in the next backup, and moves
    assert snapshot(path) == written


@pytest.mark.parametrize("to", ["postgres", "sqlite"])
def test_move_refuses_and_names_an_unfit_release_a_claimed_job_and_an_active_lease(path, to, capsys):
    if to == "sqlite":
        helpers.move_to(path, "postgres")
    con = db.connect(path)
    with db.transaction(con):
        add_run(con, "oldlive0-run", version_="2.9", phase="executing")
        con.execute("INSERT INTO outbox(id, run_id, kind, dedup_key, payload_json, office_version, status, created_at) "
                    "VALUES('J1', 'run-live', 'checks', 'd', '{}', '1', 'claimed', 'now')")
        for lease, role, expires, released in (("L-on", "executor", "2999", None), ("L-plan", "planner", "2999", None),
                                               ("L-old", "executor", "2000", None), ("L-off", "executor", "2999", "x")):
            con.execute("INSERT INTO leases(id, run_id, role, scope, holder_id, acquired_at, expires_at, released_at, "
                        "task_id) VALUES(?, 'run-live', ?, '[]', 'h', 'n', ?, ?, 'T1')",
                        (lease, role, expires, released))
    con.close()
    before = snapshot(path)
    backups = sorted((path.parent / "backups").glob("*"))
    for argv in (["db", "move", "--to", to], ["db", "move", "--to", to, "--yes"]):
        code, out = office(*argv, capsys=capsys)
        assert code == 4 and "move-blocked" in out
        assert "job J1" in out and "executor lease L-on" in out and "planner lease L-plan" in out
        assert "L-old" not in out and "L-off" not in out and "run run-clos" not in out
        assert ("run oldlive0 is on Auto Office 2.9" in out) == (to == "postgres")  # every release reads SQLite
    assert snapshot(path) == before and leftovers(path) == []
    assert sorted((path.parent / "backups").glob("*")) == backups


@pytest.mark.parametrize("to", ["postgres", "sqlite"])
def test_a_claimed_job_of_a_finished_run_stops_a_move_until_its_worker_is_proven_dead(path, to):
    """#1739: no command settles a claim that a dead worker left in a run closed under a removed gear."""
    if to == "sqlite":
        helpers.move_to(path, "postgres")
    con = db.connect(path)
    with db.transaction(con):
        add_run(con, "run-abandoned", phase="abandoned")
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        # J-alive and J-pruned have no lock file, so only the recorded process can tell
        for job, run, token, pid in (("J-alive", "run-closed", "A1", os.getpid()), ("J-dead", "run-closed", "A2", None),
                                     ("J-nobody", "run-abandoned", None, None), ("J-open", "run-live", "A3", gone.pid),
                                     ("J-pruned", "run-closed", "A4", gone.pid)):
            con.execute("INSERT INTO outbox(id, run_id, kind, dedup_key, payload_json, office_version, status, "
                        "claim_token, claimed_pid, claimed_by, created_at) "
                        "VALUES(?, ?, 'integrate', ?, '{}', '1', 'claimed', ?, ?, 'h', 'now')", (job, run, job, token, pid))
    os.close(jobs.try_lock("run-closed", "J-dead"))  # its lock file exists and nobody holds it

    assert move.blockers(con, to) == ["job J-alive (integrate) of run run-clos is claimed",
                                      "job J-open (integrate) of run run-live is claimed"]
    held = jobs.try_lock("run-closed", "J-dead")
    try:
        assert "job J-dead (integrate) of run run-clos is claimed" in move.blockers(con, to)
    finally:
        os.close(held)
    with db.transaction(con):
        con.execute("DELETE FROM outbox WHERE id IN ('J-alive', 'J-open')")
    con.close()

    helpers.move_to(path, to)
    assert helpers.backend(path) == to
    con = db.connect(path)
    kept = con.execute("SELECT id, status FROM outbox ORDER BY id").fetchall()
    con.close()
    assert [tuple(r) for r in kept] == [("J-dead", "claimed"), ("J-nobody", "claimed"), ("J-pruned", "claimed")]


def test_a_blocker_that_appears_after_the_plan_still_stops_the_move(path, monkeypatch):
    def claim(step):
        if step != "started":
            return
        with sqlite3.connect(path) as raw:
            raw.execute("INSERT INTO outbox(id, run_id, kind, dedup_key, payload_json, office_version, status, "
                        "created_at) VALUES('J9', 'run-live', 'checks', 'd', '{}', '1', 'claimed', 'now')")

    monkeypatch.setattr(move, "reached", claim)
    with pytest.raises(Exception, match="job J9"):
        helpers.move_to(path, "postgres")
    assert helpers.backend(path) == "sqlite" and leftovers(path) == []


def test_without_yes_a_move_only_prints_what_it_would_do(path, capsys, cluster):
    def files() -> dict:  # reading a SQLite database leaves its -wal and -shm, which hold nothing
        return {p.name: p.read_bytes() for p in path.parent.iterdir()
                if p.name.startswith(("runs.db", "storage")) and not p.name.endswith(("-wal", "-shm"))}

    before = files()
    code, out = office("db", "move", "--to", "postgres", capsys=capsys)
    assert code == 0 and "nothing was changed" in out and "back up into" in out
    assert files() == before and not (path.parent / "backups").exists()
    with cluster.admin(helpers_config(path)["database"]) as admin:
        assert admin.execute("SELECT count(*) FROM pg_tables WHERE schemaname='office'").fetchone()[0] == 0
    code, out = office("db", "move", "--to", "sqlite", capsys=capsys)
    assert code == 4 and "already-there" in out


def test_a_move_needs_a_database_from_setup(capsys):
    path = helpers.home()
    seed(path)
    code, out = office("db", "move", "--to", "postgres", "--yes", capsys=capsys)
    assert code == 4 and "office db setup" in out


def test_a_target_that_already_holds_office_data_is_refused_and_kept(path, cluster, capsys):
    other = path.parent.parent / "other" / "runs.db"
    other.parent.mkdir()
    other.with_name("storage.json").write_text(json.dumps(helpers_config(path)))
    con = db.connect(other)
    add_run(con, "someone-else")
    con.close()
    code, out = office("db", "move", "--to", "postgres", "--yes", capsys=capsys)
    assert code == 4 and "target-not-empty" in out
    con = db.connect(other)
    assert [r[0] for r in con.execute("SELECT id FROM runs")] == ["someone-else"]
    con.close()


@pytest.mark.parametrize("to", ["postgres", "sqlite"])
def test_a_backup_short_of_rows_stops_the_move_before_anything_switches(path, to, monkeypatch):
    if to == "sqlite":
        helpers.move_to(path, "postgres")
    before = snapshot(path)
    name = "sqlite_counts" if to == "postgres" else "dumped_counts"
    real = getattr(backup, name)

    def short(*args):
        found = real(*args)
        del found["events"]
        return found

    monkeypatch.setattr(backup, name, short)
    with pytest.raises(StorageError, match="does not hold the rows of: events"):
        helpers.move_to(path, to)
    assert snapshot(path) == before and leftovers(path) == []
    assert helpers.backend(path) != to


@pytest.mark.parametrize("statement,value", [
    ("INSERT INTO cursors(run_id, consumer, last_seq, updated_at) VALUES('r', 'c', ?, 'n')", "not a number"),
    ("INSERT INTO cursors(run_id, consumer, last_seq, updated_at) VALUES('r', 'c', ?, 'n')", 1.5),
    ("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?, '1', '2')", "nul\x00byte"),
    ("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES('z', ?, '2')", b"blob in a text column"),
])
def test_a_value_postgres_would_change_stops_the_move(path, statement, value):
    with sqlite3.connect(path) as raw:
        raw.execute(statement, (value,))
    before = snapshot(path)
    with pytest.raises(StorageError, match="Postgres cannot take|differs from the source"):
        helpers.move_to(path, "postgres")
    assert snapshot(path) == before and helpers.backend(path) == "sqlite" and leftovers(path) == []


def test_a_database_an_older_release_left_is_migrated_before_it_is_moved(path, capsys):
    path.unlink()
    for leftover in path.parent.glob("runs.db-*"):
        leftover.unlink()
    with sqlite3.connect(path) as raw:
        raw.execute("CREATE TABLE runs(id TEXT PRIMARY KEY, status TEXT)")
    code, out = office("db", "move", "--to", "postgres", "--yes", capsys=capsys)
    assert code == 4 and "database-not-migrated" in out
    assert helpers.backend(path) == "sqlite" and leftovers(path) == []


def test_the_checksum_tells_apart_values_types_rowids_and_positions(tmp_path):
    def manifest(statements):
        con = sqlite3.connect(":memory:", isolation_level=None)
        con.execute("CREATE TABLE t(id INTEGER PRIMARY KEY AUTOINCREMENT, v)")
        for statement in statements:
            con.execute(statement)
        return transfer.manifest(transfer.SqliteSide(con))["t"]

    base = manifest(["INSERT INTO t VALUES(1, 1)"])
    for other in (["INSERT INTO t VALUES(1, 1.0)"], ["INSERT INTO t VALUES(1, '1')"], ["INSERT INTO t VALUES(1, NULL)"],
                  ["INSERT INTO t VALUES(2, 1)"]):
        assert manifest(other)["sha256"] != base["sha256"], other
    past = manifest(["INSERT INTO t VALUES(1, 1)", "INSERT INTO t VALUES(2, 1)", "DELETE FROM t WHERE id=2"])
    assert past["sha256"] == base["sha256"] and (past["position"], base["position"]) == (2, 1)
