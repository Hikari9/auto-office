"""SQLite: one file, one writer at a time. A write transaction is BEGIN IMMEDIATE, whatever its scope."""
from __future__ import annotations

import random
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from office import db_lock
from office.storage import LockBusy, schema
from office.storage.base import Backend

DEFAULT_BUSY_TIMEOUT = 30.0


def _enter_wal(con: sqlite3.Connection, attempts: int = 40, deadline: float | None = None) -> None:
    """Put the database in WAL mode, once.

    Switching the journal mode needs a lock SQLite can refuse with `database is
    locked` without consulting the busy timeout while another connection is
    creating the file or converting it, so concurrent first opens could crash here.
    A file already in WAL mode needs no switch, so that is read first. Otherwise
    the switch is retried with jittered backoff, bounded by `attempts` and by `deadline`
    (a time.monotonic() value) when one is given; any other error raises."""
    delay = 0.02
    for attempt in range(attempts):
        try:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            if attempt == attempts - 1 or (deadline is not None and time.monotonic() >= deadline):
                raise RuntimeError(f"runs.db could not enter WAL mode (still locked after {attempt + 1} tries)") from exc
            time.sleep(delay * (0.5 + random.random()))
            delay = min(delay * 2, 0.5)
            continue
        if str(mode).lower() != "wal":  # pragma: no cover - platform specific
            raise RuntimeError(f"runs.db could not enter WAL mode ({mode})")
        return


class _Connection(sqlite3.Connection):
    """A connection that may carry a wall-clock budget for every lock wait it makes."""
    backend: Backend | None = None
    db_path: Path | None = None
    lock_deadline: float | None = None  # time.monotonic() value; None means the default 30 s waits
    lock_record: Path | None = None  # where write_transaction records the write-lock holder (db_lock)


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _uri(db_path: Path, mode: str) -> str:
    return f"{Path(db_path).resolve().as_uri()}?mode={mode}"


