"""`office db move`: copy the database to the other engine, fence the old one, switch, and finish.

`storage.json` is the switch point. Before it names the target, nothing can write to the target, so a move cut off
there is undone. After it, the move is finished. A record beside storage.json (`storage-move.json`) says what was
in progress, and a file lock says whether its mover is alive. `settle`, which every open of the database reaches,
acts on a record whose mover is gone.

The fence is inside the old database, because a process that already has it open keeps reading and writing a file
that was only renamed. SQLite: every table is renamed and a view over a dropped table takes its name, in the
transaction that held the write lock through the copy, so reads, writes and an old release's
`CREATE TABLE IF NOT EXISTS` all fail or do nothing. Then the file is renamed and one that is not a database takes
its place. Postgres: in the transaction that holds the machine lock and every table's write lock through the copy,
the `office` schema is renamed and a schema holding only the fence mark takes its place. A writer that was waiting
for a table finds it gone.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

from office import db, portable, storage, version
from office.state import Refused
from office.storage import LockBusy, StorageError, backup, pg_dialect, transfer

RECORD = "storage-move.json"
LOCK = "storage-move.lock"
TARGET = "storage-postgres.json"  # the database `office db setup` made: where a move to Postgres goes
JUNK = b"This is not a database. Office moved it to Postgres; run `office db status`.\n" * 4
_SQLITE_HEADER = b"SQLite format 3\x00"
WAIT_FOR_MOVER = 60.0
CHECKPOINT_WAIT = 10.0  # the mover's own; a command that finishes someone else's move never waits for a reader
_BEFORE_FENCE = ("started", "locked", "backed-up", "copying")  # steps at which the source cannot be fenced

_busy = False  # this process is moving or settling, so its own opens do not settle


def reached(step: str) -> None:
    """Called after each step of a move. It does nothing; tests replace it to fail or kill a move there."""


def record_path(db_path: Path) -> Path:
    return storage.config_path(db_path).with_name(RECORD)


def read_record(db_path: Path) -> dict | None:
    try:
        return json.loads(record_path(db_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise StorageError(f"{record_path(db_path)} cannot be read ({exc})") from exc


def _retried(change, attempts: int = 20) -> None:
    """Retried briefly: Windows refuses to replace or remove a file while another process has it open."""
    for left in range(attempts - 1, -1, -1):
        try:
            change()
            return
        except PermissionError:
            if not left:
                raise
            time.sleep(0.1)


def _drop_record(db_path: Path) -> None:
    _retried(lambda: record_path(db_path).unlink(missing_ok=True))


def _write_atomic(path: Path, data: bytes, attempts: int = 20) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        _retried(lambda: os.replace(tmp, path), attempts)
    finally:
        tmp.unlink(missing_ok=True)
    if os.name != "nt":  # the rename itself must survive a power cut
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_json(path: Path, value: dict) -> None:
    _write_atomic(path, (json.dumps(value, indent=1) + "\n").encode("utf-8"))


@contextmanager
def _move_lock(db_path: Path):
    """Yields True when this process holds the move lock, False while a live mover does."""
    global _busy
    path = storage.config_path(db_path).with_name(LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        try:
            portable.lock_exclusive(fh, blocking=False)
        except BlockingIOError:
            yield False
            return
        _busy = True
        try:
            yield True
        finally:
            _busy = False


def _backend_name(db_path: Path) -> str:
    return (storage.read_config(db_path) or {}).get("backend", "sqlite")


def settle(db_path: Path) -> None:
    """Finish or undo a move whose process is gone. Whoever else holds the move lock, the mover or another
    command recovering it, is left to it: while the source cannot be fenced yet it serves, and from then on this
    waits. A finished move that only has the old file left to put aside (`pending`) never makes anyone wait."""
    db_path = Path(db_path).resolve()
    if _busy:
        return
    deadline = time.monotonic() + WAIT_FOR_MOVER
    while (record := read_record(db_path)) is not None:
        with _move_lock(db_path) as mine:
            if mine:
                if (record := read_record(db_path)) is not None:
                    _recover(db_path, record)
                return
        switched = _backend_name(db_path) == record["to"]
        if record.get("pending") or (not switched and record["step"] in _BEFORE_FENCE):
            return
        if time.monotonic() > deadline:
            raise StorageError("a database move is still switching over; run the command again")
        time.sleep(0.05)


def _recover(db_path: Path, record: dict) -> None:
    if _backend_name(db_path) == record["to"]:
        _finish(db_path, record, wait=0)
    else:
        _undo(db_path, record)


# ------------------------------------------------------------------ preflight


def read_target(db_path: Path) -> dict:
    """The Postgres settings `office db setup` recorded, checked."""
    from office.storage import postgres
    path = storage.config_path(db_path).with_name(TARGET)
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise StorageError("there is no Postgres database to move to yet", next_step="office db setup") from None
    except (OSError, ValueError) as exc:
        raise StorageError(f"{path} cannot be read ({exc})") from exc
    return postgres.validate(path, config)


def can_read(line: str, backend: str) -> bool:
    """Whether release line `line` can open a database on `backend`. Every release reads SQLite. Postgres is
    counted as readable from this release's line on, so an older line is refused even if it had the backend."""
    return backend != "postgres" or version.release_key(line) >= version.release_key(
        version.release_line(version.current()))


