"""Postgres: many writers. A write transaction takes advisory locks before it reads, at READ COMMITTED.

- `transaction(con, run_id)` holds the machine lock shared and that run's lock exclusive, so other runs do not wait.
- `rules=(...)` adds the named cross-run locks, after the run lock and in `storage_rules.ORDER`.
- Rules with no run hold the machine lock shared and those rules: they write rows no run owns.
- With neither it holds the machine lock exclusive, which means what BEGIN IMMEDIATE means on SQLite. So does a
  write outside any transaction, so a call site with no scope is slow and never wrong.

Office tables live in the `office` schema. Callers keep SQLite's SQL (`pg_dialect`), its row access and its
exception classes. psycopg is imported on the first connection, never by importing this module.

OFFICE_PG_SERIALIZABLE=1 is a test mode: the same locks are taken at session level before a SERIALIZABLE
transaction, so a serialization failure means a cross-run rule is missing.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Iterator

from office import storage_rules
from office.storage import LockBusy, StorageError, pg_dialect, schema
from office.storage.base import Backend

CONFIG_KEYS = ("backend", "host", "port", "database", "role")
DEFAULT_PORT = 5432
DEFAULT_LOCK_WAIT = 30.0   # the total a transaction waits for its locks, machine-wide included
QUEUE_SLICE = 0.5          # the longest a machine-wide request stays queued, holding back every new shared one
CONNECT_TIMEOUT = 10
MIN_CONNECT_BUDGET = 0.5

# Advisory locks are per database. The two-integer keys and the 64-bit run keys are separate key spaces.
MACHINE_LOCK = "1, 0"
RULE_LOCKS = 2
DDL_LOCK = "3, 0"


class UncoveredScope(RuntimeError):
    """A nested transaction asked for a lock its outer transaction does not hold. Nothing was written."""


def run_key(run_id: str) -> int:
    """The lock key of one run. Two runs that shared a key would only wait for each other: coverage of nested
    scopes compares run ids, and no transaction holds two run locks."""
    return int.from_bytes(hashlib.sha256(run_id.encode("utf-8")).digest()[:8], "big", signed=True)


def serializable() -> bool:
    return os.environ.get("OFFICE_PG_SERIALIZABLE") == "1"


# ------------------------------------------------------------------ storage.json

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$-]{0,62}")  # never a libpq connection string


def _is_local(host: str) -> bool:
    if "," in host:  # libpq would try each
        return False
    if host.startswith("/") or (os.name == "nt" and os.path.isabs(host) and not host.startswith("\\\\")):
        return True  # a unix socket directory
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback and "%" not in host
    except ValueError:
        return False


def validate(path: Path, config: dict) -> dict:
    """The connection settings, or StorageError. A refused value is never echoed: it may be a secret."""
    def stop(why: str) -> StorageError:
        return StorageError(f"{path} {why}", next_step=f"fix {path}")

    if unknown := sorted(set(config) - set(CONFIG_KEYS)):
        raise stop(f"has keys postgres does not take ({', '.join(unknown)}); a password belongs in ~/.pgpass, never here")
    if missing := [key for key in ("host", "database", "role") if not config.get(key)]:
        raise stop(f"names postgres but does not have: {', '.join(missing)}")
    host, port = config["host"], config.get("port", DEFAULT_PORT)
    if not isinstance(host, str) or not _is_local(host):
        raise stop("names a host that is neither loopback nor a local socket directory")
    if type(port) is not int or not 0 < port < 65536:
        raise stop("has a port that is not a number from 1 to 65535")
    for key in ("database", "role"):
        if not isinstance(config[key], str) or not _NAME.fullmatch(config[key]):
            raise stop(f"has a {key} that is not a plain Postgres name")
    return {"host": host, "port": port, "database": config["database"], "role": config["role"]}


def backend(path: Path, config: dict) -> "PostgresBackend":
    return PostgresBackend(validate(path, config))


# ------------------------------------------------------------------ driver, values, rows


def _driver():
    try:
        import psycopg
    except ImportError as exc:
        raise StorageError(f"storage.json names postgres, but psycopg cannot be imported here ({exc})",
                           next_step="reinstall Office: office update") from exc
    return psycopg


@lru_cache(maxsize=1)
def _loaders() -> tuple:
    """Loaders that give the Python types SQLite gives."""
    from psycopg.adapt import Loader

    class Boolean(Loader):
        def load(self, data):
            return 1 if bytes(data) == b"t" else 0

    class Numeric(Loader):  # SUM of integers has no decimal point; AVG has one
        def load(self, data):
            text = bytes(data).decode()
            return float(text) if "." in text or "n" in text.lower() else int(text)

    class JsonValue(Loader):  # what json_extract_value selects
        def load(self, data):
            value = json.loads(bytes(data))
            return int(value) if isinstance(value, bool) else value

    return ("bool", Boolean), ("numeric", Numeric), ("jsonb", JsonValue)


def _bind_one(position, value):
    if value is None:
        return None
    if isinstance(value, int):  # bool included
        if not -(2 ** 63) <= value < 2 ** 63:
            raise OverflowError("Python int too large to convert to SQLite INTEGER")
        return int(value)
    if isinstance(value, float):
        return None if math.isnan(value) else float(value)
    if isinstance(value, str):
        return str.__str__(value).replace("\x00", "\N{REPLACEMENT CHARACTER}")  # Postgres text cannot hold NUL
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat(" ") if isinstance(value, datetime) else value.isoformat()
    raise sqlite3.ProgrammingError(f"Error binding parameter {position} - probably unsupported type.")


def _bind(params) -> tuple | dict:
    """`params` as sqlite3 would store them; its errors for what it would refuse."""
    if isinstance(params, dict):
        return {name: _bind_one(name, value) for name, value in params.items()}
    return tuple(_bind_one(position, value) for position, value in enumerate(params, 1))


class Row(tuple):
    """`sqlite3.Row`: a tuple that also answers to column names, in any case."""
    __slots__ = ()
    names: tuple[str, ...] = ()
    positions: dict[str, int] = {}

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self.positions[key.lower()]
            except KeyError:
                raise IndexError("No item with that key") from None
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self.names)


@lru_cache(maxsize=512)
def _row_type(names: tuple[str, ...]) -> type[Row]:
    positions: dict[str, int] = {}
    for i, name in enumerate(names):
        positions.setdefault(name.lower(), i)
    return type("Row", (Row,), {"__slots__": (), "names": names, "positions": positions})


# ------------------------------------------------------------------ errors

_KEY_COLUMNS = re.compile(r"Key \(([^)]*)\)=")
_QUOTED = re.compile(r'"([^"]*)"')


def _translate_error(exc, lost: bool) -> Exception:
    """The sqlite3 error callers already catch, worded as SQLite words it where a caller reads the words."""
    psycopg = _driver()
    errors, diag, state = psycopg.errors, exc.diag, exc.sqlstate
    message = diag.message_primary or str(exc).strip()
    named = _QUOTED.search(message)
    name = named.group(1) if named else message
    if isinstance(exc, errors.UniqueViolation):
        columns = _KEY_COLUMNS.search(diag.message_detail or "")  # the detail also holds the values: keep them out
        what = ", ".join(f"{diag.table_name}.{c.strip()}" for c in columns.group(1).split(",")) if columns else \
            diag.constraint_name
        return sqlite3.IntegrityError(f"UNIQUE constraint failed: {what}")
    if isinstance(exc, errors.NotNullViolation):
        return sqlite3.IntegrityError(f"NOT NULL constraint failed: {diag.table_name}.{diag.column_name}")
    if isinstance(exc, errors.CheckViolation):
        return sqlite3.IntegrityError(f"CHECK constraint failed: {diag.constraint_name}")
    if isinstance(exc, psycopg.IntegrityError) or state == "23000":
        return sqlite3.IntegrityError(message)
    if state == pg_dialect.MALFORMED_JSON:
        return sqlite3.OperationalError("malformed JSON")
    if isinstance(exc, errors.LockNotAvailable):
        return LockBusy("database is locked: another Office transaction held a lock past this one's wait")
    if isinstance(exc, errors.SerializationFailure):
        return sqlite3.OperationalError(f"database is locked: serialization failure ({message})")
    if isinstance(exc, errors.DeadlockDetected):
        return sqlite3.OperationalError("database is locked: deadlock, this transaction was rolled back")
    if isinstance(exc, errors.UndefinedTable):
        return sqlite3.OperationalError(f"no such table: {name}")
    if isinstance(exc, errors.UndefinedColumn):
        return sqlite3.OperationalError(f"no such column: {name}")
    if isinstance(exc, errors.DuplicateColumn):
        return sqlite3.OperationalError(f"duplicate column name: {name}")
    if isinstance(exc, errors.ReadOnlySqlTransaction):
        return sqlite3.OperationalError("attempt to write a readonly database")
    if lost:
        return sqlite3.OperationalError("the Postgres server closed the connection (it may have restarted); "
                                        "nothing was committed, so run the command again")
    if state is None and isinstance(exc, psycopg.ProgrammingError):
        return sqlite3.ProgrammingError(message)
    return sqlite3.OperationalError(message)


# ------------------------------------------------------------------ connection


@dataclass
class Scope:
    """What the open transaction holds. `deferred` is a plain BEGIN: a read snapshot with no lock."""
    exclusive: bool = False
    run_id: str | None = None
    rules: tuple = ()
    deferred: bool = False
    has_read: bool = False
    savepoints: list = field(default_factory=list)
    opened_by_savepoint: bool = False


def scope_for(run_id: str | None, rules: tuple) -> Scope:
    rules = storage_rules.ordered(rules)
    # No run and no rule is BEGIN IMMEDIATE's meaning. Rules alone are for rows no run owns: the rules guard them.
    exclusive = (run_id is None and not rules) or storage_rules.SCHEMA_AND_MOVE in rules
    return Scope(exclusive=exclusive, run_id=run_id, rules=rules)


class Cursor:
    def __init__(self, con: "Connection"):
        self.connection = con
        self.description = None
        self.rowcount = -1
        self.lastrowid = None
        self.arraysize = 1
        self._rows: list = []
        self._at = 0

    def _fill(self, description, rows, rowcount) -> None:
        self.description, self._rows, self._at, self.rowcount = description, rows, 0, rowcount

    def execute(self, sql: str, params=()) -> "Cursor":
        self.connection._execute(self, sql, params)
        return self

    def executemany(self, sql: str, seq_of_params) -> "Cursor":
        total = 0
        for params in seq_of_params:
            self.connection._execute(self, sql, params, returning_rowid=False)
            total += max(self.rowcount, 0)
        self._fill(None, [], total)
        return self

    def fetchone(self):
        if self._at >= len(self._rows):
            return None
        self._at += 1
        return self._rows[self._at - 1]

    def fetchmany(self, size: int | None = None) -> list:
        rows = self._rows[self._at:self._at + (self.arraysize if size is None else size)]
        self._at += len(rows)
        return rows

    def fetchall(self) -> list:
        return self.fetchmany(len(self._rows))

    def __iter__(self):
        return iter(self.fetchone, None)

    def close(self) -> None:
        self._fill(None, [], -1)


class Connection:
    """The part of `sqlite3.Connection` Office uses, over one psycopg connection in autocommit mode: every
    BEGIN is issued here, so `in_transaction` and the locks held never disagree."""

    lock_record = None  # pg_locks names the holder; no record file is kept

    def __init__(self, backend: "PostgresBackend", db_path: Path, *, lock_wait: float = DEFAULT_LOCK_WAIT,
                 budget: float | None = None, implicit: bool = False, readonly: bool = False):
        self.backend, self.db_path = backend, Path(db_path)
        self.lock_wait = lock_wait
        self.lock_deadline = None if budget is None else time.monotonic() + max(0.0, budget)
        self.row_factory = None  # rows are always Row
        self._implicit, self._readonly = implicit, readonly
        self._scope: Scope | None = None
        self._mutex = threading.RLock()  # one statement at a time, as sqlite3 serialises a shared connection
        self._tables: dict[str, tuple[tuple[str, ...], bool, str | None]] = {}
        self._types: tuple = ()  # (table, column, is numeric), read for statements that compare JSON
        self._names: dict[str, list[tuple[str, str]]] = {}  # catalog names by kind, for the open transaction
        self._shapes: dict = {}  # every table's shape, as read in the open transaction
        self._closed = False
        self._trace = None
        self._pg = None
        self._connect()

    # -- opening

    def _wait_ms(self) -> int:
        left = self.lock_wait if self.lock_deadline is None else self.lock_deadline - time.monotonic()
        return max(1, int(left * 1000))

    def _connect(self) -> None:
        psycopg = _driver()
        config = self.backend.config
        host = config["host"]
        options = f"-c search_path={pg_dialect.SCHEMA} -c lock_timeout={self._wait_ms()}"
        if self._readonly:
            options += " -c default_transaction_read_only=on"
        command = " ".join(sys.argv)
        params = dict(host=host, port=config["port"], dbname=config["database"], user=config["role"], options=options,
                      client_encoding="utf8", application_name=f"office:{os.getpid()}:{command}"[:63],
                      connect_timeout=CONNECT_TIMEOUT)
        # Always passed, so that PGHOSTADDR in the environment cannot send a connection somewhere else.
        is_socket = host.startswith("/") or os.path.isabs(host)
        params["hostaddr"] = "" if is_socket else ("127.0.0.1" if host == "localhost" else host)

        def open_one():
            return psycopg.connect(autocommit=True, cursor_factory=psycopg.ClientCursor, **params)

        try:
            if self.lock_deadline is None:
                pg = open_one()
            else:
                pg = _within(open_one, max(MIN_CONNECT_BUDGET, self.lock_deadline - time.monotonic()))
        except psycopg.Error as exc:
            raise sqlite3.OperationalError(
                f"unable to open database: cannot connect to Postgres ({str(exc).strip()})") from exc
        for type_name, loader in _loaders():
            pg.adapters.register_loader(type_name, loader)
        # A writer killed while its backend waits for a lock would otherwise keep what it holds until it wakes.
        with suppress(psycopg.Error):  # not every server platform can watch the socket
            pg.execute("SET client_connection_check_interval = 100")
        self._pg = pg

    def _alive(self):
        """The psycopg connection, reopened when the server dropped it between transactions. Inside one it is
        never reopened: a statement would then commit on its own."""
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        if self._pg.closed:
            if self._scope is not None:
                raise sqlite3.OperationalError("the Postgres connection was lost; the transaction was rolled back")
            self._forget()
            self._connect()
        return self._pg

    def _forget(self) -> None:
        """Drop what was read about the schema: it may have changed, or a change to it may have been undone."""
        self._tables.clear()
        self._names.clear()
        self._shapes = {}
        self._types = ()

    def close(self) -> None:
        self._closed, self._scope = True, None
        if self._pg is not None:
            self._pg.close()

    @property
    def in_transaction(self) -> bool:
        return self._scope is not None

    @contextmanager
    def machine_lock(self) -> Iterator[None]:
        """Hold the machine lock for the session, so that no Office transaction writes until the block ends,
        between this connection's own transactions too. It queues in slices, as a machine-wide one does."""
        psycopg = _driver()
        raw = self._alive()
        deadline = time.monotonic() + self.lock_wait
        while True:
            wait = max(1, int(min(QUEUE_SLICE, deadline - time.monotonic()) * 1000))
            try:
                raw.execute(f"SET lock_timeout = {wait}; SELECT pg_advisory_lock({MACHINE_LOCK})")
                break
            except psycopg.errors.LockNotAvailable as exc:
                if time.monotonic() >= deadline:
                    raise LockBusy("database is locked: gave up waiting for the machine-wide lock") from exc
                time.sleep(random.uniform(0.02, 0.1))
        try:
            raw.execute("RESET lock_timeout")
            yield
        finally:
            if not raw.closed:
                raw.execute(f"SELECT pg_advisory_unlock({MACHINE_LOCK})")

    # -- running one statement

    def _run(self, sql: str, params: tuple = (), aliases: tuple = ()) -> tuple:
        """Run Postgres SQL. Inside a transaction it runs under a savepoint, so an error a caller catches
        leaves the transaction usable, as on SQLite. Returns (description, rows, rowcount)."""
        pg = self._alive()
        psycopg = _driver()
        guarded = self._scope is not None
        if guarded:
            sql = f"SAVEPOINT office_statement; {sql}\n; RELEASE SAVEPOINT office_statement"
        try:
            with pg.cursor() as cur:
                cur.execute(sql, params or None)
                if guarded:
                    cur.nextset()
                if cur.description is None:
                    return None, [], cur.rowcount
                written = dict(aliases)
                names = tuple(written.get(column.name, column.name) for column in cur.description)
                rows = cur.fetchall()
        except psycopg.Error as exc:
            error = _translate_error(exc, pg.closed)
            if guarded and not pg.closed:
                with suppress(psycopg.Error):
                    pg.execute("ROLLBACK TO SAVEPOINT office_statement; RELEASE SAVEPOINT office_statement")
            raise error from exc
        rowcount = len(rows)
        if pg_dialect.ROWID in names:  # reached through SELECT *: SQLite never shows its rowid there
            keep = [i for i, name in enumerate(names) if name != pg_dialect.ROWID]
            names, rows = tuple(names[i] for i in keep), [[row[i] for i in keep] for row in rows]
        make = _row_type(names)
        return tuple((name, None, None, None, None, None, None) for name in names), [make(r) for r in rows], rowcount

    def _raw(self, sql: str):
        """Transaction control and locks: no savepoint, psycopg's errors."""
        return self._alive().execute(sql)

    # -- sqlite3.Connection

    def set_trace_callback(self, callback) -> None:
        """As sqlite3's: each statement as the caller wrote it, and the BEGIN, COMMIT or ROLLBACK around them."""
        self._trace = callback

    def _traced(self, sql: str) -> None:
        if self._trace is not None:
            self._trace(sql)

    def cursor(self) -> Cursor:
        return Cursor(self)

    def execute(self, sql: str, params=()) -> Cursor:
        return self.cursor().execute(sql, params)

    def executemany(self, sql: str, seq_of_params) -> Cursor:
        return self.cursor().executemany(sql, seq_of_params)

    def commit(self) -> None:
        with self._mutex:
            if self._scope is not None:
                self._end("COMMIT")

    def rollback(self) -> None:
        with self._mutex:
            if self._scope is not None:
                self._end("ROLLBACK")

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, kind, value, traceback) -> None:
        if kind is None:
            self.commit()
        else:
            self.rollback()

    def _execute(self, cursor: Cursor, sql: str, params, *, returning_rowid: bool = True) -> None:
        with self._mutex:
            self._execute_one(cursor, sql, params, returning_rowid)

    def _execute_one(self, cursor: Cursor, sql: str, params, returning_rowid: bool) -> None:
        params = _bind(params if params is not None else ())
        statement = pg_dialect.translate(sql, pg_dialect.number_positions(params), bool(params),
                                         pg_dialect.text_positions(params), self.types_for(sql),
                                         pg_dialect.null_positions(params), pg_dialect.empty_positions(params))
        cursor._fill(None, [], -1)
        if statement.kind not in ("begin", "commit", "rollback"):
            self._traced(sql)
        if statement.kind not in ("read", "write", "ddl"):
            self._control(statement)
            return
        if statement.kind == "read":
            cursor._fill(*self._run(statement.sql, params, statement.aliases)[:2], -1)
            if self._scope is not None:
                self._scope.has_read = True
            return
        if statement.exists and self._exists(statement):
            return  # as SQLite: CREATE ... IF NOT EXISTS of something there takes no write lock
        if self._scope is None and self._implicit and statement.kind == "write":
            self._begin(Scope(exclusive=True))  # sqlite3's implicit transaction: it stays open until commit()
        if self._scope is None:
            self._begin(Scope(exclusive=True))
            try:
                self._write(cursor, statement, params, returning_rowid)
            except BaseException:
                self.rollback()
                raise
            self._end("COMMIT")
        else:
            self._write(cursor, statement, params, returning_rowid)

    def _write(self, cursor: Cursor, statement, params: tuple, returning_rowid: bool) -> None:
        scope = self._scope
        if scope.deferred:
            self._upgrade()
        if statement.kind == "ddl":
            if not self._scope.exclusive:
                self._lock_schema()
            if statement.exists and self._exists(statement):
                return  # another connection made it while this one waited for the lock
            self.backend._refuse_fenced(self)
            if statement.exists == "table":  # a database this connection opened as it is may have no schema yet
                self._run(f"CREATE SCHEMA IF NOT EXISTS {pg_dialect.SCHEMA}")
            self._run(statement.sql, params)
            self._forget()
            return
        sql, returns, advance = statement.sql, False, None
        if statement.name:
            columns, has_rowid, identity = self._table(statement.name)
            if statement.positional and columns:
                named = ", ".join(columns)
                sql = sql.replace(f"{statement.name} VALUES", f"{statement.name} ({named}) VALUES", 1)
            prefix = f"INSERT INTO {statement.name} SELECT * "
            if sql.startswith(prefix) and not {"ON", "RETURNING"} & set(sql.split()):
                named = ", ".join(columns)  # `*` also yields the source's rowid column, which SQLite would not copy
                sql = f"INSERT INTO {statement.name} ({named}) SELECT {named} FROM ({sql[len(prefix) - 9:]}) AS source"
            if identity and (identity in statement.columns or (statement.positional and identity in columns)):
                advance = identity
            returns = returning_rowid and has_rowid and not statement.returning
            if returns:
                sql = f"{sql}\n RETURNING {pg_dialect.ROWID} AS office_inserted"
        description, rows, rowcount = self._run(sql, params)
        if returns:
            if rows:
                cursor.lastrowid = rows[-1][0]
            description, rows = None, []
        if advance:  # ids were written out: the sequence must not hand them out again
            self._run(_ADVANCE.format(table=statement.name, column=advance), (statement.name.lower(), advance))
        cursor._fill(description, rows, rowcount)

    def _lock_schema(self) -> None:
        """The DDL lock, taken under a savepoint: a wait that runs out leaves the transaction usable."""
        psycopg = _driver()
        self._guarded_raw("SAVEPOINT office_ddl")
        try:
            self._raw(self._lock("pg_advisory_xact_lock", DDL_LOCK))
        except psycopg.errors.LockNotAvailable as exc:
            self._guarded_raw("ROLLBACK TO SAVEPOINT office_ddl; RELEASE SAVEPOINT office_ddl")
            raise LockBusy("database is locked: another transaction held the schema lock past this one's wait") from exc
        except psycopg.Error as exc:
            raise _translate_error(exc, self._pg.closed) from exc
        self._guarded_raw("RELEASE SAVEPOINT office_ddl")
        self._names.clear()  # another connection may have made something while this one waited

    def _table(self, name: str) -> tuple[tuple[str, ...], bool, str | None]:
        """(columns a positional INSERT fills, whether the table has a rowid column, its identity column)."""
        name = name.lower().strip('"')
        if name not in self._tables:
            if name not in self._shapes:
                self._shapes = self._read_shapes()
            self._tables[name] = self._shapes.get(name, ((), False, None))
        return self._tables[name]

    def _read_shapes(self) -> dict[str, tuple[tuple[str, ...], bool, str | None]]:
        """Every table's shape in one query: a transaction that writes several then asks the server once, not twice
        each. Another connection may change a table this one has not written, so the reading lasts one
        transaction; what was written from it stays, as sqlite3 keeps a schema it has used."""
        columns: dict[str, list[str]] = {}
        identities: dict[str, str] = {}
        for table, column, identity in self._run(_SHAPES)[1]:
            columns.setdefault(table, []).append(column)
            if identity:
                identities[table] = column
        return {table: (tuple(c for c in found if c != pg_dialect.ROWID), pg_dialect.ROWID in found,
                        identities.get(table)) for table, found in columns.items()}

    def types_for(self, sql: str) -> tuple:
        """The column types a statement's translation needs: only one that reads JSON compares by them."""
        return self._column_types() if "json_" in sql.lower() else ()

    def _column_types(self) -> tuple:
        if not self._types:
            self._types = tuple(tuple(row) for row in self._run(_TYPES)[1])
        return self._types

    def _exists(self, statement) -> bool:
        return statement.name.lower() in self.backend._catalog_names(self, statement.exists)

    # -- transactions

    def _control(self, statement) -> None:
        kind, scope = statement.kind, self._scope
        if kind == "begin":
            if scope is not None:
                raise sqlite3.OperationalError("cannot start a transaction within a transaction")
            if statement.immediate:
                self._begin(Scope(exclusive=True))
            else:
                self._guarded_raw("BEGIN ISOLATION LEVEL REPEATABLE READ")
                self._scope = Scope(deferred=True)
        elif kind in ("commit", "rollback"):
            if scope is None:
                raise sqlite3.OperationalError(f"cannot {kind} - no transaction is active")
            self._end(statement.sql)
        elif kind == "savepoint":
            if scope is None:
                self._begin(Scope(exclusive=True, opened_by_savepoint=True))
            self._guarded_raw(statement.sql)
            self._scope.savepoints.append(statement.name)
        else:
            if scope is None or statement.name not in scope.savepoints:
                raise sqlite3.OperationalError(f"no such savepoint: {statement.name}")
            self._guarded_raw(statement.sql)
            if kind == "rollback_to":
                self._forget()  # a column added since the savepoint is gone again
            last = len(scope.savepoints) - 1 - scope.savepoints[::-1].index(statement.name)
            del scope.savepoints[last + (kind == "rollback_to"):]
            if kind == "release" and scope.opened_by_savepoint and not scope.savepoints:
                self._end("COMMIT")

    def _guarded_raw(self, sql: str) -> None:
        psycopg = _driver()
        try:
            self._raw(sql)
        except psycopg.Error as exc:
            raise _translate_error(exc, self._pg.closed) from exc

    def _lock(self, function: str, key: str, cap: float | None = None, *, deadline: float | None = None) -> str:
        """The statements that take one advisory lock, waiting at most what is left of the wait."""
        wait = self._wait_ms() if deadline is None else max(1, int((deadline - time.monotonic()) * 1000))
        if cap is not None:
            wait = min(wait, int(cap * 1000))
        return f"{_lock_timeout(wait, local=not serializable())}; SELECT {function}({key})"

    def _take_locks(self, scope: Scope, deadline: float) -> str:
        """The statements that take `scope`'s locks in their fixed order. They go to the server as one message, so
        a transaction that holds the first lock never waits for its own process to be scheduled to ask for the next.
        """
        level = "" if serializable() else "_xact"
        exclusive, shared = f"pg_advisory{level}_lock", f"pg_advisory{level}_lock_shared"
        if scope.exclusive:
            return self._lock(exclusive, MACHINE_LOCK, QUEUE_SLICE, deadline=deadline)
        locks = [self._lock(shared, MACHINE_LOCK, deadline=deadline)]
        if scope.run_id is not None:
            locks.append(self._lock(exclusive, str(run_key(scope.run_id)), deadline=deadline))
        locks += [self._lock(exclusive, f"{RULE_LOCKS}, {storage_rules.ORDER.index(rule)}", deadline=deadline)
                  for rule in scope.rules]
        return "; ".join(locks)

    def _begin(self, scope: Scope) -> None:
        """Open a transaction holding `scope`'s locks, or raise LockBusy with nothing open."""
        psycopg = _driver()
        self._alive()
        deadline = self.lock_deadline if self.lock_deadline is not None else time.monotonic() + self.lock_wait
        started = time.monotonic()
        while True:
            try:
                if serializable():  # the locks come before the snapshot
                    self._raw(self._take_locks(scope, deadline))
                    self._raw(f"BEGIN ISOLATION LEVEL SERIALIZABLE; {_rest_of_wait(deadline)}")
                else:
                    locks = self._take_locks(scope, deadline)
                    self._raw(f"BEGIN ISOLATION LEVEL READ COMMITTED; {locks}; {_rest_of_wait(deadline)}")
                break
            except psycopg.errors.LockNotAvailable as exc:
                self._abandon()
                if scope.exclusive and time.monotonic() < deadline:
                    # Stepped out of the queue so the transactions it was holding back can run; try again.
                    time.sleep(min(random.uniform(0.02, 0.1), max(0.0, deadline - time.monotonic())))
                    continue
                what = ("the machine-wide lock" if scope.exclusive else f"the locks of run {scope.run_id}"
                        if scope.run_id is not None else f"the {', '.join(scope.rules)} lock")
                raise LockBusy(f"database is locked: gave up after {time.monotonic() - started:.1f} s waiting for "
                               f"{what}; nothing was written") from exc
            except psycopg.Error as exc:
                error = _translate_error(exc, self._pg.closed)
                self._abandon()
                raise error from exc
            except BaseException:
                self._abandon()
                raise
        self._scope = scope
        self._traced("BEGIN IMMEDIATE")

    def _abandon(self) -> None:
        """Drop a transaction that did not get going, and any session lock it took."""
        with suppress(Exception):
            if not self._pg.closed:
                self._pg.execute("ROLLBACK")
                if serializable():
                    self._pg.execute("SELECT pg_advisory_unlock_all()")

    def _upgrade(self) -> None:
        """The first write of a plain BEGIN. Once it has read, its snapshot may be stale, and SQLite refuses to
        write from a stale snapshot; here every such write is refused."""
        if self._scope.has_read:
            raise sqlite3.OperationalError("database is locked: a read transaction cannot write; "
                                           "start it with BEGIN IMMEDIATE")
        savepoints = self._scope.savepoints
        self._end("ROLLBACK")
        try:
            self._begin(Scope(exclusive=True, savepoints=savepoints))
        except sqlite3.Error:  # as SQLite: a write that could not lock leaves the transaction open
            self._guarded_raw("BEGIN ISOLATION LEVEL REPEATABLE READ")
            self._scope = Scope(deferred=True, savepoints=savepoints)
            raise
        finally:
            if self._scope is not None:
                for name in savepoints:
                    self._guarded_raw(f"SAVEPOINT {name}")

    def _end(self, how: str) -> None:
        psycopg = _driver()
        scope, self._scope = self._scope, None
        self._names.clear()
        self._shapes = {}
        if how != "COMMIT":
            self._forget()
        if self._pg.closed:
            if how == "COMMIT" and not scope.deferred:
                raise sqlite3.OperationalError("the Postgres connection was lost before COMMIT; nothing was committed")
            return
        try:
            if how == "COMMIT" and self._pg.info.transaction_status == psycopg.pq.TransactionStatus.INERROR:
                self._pg.execute("ROLLBACK")  # Postgres answers COMMIT here by rolling back, and reports success
                raise sqlite3.OperationalError("the transaction had already failed; nothing was committed")
            self._pg.execute(how)
            self._traced(how)
        except psycopg.Error as exc:
            if how == "COMMIT" and self._pg.closed and not scope.deferred:
                raise sqlite3.OperationalError(
                    "the Postgres connection was lost during COMMIT: it may or may not have committed, "
                    "so check before running the command again") from exc
            raise _translate_error(exc, self._pg.closed) from exc
        finally:
            if serializable() and not self._pg.closed:
                self._pg.execute("SELECT pg_advisory_unlock_all()")


