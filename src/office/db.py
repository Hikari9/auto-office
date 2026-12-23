"""runs.db: the single transactional lifecycle authority (ADR 0001).

One semantic transition is one `db.transaction`. Work that must happen outside
the database after a transition (launching an agent, running a reviewer,
capturing a screenshot) is written to `outbox` in the same transaction, so a
crash can delay that work but never lose it.

This module is the only way into the database. The engine behind it is the
`office.storage` backend that `storage.json` names; SQLite is the default.

The legacy v3 recorder tables are created with their original definitions and
extended only with nullable columns, so a retained v3 runtime keeps writing to
the same file without schema errors.
"""
from __future__ import annotations

import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Iterator

from office import db_lock, storage, version  # standard library only: a script with no packages can open a database
from office.storage import LockBusy, StorageError  # noqa: F401  (callers catch these as db.LockBusy, db.StorageError)
from office.storage.schema import (  # noqa: F401  (callers and tests read the schema through db)
    DISCOVERY_TRIGGERS, HYDROGEN_TRIGGERS, LEGACY_DDL, OFFICE_DDL, SCHEMA_VERSION, SHARED_COLUMNS, TRIGGERS,
)
from office.storage.schema import repair_historical_plan_review_routes as _repair_historical_plan_review_routes  # noqa: F401
from office.storage.schema import schema_version as _schema_version  # noqa: F401
from office.storage.schema import statements as _statements  # noqa: F401
from office.storage.sqlite import DEFAULT_BUSY_TIMEOUT  # noqa: F401


def connect(path: Path | None = None, *, busy_timeout: float | None = None) -> sqlite3.Connection:
    """Open runs.db, migrated. `busy_timeout` (seconds) is a *total* budget for lock waits through this
    connection: once spent, a locked database raises `sqlite3.OperationalError`. A hook that must answer within
    its host's timeout passes one; None keeps the default 30 s wait."""
    db_path = Path(path) if path else storage.default_db_path()
    con = storage.active(db_path).connect(db_path, busy_timeout=busy_timeout)
    migrate(con)
    # One-time route_audit index build: autocommit, outside any caller transaction (see route_learning); a
    # budgeted connection skips it, as it skips the migration's slow path.
    from office import route_learning
    route_learning.ensure_audit_indexes(con)
    return con