def _owner_is_dead(job) -> bool:
    """Whether the worker of a claimed job is proven gone. In a finished run such a claim holds nothing (#836), and
    no command settles it once the run's gear is gone (#1739). The recorded process decides when the job's lock file
    was removed with its run directory."""
    from office import jobs, util
    owner = jobs.claim_state(job)[0]
    if owner == jobs.UNKNOWN:
        owner = util.claim_liveness(job["claimed_pid"], job["claimed_by"])[0]
    return owner == jobs.DEAD


def blockers(con, target: str) -> list[str]:
    """Everything that stops a move to `target` now, each named."""
    out = []
    for run in con.execute("SELECT id, office_version FROM runs WHERE office_version IS NOT NULL "
                           "AND phase IS NOT NULL AND phase NOT IN ('closed','abandoned') ORDER BY id"):
        line = version.release_line(run["office_version"])
        if not can_read(line, target):
            out.append(f"run {run['id'][:8]} is on Auto Office {line}, which cannot read {target} "
                       f"(office upgrade {run['id'][:8]} --apply)")
    for job in con.execute("SELECT o.*, r.phase FROM outbox o LEFT JOIN runs r ON r.id=o.run_id "
                           "WHERE o.status='claimed' ORDER BY o.id"):
        if job["phase"] in ("closed", "abandoned") and _owner_is_dead(job):
            continue
        out.append(f"job {job['id']} ({job['kind']}) of run {job['run_id'][:8]} is claimed")
    now = datetime.now(timezone.utc).isoformat()
    for lease in con.execute("SELECT id, run_id, role, task_id FROM leases WHERE released_at IS NULL "
                             "AND revoked_at IS NULL AND expires_at > ? ORDER BY id", (now,)):
        out.append(f"{lease['role']} lease {lease['id']} of run {lease['run_id'][:8]} task {lease['task_id']} is active")
    return out


def _refuse_blocked(con, target: str) -> None:
    if found := blockers(con, target):
        raise Refused("move-blocked", f"{len(found)} thing(s) stop a move to {target}: " + "; ".join(found),
                      preserved="nothing was changed", next_step="wait for them, then run the move again",
                      data={"candidates": found})


def _office_state(con) -> str:
    """What the Postgres `office` schema holds: empty, stub (moved away), incomplete (a cut-off copy) or data."""
    tables = con.backend.table_names(con)
    if not tables:
        return "empty"
    if transfer.MOVE_MARK in tables:
        return "incomplete"
    return "stub" if tables == {transfer.FENCE} else "data"


def _refuse_occupied(con) -> str:
    state = _office_state(con)
    if state == "data":
        raise Refused("target-not-empty", "the Postgres database already holds Office data",
                      preserved="nothing was changed", next_step="office db setup --database <an unused name>")
    return state


def plan(db_path: Path, to: str) -> dict:
    """What a move would do. Reads only."""
    db_path = Path(db_path).resolve()
    settle(db_path)
    source = _backend_name(db_path)
    if source == to:
        raise Refused("already-there", f"Office is on {to} already", preserved="nothing was changed")
    if source == "sqlite" and not db_path.is_file():
        raise StorageError(f"there is no database at {db_path}")
    target = read_target(db_path) if to == "postgres" else None
    with closing(db.connect_readonly(db_path, timeout=10)) as con:
        if storage.backend_of(con).drifted(con):  # an older release's file: the checks below would not read it
            raise Refused("database-not-migrated", "the database predates this release's schema",
                          preserved="nothing was changed", next_step="office doctor, then run the move again")
        tables = {t: con.execute(f"SELECT COUNT(*) FROM {transfer.quote(t)}").fetchone()[0]
                  for t in db.table_names(con) - transfer.INTERNAL}
        _refuse_blocked(con, to)
    if target is not None:
        with closing(_pg_backend(target).connect_readonly(db_path, timeout=10, check_same_thread=True)) as pg:
            _refuse_occupied(pg)
    return {"from": source, "to": to, "database": str(db_path), "target": target, "tables": len(tables),
            "rows": sum(tables.values()), "backups": str(backup.default_path(db_path, source).parent)}