class SqliteBackend(Backend):
    name = "sqlite"

    def _owned(self, con, db_path: Path):
        con.backend, con.db_path = self, Path(db_path)
        return con

    def connect(self, db_path: Path, *, busy_timeout: float | None):
        """A budgeted connection does its waiting in `write_transaction`, with sleeps clipped to the budget, and
        leaves SQLite's busy handler at 0: that handler sleeps in coarse steps on some builds (a 1 s timeout was
        measured to block for 4.6 s), so it cannot honor a small budget."""
        db_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = None if busy_timeout is None else time.monotonic() + max(0.0, busy_timeout)
        wait = DEFAULT_BUSY_TIMEOUT if busy_timeout is None else 0.0
        con = self._owned(sqlite3.connect(str(db_path), timeout=wait, isolation_level=None, factory=_Connection),
                          db_path)
        con.lock_deadline = deadline
        con.lock_record = db_lock.attach(db_path)
        con.row_factory = sqlite3.Row
        con.execute(f"PRAGMA busy_timeout={int(wait * 1000)}")
        _enter_wal(con, deadline=deadline)
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def connect_plain(self, db_path: Path, *, timeout: float, isolation_level: str | None,
                      check_same_thread: bool):
        con = sqlite3.connect(str(db_path), timeout=timeout, isolation_level=isolation_level,
                              check_same_thread=check_same_thread, factory=_Connection)
        return self._owned(con, db_path)

    def connect_readonly(self, db_path: Path, *, timeout: float, check_same_thread: bool):
        con = sqlite3.connect(_uri(db_path, "ro"), uri=True, timeout=timeout, isolation_level=None,
                              check_same_thread=check_same_thread, factory=_Connection)
        self._owned(con, db_path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        return con

    def backup(self, db_path: Path, dest: Path) -> None:
        source = sqlite3.connect(_uri(db_path, "ro"), uri=True, timeout=30)
        try:
            out = sqlite3.connect(str(dest))
            try:
                source.backup(out)
            finally:
                out.close()
        finally:
            source.close()

    @contextmanager
    def write_transaction(self, con, *, run_id: str | None, rules: tuple) -> Iterator[None]:
        delay = 0.05
        deadline = getattr(con, "lock_deadline", None)
        for attempt in range(40 if deadline is None else 10_000):
            try:
                con.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise LockBusy("runs.db stayed locked past this connection's lock budget") from exc
                    time.sleep(min(delay, left))
                    delay = min(delay * 2, 0.25)
                    continue
                time.sleep(delay)
                delay = min(delay * 2, 1.0)
        else:  # pragma: no cover - only under pathological contention
            raise sqlite3.OperationalError("runs.db stayed locked")
        record = getattr(con, "lock_record", None)
        db_lock.begin(record)  # one small write, now that BEGIN IMMEDIATE has succeeded
        try:
            yield
        except BaseException:
            db_lock.end(record)
            con.execute("ROLLBACK")
            raise
        else:
            db_lock.end(record)  # cleared while the lock is still held, so before COMMIT
            try:
                con.execute("COMMIT")
            except BaseException:
                db_lock.begin(record)  # COMMIT refused: the transaction may still hold the lock
                raise

    def check_nested(self, con, run_id: str | None, rules: tuple) -> None:
        pass  # one writer holds the whole database, so every outer scope covers every inner one

    @contextmanager
    def bounded(self, con, wait: float) -> Iterator[None]:
        held, ends = con.lock_deadline, time.monotonic() + wait
        timeout = con.execute("PRAGMA busy_timeout").fetchone()[0]
        con.lock_deadline = ends if held is None else min(held, ends)
        con.execute("PRAGMA busy_timeout=0")  # `write_transaction` does the waiting, clipped to the budget (see `connect`)
        try:
            yield
        finally:
            con.lock_deadline = held
            con.execute(f"PRAGMA busy_timeout={int(timeout)}")

    def migrate(self, con) -> None:
        # The version alone is not enough: #200 added columns without a bump, so
        # every runs.db already at v2 skipped them (#211). A missing table or
        # column re-runs the idempotent migration whatever the stored version says.
        # The fast path is read-only; the slow path re-checks under BEGIN IMMEDIATE.
        from office import db
        if schema.schema_version(con) >= schema.SCHEMA_VERSION and not self.drifted(con):
            return
        if getattr(con, "lock_deadline", None) is not None:
            return  # a budgeted connection (a hook's) never takes the migration's write lock: the next unbudgeted open does
        with db.transaction(con):
            if schema.schema_version(con) >= schema.SCHEMA_VERSION and not self.drifted(con):
                return
            for stmt in schema.statements(schema.LEGACY_DDL + schema.OFFICE_DDL):
                con.execute(stmt)
            for table, columns in schema.SHARED_COLUMNS.items():
                have = self.column_names(con, table)
                for col in columns:
                    if col.split()[0] not in have:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
            con.execute(schema.TRIGGERS)
            for trigger in schema.DISCOVERY_TRIGGERS + schema.HYDROGEN_TRIGGERS:
                con.execute(trigger)
            con.execute("CREATE INDEX IF NOT EXISTS runs_repo ON runs(git_common_dir, phase)")
            con.execute("CREATE INDEX IF NOT EXISTS findings_task ON findings(run_id, task_id, state)")
            con.execute("CREATE INDEX IF NOT EXISTS dispatches_run ON dispatches(run_id, task_id)")
            con.execute("CREATE INDEX IF NOT EXISTS dispatches_route_concurrency ON dispatches(harness, model, status, ended_at)")
            schema.repair_historical_plan_review_routes(con)
            # Never lower a stamp a newer runtime wrote; drift repair runs below it.
            con.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES('office_schema', ?)",
                        (str(max(schema.SCHEMA_VERSION, schema.schema_version(con))),))

    def drifted(self, con) -> bool:
        if not self.table_names(con).issuperset(schema._TABLES):
            return True
        if not self.index_names(con).issuperset(schema._ROUTE_INDEXES):
            return True
        if not self._names(con, "trigger").issuperset(schema._ROUTE_TRIGGERS):
            return True
        for table, columns in schema.SHARED_COLUMNS.items():
            have = self.column_names(con, table)  # once a table: every connect runs this, hooks included
            if any(col.split()[0] not in have for col in columns):
                return True
        return False

    def _names(self, con, kind: str, table: str | None = None) -> set[str]:
        sql, params = "SELECT name FROM sqlite_master WHERE type=?", [kind]
        if table is not None:
            sql, params = sql + " AND tbl_name=?", [kind, table]
        return {row[0] for row in con.execute(sql, params)}

    def table_names(self, con) -> set[str]:
        return self._names(con, "table")

    def column_names(self, con, table: str) -> set[str]:
        return {row[1] for row in con.execute(f"PRAGMA table_info({_ident(table)})")}

    def index_names(self, con, table: str | None = None) -> set[str]:
        return self._names(con, "index", table)

    def data_version(self, con) -> int:
        return con.execute("PRAGMA data_version").fetchone()[0]

    def describe(self, con) -> str:
        return str(con.execute("PRAGMA journal_mode").fetchone()[0])

    def integrity_check(self, con) -> list[str]:
        return [row[0] for row in con.execute("PRAGMA integrity_check").fetchmany(5)]

    def lock_state(self, db_path: Path) -> str:
        """'held' or 'free' for the write lock of an existing database, 'missing' when there is no file.

        BEGIN IMMEDIATE with no busy wait, then ROLLBACK: the probe takes and gives back the write lock and writes
        nothing. The file is opened only if it exists, so a probe never creates a database."""
        db = Path(db_path).resolve()
        if not db.is_file():
            return "missing"
        con = sqlite3.connect(_uri(db, "rw"), uri=True, timeout=0, isolation_level=None)
        try:
            try:
                con.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc) or "busy" in str(exc):
                    return "held"
                raise
            con.execute("ROLLBACK")
            return "free"
        finally:
            con.close()

    def inspect_lock(self, db_path: Path, now: float) -> dict:
        return db_lock.from_record(db_path, self.lock_state(db_path), now)


BACKEND = SqliteBackend()