def connect_plain(path: Path, *, timeout: float = 5.0, isolation_level: str | None = "",
                  check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the database as it is: no journal switch, no migration, no row factory."""
    return storage.active(path).connect_plain(Path(path), timeout=timeout, isolation_level=isolation_level,
                                              check_same_thread=check_same_thread)


def connect_readonly(path: Path | None = None, *, timeout: float = 30.0,
                     check_same_thread: bool = True) -> sqlite3.Connection:
    """Open runs.db so that it cannot be written, without creating or migrating it. Rows are `sqlite3.Row`."""
    db_path = Path(path) if path else storage.default_db_path()
    return storage.active(db_path).connect_readonly(db_path, timeout=timeout, check_same_thread=check_same_thread)


def backup(path: Path, dest: Path) -> None:
    """A consistent copy of the database at `path`."""
    storage.active(path).backup(Path(path), Path(dest))


def migrate(con: sqlite3.Connection) -> None:
    storage.backend_of(con).migrate(con)


def _drifted(con: sqlite3.Connection) -> bool:
    return storage.backend_of(con).drifted(con)


def table_names(con: sqlite3.Connection) -> set[str]:
    return storage.backend_of(con).table_names(con)


def column_names(con: sqlite3.Connection, table: str) -> set[str]:
    """Empty for a table that does not exist."""
    return storage.backend_of(con).column_names(con, table)


_columns = column_names


def index_names(con: sqlite3.Connection, table: str | None = None) -> set[str]:
    return storage.backend_of(con).index_names(con, table)


def data_version(con: sqlite3.Connection) -> int:
    """A number that changes when another connection commits."""
    return storage.backend_of(con).data_version(con)


def describe(con: sqlite3.Connection) -> str:
    return storage.backend_of(con).describe(con)


def integrity_check(con: sqlite3.Connection) -> list[str]:
    return storage.backend_of(con).integrity_check(con)


def missing_columns(con: sqlite3.Connection) -> list[str]:
    """`table.column` for every SHARED_COLUMNS entry the database lacks."""
    out = []
    for table, columns in SHARED_COLUMNS.items():
        have = column_names(con, table)
        out.extend(f"{table}.{c.split()[0]}" for c in columns if c.split()[0] not in have)
    return out


# The function that opened this thread's outermost write transaction, while one is open. It follows `transaction`, not
# the database handle, so it means the same under any engine.
_WRITER = threading.local()


def in_write_transaction() -> str | None:
    """`module.function` that holds this thread's open write transaction, else None. Every other writer waits while
    one is open, so no subprocess, network or pane call belongs inside it (#1698)."""
    return getattr(_WRITER, "owner", None)


@contextmanager
def _owned_by(frame) -> Iterator[None]:
    while frame.f_back is not None and (frame.f_globals.get("__name__") == "contextlib"
                                        or frame.f_code is _TRY_TRANSACTION_CODE):
        frame = frame.f_back  # past the context manager plumbing, to the function that opened the transaction
    _WRITER.owner = f"{frame.f_globals.get('__name__', '?')}.{frame.f_code.co_qualname}"
    try:
        yield
    finally:
        _WRITER.owner = None


@contextmanager
def try_transaction(con: sqlite3.Connection, wait: float, run_id: str | None = None,
                    rules: tuple = ()) -> Iterator[sqlite3.Connection]:
    """`transaction` for a write the caller can do without: raises `LockBusy` when no write lock is free in `wait` seconds."""
    backend = storage.backend_of(con)
    if con.in_transaction:
        backend.check_nested(con, run_id, rules)
        yield con
        return
    scope = {key: value for key, value in (("run_id", run_id), ("rules", rules)) if value}
    with backend.bounded(con, wait), transaction(con, **scope):
        yield con


_TRY_TRANSACTION_CODE = try_transaction.__wrapped__.__code__


@contextmanager
def transaction(con: sqlite3.Connection, run_id: str | None = None, rules: tuple = ()) -> Iterator[sqlite3.Connection]:
    """One semantic transition. It takes its write locks up front, so
    preconditions read inside the block cannot change before commit.
    Compute anything slow (git, a pane, the network) before entering it.

    `run_id` and `rules` (names from `office.storage_rules`) say what the block
    writes and which cross-run rules it checks. With neither, it locks the whole
    database. SQLite always does, and ignores both."""
    backend = storage.backend_of(con)
    if con.in_transaction:
        # Nested call inside an outer transition: the outer block commits.
        backend.check_nested(con, run_id, rules)
        yield con
        return
    with suppress(ImportError, OSError, RuntimeError):  # an event that names the version reports the failure itself
        version.current()  # every event names it, and a source checkout asks git the first time: never under the lock
    started = time.monotonic()
    waited = None  # stays None when the locks were never taken
    try:
        with backend.write_transaction(con, run_id=run_id, rules=rules):
            waited = time.monotonic() - started
            _check_fence(con)
            with _owned_by(sys._getframe(1)):
                yield con
    finally:
        # After the locks are released, so the record never adds to the time they are held.
        _note_wait(con, time.monotonic() - started if waited is None else waited, gave_up=waited is None)


def _note_wait(con: sqlite3.Connection, seconds: float, *, gave_up: bool) -> None:
    if seconds <= db_lock.SLOW_WAIT:
        return
    db_path = getattr(con, "db_path", None)
    active = None
    if db_path is not None:
        with suppress(Exception):  # a count that cannot be read at once is left unknown
            with closing(connect_readonly(db_path, timeout=0)) as ro:
                active = ro.execute("SELECT COUNT(*) FROM runs WHERE phase IS NOT NULL "
                                    "AND phase NOT IN ('closed','abandoned')").fetchone()[0]
    db_lock.note_wait(db_path, seconds, active_runs=active, gave_up=gave_up)


class StaleAttempt(Exception):
    """A job attempt lost ownership of its job (it was reclaimed, retried or
    revoked): nothing it computed may be written (#403)."""


# The (job id, claim token) of the job attempt this process is running, innermost
# last (inline mode nests jobs). While one is set, every transaction on any
# connection first proves, under the write lock, that the attempt still owns its
# claim, so an attempt that lost it can never commit a verdict, finding, task
# status or job result, however late it finishes.
_FENCES: list[tuple[str, str]] = []


@contextmanager
def fenced(job_id: str, token: str) -> Iterator[None]:
    _FENCES.append((job_id, token))
    try:
        yield
    finally:
        _FENCES.remove((job_id, token))


@contextmanager
def unfenced() -> Iterator[None]:
    """Audit writes a stale attempt may still make (its own rejection)."""
    saved = _FENCES[:]
    _FENCES.clear()
    try:
        yield
    finally:
        _FENCES[:] = saved


def _check_fence(con: sqlite3.Connection) -> None:
    if not _FENCES:
        return
    job_id, token = _FENCES[-1]
    row = con.execute("SELECT status, claim_token FROM outbox WHERE id=?", (job_id,)).fetchone()
    if row is None or row[0] != "claimed" or row[1] != token:
        held = f"{row[0]}, claim {row[1] or 'none'}" if row is not None else "gone"
        raise StaleAttempt(f"job {job_id} attempt {token} no longer owns its claim ({held})")


def row_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None