def _pg_backend(config: dict):
    from office.storage.postgres import PostgresBackend
    return PostgresBackend(config)


# ------------------------------------------------------------------ the move


def move(db_path: Path, to: str) -> dict:
    """Move the database to `to`. A failure before the switch leaves Office on the source; after it, on the target."""
    db_path = Path(db_path).resolve()
    plan(db_path, to)
    with _move_lock(db_path) as mine:
        if mine and (left := read_record(db_path)) is not None and left.get("pending"):
            raise Refused("move-unfinished", "the last move still has the old runs.db to put aside: a process is "
                          "reading it", preserved="nothing was changed", next_step="end that reader, then run this again")
        if not mine or read_record(db_path) is not None:
            raise Refused("move-running", "another database move is running", preserved="nothing was changed")
        record = {"to": to, "stamp": backup.stamp(), "step": "started"}
        if to == "postgres":
            record["target"] = read_target(db_path)
        else:
            record["source"] = dict(storage.active(db_path).config)
        times: dict[str, float] = {}
        started = time.monotonic()

        def step(name: str) -> None:
            times[name] = round(time.monotonic() - started, 3)
            record["step"] = name
            _write_json(record_path(db_path), record)
            reached(name)

        step("started")
        try:
            (_to_postgres if to == "postgres" else _to_sqlite)(db_path, record, step)
            step("switched")
            finished = _finish(db_path, record, wait=CHECKPOINT_WAIT)
        except BaseException:
            with suppress(Exception):  # the move's own error is the one to report; the next command retries this
                _recover(db_path, record)
            raise
        return {"to": to, "backup": record["backup"], "tables": record["tables"], "rows": record["rows"],
                "finished": finished, "seconds": times}


def _check_backup(record: dict, counts: dict[str, int], backed_up: dict[str, int]) -> None:
    wrong = sorted(t for t in set(counts) | set(backed_up) if counts.get(t) != backed_up.get(t))
    if wrong:
        raise StorageError(f"the backup {record['backup']} does not hold the rows of: {', '.join(wrong)}")


def _checked(source: dict, target: dict, record: dict) -> None:
    if wrong := transfer.differences(source, target):
        raise StorageError("the copy differs from the source: " + "; ".join(wrong))
    record["tables"], record["rows"] = len(source), sum(t["rows"] for t in source.values())


def _switch(db_path: Path, config: dict) -> None:
    _write_json(storage.config_path(db_path), config)


def _to_postgres(db_path: Path, record: dict, step) -> None:
    from office.storage import sqlite
    source = db.connect(db_path)
    pg = None
    try:
        transfer.create_all(source)
        pg = _pg_backend(record["target"]).connect(db_path, busy_timeout=None)
        with db.transaction(source):
            step("locked")
            _refuse_blocked(source, "postgres")
            record["backup"] = str(backup.default_path(db_path, "sqlite"))
            Path(record["backup"]).parent.mkdir(parents=True, exist_ok=True)
            side = transfer.SqliteSide(source)
            expected = transfer.manifest(side)
            sqlite.BACKEND.backup(db_path, Path(record["backup"]))  # nothing was written under this lock yet
            _check_backup(record, {t: m["rows"] for t, m in expected.items()},
                          backup.sqlite_counts(Path(record["backup"])))
            backup.write_manifest(Path(record["backup"]), "sqlite", expected)
            step("backed-up")
            with db.transaction(pg):
                record["target_was"] = state = _refuse_occupied(pg)
                _write_json(record_path(db_path), record)
                raw = pg._alive()
                if state != "empty":
                    raw.execute(f"DROP SCHEMA {pg_dialect.SCHEMA} CASCADE")
                transfer.create_all(pg)
                raw.execute(f"CREATE TABLE {pg_dialect.SCHEMA}.{transfer.MOVE_MARK}(stamp text)")
                transfer.sqlite_to_pg(side, pg, midway=lambda: step("copying"))
                _checked(expected, transfer.manifest(transfer.PgSide(pg)), record)
            step("copied")
            _fence_sqlite(source, record["stamp"])
        step("fenced")
        _switch(db_path, {"backend": "postgres", **record["target"]})
    finally:
        source.close()
        if pg is not None:
            pg.close()