def _lock_timeout(wait: int, *, local: bool) -> str:
    """Sets lock_timeout to what the earlier statements of the same message left of `wait` milliseconds, so that a
    message taking several locks waits no longer in all than one taking one."""
    left = f"{wait} - (extract(epoch FROM clock_timestamp() - statement_timestamp()) * 1000)::int"
    return f"SELECT set_config('lock_timeout', greatest(1, {left})::text, {'true' if local else 'false'})"


def _rest_of_wait(deadline: float) -> str:
    """What is left of the wait also bounds the row and table locks a transaction's statements take."""
    return _lock_timeout(max(1, int((deadline - time.monotonic()) * 1000)), local=True)


def _within(connect, seconds: float):
    """`connect()`, or OperationalError after `seconds`: libpq's own timeout cannot go below 2 s."""
    box: dict = {}
    guard, done = threading.Lock(), threading.Event()

    def work() -> None:
        try:
            con = connect()
            with guard:
                if box.get("abandoned"):
                    con.close()
                else:
                    box["con"] = con
        except BaseException as exc:  # handed to the caller's thread
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=work, name="office-pg-connect", daemon=True).start()
    done.wait(seconds)
    with guard:
        if "con" in box:
            return box["con"]
        box["abandoned"] = True
    if "error" in box:
        raise box["error"]
    raise sqlite3.OperationalError(f"unable to open database: no answer from Postgres within {seconds:.1f} s")