def _incoming(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".incoming")


def _discard(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def _to_sqlite(db_path: Path, record: dict, step) -> None:
    source = db.connect(db_path)
    try:
        transfer.create_all(source)
        # Held by the session from before the dump until the fence commits, so Office writes nothing in between. The
        # dump runs outside a transaction (a program is never started inside one), so the copy checks it.
        with source.machine_lock():
            _copy_to_sqlite(db_path, source, record, step)
        step("fenced")
        _switch(db_path, {"backend": "sqlite"})
    finally:
        source.close()


def _copy_to_sqlite(db_path: Path, source, record: dict, step) -> None:
    from office.storage import sqlite
    config = record["source"]
    record["backup"] = str(backup.default_path(db_path, "postgres"))
    Path(record["backup"]).parent.mkdir(parents=True, exist_ok=True)
    dumped = backup.pg_dump(config, Path(record["backup"]))
    held = backup.dumped_counts(config, Path(record["backup"]))
    _check_backup(record, {t: m["rows"] for t, m in dumped.items() if m["rows"]},
                  {t: rows for t, rows in held.items() if rows})
    backup.write_manifest(Path(record["backup"]), "postgres", dumped, config)
    step("backed-up")
    with db.transaction(source):
        side = transfer.PgSide(source)
        try:
            side.lock_writes()
        except LockBusy as exc:  # only a writer outside Office's own locks gets here
            raise Refused("move-blocked", "another session has an open transaction on the Office tables, so the move "
                          "could not lock them", preserved="nothing was changed",
                          next_step="end that transaction, then run the move again") from exc
        step("locked")
        _refuse_blocked(source, "sqlite")
        expected = transfer.manifest(side)
        if wrong := transfer.differences(dumped, expected):
            raise StorageError("the database changed while it was being backed up: " + "; ".join(wrong),
                               next_step="end whatever else writes it, then run the move again")
        incoming = _incoming(db_path)
        _discard(incoming)
        target = sqlite.BACKEND.connect(incoming, busy_timeout=None)
        try:
            transfer.create_all(target)
            transfer.pg_to_sqlite(side, target, midway=lambda: step("copying"))
            _checked(expected, transfer.manifest(transfer.SqliteSide(target)), record)
            target.execute("PRAGMA journal_mode=DELETE")  # one file, with nothing left beside it to rename
        finally:
            target.close()
        step("copied")
        _fence_pg(source, record["stamp"])


# ------------------------------------------------------------------ fences


def _old_name(table: str, stamp: str) -> str:
    return f"{table}__moved_{stamp}"


def _fence_sqlite(con, stamp: str) -> None:
    """Inside the write transaction that held the lock through the copy."""
    tables = [row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                            "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")]
    for table in tables:
        con.execute(f"ALTER TABLE {transfer.quote(table)} RENAME TO {transfer.quote(_old_name(table, stamp))}")
    con.execute(f"CREATE TABLE {transfer.FENCE}(name TEXT, stamp TEXT)")
    con.executemany(f"INSERT INTO {transfer.FENCE} VALUES(?, ?)", [(table, stamp) for table in tables])
    con.execute("CREATE TABLE office_gone(x)")
    for table in tables:
        con.execute(f"CREATE VIEW {transfer.quote(table)} AS SELECT * FROM office_gone")
    con.execute("DROP TABLE office_gone")


def _unfence_sqlite(db_path: Path) -> None:
    if not _is_sqlite(db_path):
        return
    with closing(sqlite3.connect(str(db_path), timeout=30, isolation_level=None)) as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (transfer.FENCE,)).fetchone():
            fenced = con.execute(f"SELECT name, stamp FROM {transfer.FENCE}").fetchall()
            for table, _ in fenced:  # every view first: a rename checks all of them
                con.execute(f"DROP VIEW {transfer.quote(table)}")
            for table, stamp in fenced:
                con.execute(f"ALTER TABLE {transfer.quote(_old_name(table, stamp))} RENAME TO {transfer.quote(table)}")
            con.execute(f"DROP TABLE {transfer.FENCE}")
        con.execute("COMMIT")


def _moved_schema(stamp: str) -> str:
    return f"{pg_dialect.SCHEMA}_moved_{stamp}"