# ------------------------------------------------------------------ backend

# The names in Office's schema, one SELECT for each kind: (kind, name, owning table).
_NAMES = {
    "table": f"""
SELECT 'table' AS kind, c.relname AS name, c.relname AS owner FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = '{pg_dialect.SCHEMA}' AND c.relkind = 'r'
""",
    "column": f"""
SELECT 'column', a.attname, c.relname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = '{pg_dialect.SCHEMA}' AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
""",
    "index": f"""
SELECT 'index', i.relname, t.relname FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid
  JOIN pg_class t ON t.oid = x.indrelid JOIN pg_namespace n ON n.oid = t.relnamespace
  WHERE n.nspname = '{pg_dialect.SCHEMA}'
    AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = x.indexrelid)
""",
    "trigger": f"""
SELECT 'trigger', g.tgname, c.relname FROM pg_trigger g JOIN pg_class c ON c.oid = g.tgrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = '{pg_dialect.SCHEMA}' AND NOT g.tgisinternal
""",
    "function": f"""
SELECT 'function', p.proname, '' FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname = '{pg_dialect.SCHEMA}'
""",
}
_CATALOG = "UNION ALL".join(_NAMES.values())

_TYPES = f"""
SELECT c.relname, a.attname, t.typcategory = 'N' FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_type t ON t.oid = a.atttypid
WHERE n.nspname = '{pg_dialect.SCHEMA}' AND c.relkind IN ('r', 'v') AND a.attnum > 0 AND NOT a.attisdropped
"""

_SHAPES = f"""
SELECT c.relname, a.attname, a.attidentity <> '' FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = '{pg_dialect.SCHEMA}' AND c.relkind IN ('r', 'v', 'p') AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY c.relname, a.attnum
"""

_ADVANCE = """
SELECT setval(s.seq, s.top) FROM
  (SELECT pg_get_serial_sequence(%s, %s)::regclass AS seq, (SELECT max({column}) FROM {table}) AS top) AS s
WHERE s.top > coalesce(pg_sequence_last_value(s.seq), 0)
"""

_HOLDERS = """
SELECT a.pid, a.application_name, extract(epoch FROM a.xact_start)::float8 AS since,
       extract(epoch FROM clock_timestamp())::float8 AS now
FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.locktype = 'advisory' AND l.granted AND l.mode = 'ExclusiveLock' AND l.pid <> pg_backend_pid()
  AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
ORDER BY a.xact_start NULLS LAST
"""


def _state_name(holders: list | None) -> str:
    return "missing" if holders is None else ("held" if holders else "free")


def _holder(row) -> tuple[dict, float]:
    parts = row["application_name"].split(":", 2)
    ours = len(parts) == 3 and parts[0] == "office" and parts[1].isdigit()
    since = row["since"] if row["since"] is not None else row["now"]
    holder = {"pid": int(parts[1]) if ours else row["pid"], "argv": parts[2] if ours else "",
              "started_at": datetime.fromtimestamp(since, timezone.utc).isoformat(timespec="seconds")}
    return holder, max(0.0, row["now"] - since)