def _fence_pg(con, stamp: str) -> None:
    """Inside the machine-wide transaction that held the lock through the copy."""
    raw = con._alive()
    raw.execute(f"ALTER SCHEMA {pg_dialect.SCHEMA} RENAME TO {_moved_schema(stamp)}")
    raw.execute(f"CREATE SCHEMA {pg_dialect.SCHEMA}")
    raw.execute(f"CREATE TABLE {pg_dialect.SCHEMA}.{transfer.FENCE}(stamp text)")


# ------------------------------------------------------------------ undo and finish


def _undo(db_path: Path, record: dict) -> None:
    """The switch did not happen: the source serves again and the target copy goes."""
    if record["to"] == "postgres":
        _unfence_sqlite(db_path)
        # A server that is down keeps its half copy; the mark on it lets the next move replace it.
        with suppress(StorageError, sqlite3.Error):
            _drop_copy(db_path, record)
    else:
        con = _pg_backend(record["source"]).connect(db_path, busy_timeout=None)
        try:
            with db.transaction(con):
                raw = con._alive()
                moved = raw.execute("SELECT to_regnamespace(%s) IS NOT NULL", (_moved_schema(record["stamp"]),))
                if moved.fetchone()[0]:
                    raw.execute(f"DROP SCHEMA {pg_dialect.SCHEMA} CASCADE")
                    raw.execute(f"ALTER SCHEMA {_moved_schema(record['stamp'])} RENAME TO {pg_dialect.SCHEMA}")
        finally:
            con.close()
        _discard(_incoming(db_path))
    _drop_record(db_path)


def _drop_copy(db_path: Path, record: dict) -> None:
    con = _pg_backend(record["target"]).connect(db_path, busy_timeout=None)
    try:
        with db.transaction(con):
            if _office_state(con) != "incomplete":
                return
            raw = con._alive()
            raw.execute(f"DROP SCHEMA {pg_dialect.SCHEMA} CASCADE")
            if record.get("target_was") == "stub":
                raw.execute(f"CREATE SCHEMA {pg_dialect.SCHEMA}")
                raw.execute(f"CREATE TABLE {pg_dialect.SCHEMA}.{transfer.FENCE}(stamp text)")
    finally:
        con.close()


def _finish(db_path: Path, record: dict, *, wait: float) -> bool:
    """storage.json names the target: put the old path in order. False leaves the record for a later command."""
    if record["to"] == "postgres":
        con = _pg_backend(record["target"]).connect(db_path, busy_timeout=None)
        try:
            con._alive().execute(f"DROP TABLE IF EXISTS {pg_dialect.SCHEMA}.{transfer.MOVE_MARK}")
        finally:
            con.close()
        # The target serves from here on, so no command waits while the old file is put aside.
        _write_json(record_path(db_path), {**record, "pending": True})
        if not _retire_sqlite(db_path, record["stamp"], wait):
            return False
    else:
        _place_sqlite(db_path)
    reached("placed")
    _drop_record(db_path)
    return True


def _is_sqlite(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except FileNotFoundError:
        return False


def _retire_sqlite(db_path: Path, stamp: str, wait: float) -> bool:
    """Keep the fenced database under another name and put a file that is not a database at its path, with no
    moment at which the path is free: a release that found nothing there would start an empty database. False
    while a reader holds it: an old snapshot, or on Windows an open file."""
    try:
        if _is_sqlite(db_path):
            with closing(sqlite3.connect(str(db_path), timeout=wait, isolation_level=None)) as con:
                # The fence must be in the file itself before the file leaves its WAL behind.
                if con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    return False
            moved = db_path.with_name(f"{db_path.name}.moved-{stamp}")
            if not moved.exists():
                try:
                    os.link(db_path, moved)
                except OSError:
                    shutil.copy2(db_path, moved)
        _write_atomic(db_path, JUNK, 20 if wait else 1)
        for suffix in ("-wal", "-shm"):
            db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
    except (sqlite3.OperationalError, PermissionError):
        return False
    return True


def _place_sqlite(db_path: Path) -> None:
    incoming = _incoming(db_path)
    if incoming.exists():
        for suffix in ("-wal", "-shm"):  # a connection to the old file may have left these at the path
            db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
        _retried(lambda: os.replace(incoming, db_path))
    elif not _is_sqlite(db_path):
        raise StorageError(f"the SQLite copy {incoming} is gone and {db_path} is not a database",
                           next_step="restore the newest file in the backups directory")