class PostgresBackend(Backend):
    name = "postgres"

    def __init__(self, config: dict):
        self.config = config

    # -- opening

    def connect(self, db_path: Path, *, busy_timeout: float | None):
        return Connection(self, db_path, budget=busy_timeout)

    def connect_plain(self, db_path: Path, *, timeout: float, isolation_level: str | None, check_same_thread: bool):
        return Connection(self, db_path, lock_wait=timeout, implicit=isolation_level is not None)

    def connect_readonly(self, db_path: Path, *, timeout: float, check_same_thread: bool):
        return Connection(self, db_path, lock_wait=timeout, readonly=True)

    def backup(self, db_path: Path, dest: Path) -> None:
        from office.storage import backup
        backup.pg_dump(self.config, Path(dest))

    # -- transactions

    @contextmanager
    def write_transaction(self, con, *, run_id: str | None, rules: tuple) -> Iterator[None]:
        con._begin(scope_for(run_id, rules))
        try:
            yield
        except BaseException:
            with suppress(sqlite3.Error):  # the caller's error is the one to report
                con.rollback()
            raise
        else:
            if con._scope is None:
                raise sqlite3.OperationalError("cannot commit - no transaction is active")
            con.commit()

    def check_nested(self, con, run_id: str | None, rules: tuple) -> None:
        held = con._scope
        if held is None or held.exclusive or held.deferred:
            return  # a deferred transaction takes the machine lock at its first write, or refuses it
        wanted = scope_for(run_id, rules)
        if not wanted.exclusive and wanted.run_id == held.run_id and set(wanted.rules) <= set(held.rules):
            return
        raise UncoveredScope(
            f"a nested transaction for run {run_id} with rules {list(wanted.rules)} is not covered by the outer "
            f"one for run {held.run_id} with rules {list(held.rules)}; widen the outer scope")

    @contextmanager
    def bounded(self, con, wait: float) -> Iterator[None]:
        held, ends = con.lock_deadline, time.monotonic() + wait
        con.lock_deadline = ends if held is None else min(held, ends)
        try:
            yield
        finally:
            con.lock_deadline = held

    # -- schema and catalog

    def migrate(self, con) -> None:
        from office import db
        if schema.schema_version(con) >= schema.SCHEMA_VERSION and not self.drifted(con):
            return
        if con.lock_deadline is not None:
            return  # a budgeted connection (a hook's) never takes the migration's lock
        self._refuse_fenced(con)
        with db.transaction(con):  # machine-wide, so concurrent first opens take turns
            if schema.schema_version(con) >= schema.SCHEMA_VERSION and not self.drifted(con):
                return
            con._run(f"CREATE SCHEMA IF NOT EXISTS {pg_dialect.SCHEMA}")
            for statements in pg_dialect.FUNCTIONS.values():
                for statement in statements:
                    con._run(statement)
            for stmt in schema.statements(schema.LEGACY_DDL + schema.OFFICE_DDL):
                con.execute(stmt)
            for table, columns in schema.SHARED_COLUMNS.items():
                have = self.column_names(con, table)
                for col in columns:
                    if col.split()[0] not in have:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
            for trigger in (schema.TRIGGERS,) + schema.DISCOVERY_TRIGGERS + schema.HYDROGEN_TRIGGERS:
                con.execute(trigger)
            for index in schema.INDEXES:
                con.execute(index)
            schema.repair_historical_plan_review_routes(con)
            # Never lower a stamp a newer runtime wrote.
            con.execute("INSERT INTO schema_meta(key, value) VALUES('office_schema', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (str(max(schema.SCHEMA_VERSION, schema.schema_version(con))),))

    def _refuse_fenced(self, con) -> None:
        """A schema holding the fence mark was moved away: creating a table in it would take writes nobody reads."""
        if "office_fence" in self.table_names(con):
            raise StorageError("this database is being moved, or was moved, to SQLite", next_step="run the command again")

    def _catalog(self, con) -> dict[str, list[tuple[str, str]]]:
        found: dict[str, list[tuple[str, str]]] = {k: [] for k in ("table", "column", "index", "trigger", "function")}
        for kind, name, owner in con._run(_CATALOG)[1]:
            found[kind].append((name, owner))
        return found

    def _named(self, con, kind: str) -> list[tuple[str, str]]:
        """(name, owning table) of one kind. A transaction that shares the database with others reads a kind once:
        the shared machine lock keeps a move or a migration out until it ends, and its own schema changes drop what it
        read. A machine-wide one may be the move itself, which changes the schema past this connection's statements,
        so it reads every time."""
        keep = con._scope is not None and not con._scope.deferred and not con._scope.exclusive
        if keep and kind in con._names:
            return con._names[kind]
        found = [(name, owner) for _, name, owner in con._run(_NAMES[kind])[1]]
        if keep:
            con._names[kind] = found
        return found

    def _catalog_names(self, con, kind: str) -> set[str]:
        return {name for name, _ in self._named(con, kind)}

    def _columns(self, con, table: str) -> list[str]:
        """Every column in table order, the rowid column included."""
        return [row[0] for row in con._run(
            "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 "
            "AND NOT a.attisdropped ORDER BY a.attnum", (f"{pg_dialect.SCHEMA}.{table}",))[1]]

    def drifted(self, con) -> bool:
        found = self._catalog(con)
        names = {kind: {name for name, _ in rows} for kind, rows in found.items()}
        if not names["table"].issuperset(schema._TABLES) or not names["index"].issuperset(schema._ROUTE_INDEXES):
            return True
        if not names["trigger"].issuperset(schema._ROUTE_TRIGGERS | {"findings_dispatch_fk"}):
            return True
        if not names["function"].issuperset(pg_dialect.FUNCTIONS):
            return True
        columns = {(owner, name) for name, owner in found["column"]}
        return any((table, col.split()[0]) not in columns
                   for table, cols in schema.SHARED_COLUMNS.items() for col in cols)

    def table_names(self, con) -> set[str]:
        return self._catalog_names(con, "table")

    def column_names(self, con, table: str) -> set[str]:
        return set(self._columns(con, table.lower())) - {pg_dialect.ROWID}

    def index_names(self, con, table: str | None = None) -> set[str]:
        return {name for name, owner in self._named(con, "index") if table is None or owner == table.lower()}

    # -- diagnostics

    def data_version(self, con) -> int:
        snapshot = con._run("SELECT pg_current_snapshot()::text")[1][0][0]  # moves when a write commits
        return int.from_bytes(hashlib.sha256(snapshot.encode()).digest()[:7], "big")

    def describe(self, con) -> str:
        version = con._run("SHOW server_version")[1][0][0].split()[0]
        return f"postgres {version}, database {self.config['database']}"

    def integrity_check(self, con) -> list[str]:
        return ["schema objects are missing"] if self.drifted(con) else ["ok"]

    def _holders(self, db_path: Path) -> list | None:
        """The transactions holding a write lock, oldest first; None when the database does not exist."""
        try:
            con = Connection(self, db_path, readonly=True)
        except sqlite3.OperationalError as exc:
            if f'database "{self.config["database"]}" does not exist' in str(exc):
                return None
            raise
        try:
            return con._run(_HOLDERS)[1]
        finally:
            con.close()

    def lock_state(self, db_path: Path) -> str:
        return _state_name(self._holders(db_path))

    def inspect_lock(self, db_path: Path, now: float) -> dict:
        holders = self._holders(db_path)
        holder, held_seconds = _holder(holders[0]) if holders else (None, None)
        return {"database": str(db_path), "lock": _state_name(holders), "holder": holder, "held_seconds": held_seconds,
                "stale_record": None}

    def lock_holders(self, db_path: Path) -> list[dict]:
        """One report for every transaction holding a write lock: several runs write at once here."""
        reports = []
        for row in self._holders(db_path) or ():
            holder, held_seconds = _holder(row)
            reports.append({"lock": "held", "holder": holder, "held_seconds": held_seconds})
        return reports
