"""`office db query`: one read-only statement in SQLite's SQL, on either engine, as JSON.

Outside tools rely on this shape, so it is pinned by a contract test:

    {"ok": true, "columns": [name, ...], "rows": [[value, ...], ...]}
    {"ok": false, "error": {"code": code, "message": text}}

A value is null, a number, a string or {"base64": text} for a blob; a float JSON cannot hold is its name as a
string. Exit codes: 0 answered; 1 the statement failed or tried to write (`query-failed`, `read-only`); 2 not one
statement (`usage`); 3 the database cannot be opened (`unavailable`).
"""
from __future__ import annotations

import base64
import math
import sqlite3
from contextlib import closing
from pathlib import Path

from office.storage import StorageError, active, pg_dialect

EXIT_CODES = {"query-failed": 1, "read-only": 1, "usage": 2, "unavailable": 3}
STATEMENT_TIMEOUT_MS = 60_000
_READS = ("SELECT", "WITH", "VALUES", "EXPLAIN")
# Everything a read needs. PRAGMA, ATTACH and every write are absent, so the authorizer denies them.
_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
            getattr(sqlite3, "SQLITE_RECURSIVE", 33)}


class QueryError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def check(sql: str) -> None:
    """One statement that starts like a read. The engine is what enforces that it cannot write."""
    tokens = pg_dialect.tokenize(sql)
    while tokens and tokens[-1].text == ";":
        tokens.pop()
    if not tokens:
        raise QueryError("usage", "no statement was given")
    if any(t.text == ";" for t in tokens):
        raise QueryError("usage", "one statement at a time")
    first = next((t.upper for t in tokens if t.text != "("), "")
    if first not in _READS:
        raise QueryError("read-only", f"only a read is run here, not {first or tokens[0].text}")


def _value(value):
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"base64": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (list, tuple)):  # a Postgres array, or a selected JSON value
        return [_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _value(item) for key, item in value.items()}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)  # a Postgres type SQLite has not: a timestamp, an interval


def run(db_path: Path, sql: str) -> dict:
    """{"columns": [...], "rows": [[...]]}, or QueryError."""
    check(sql)
    try:
        backend = active(db_path)
        if backend.name == "sqlite" and not Path(db_path).is_file():
            raise QueryError("unavailable", f"there is no database at {db_path}")
        con = backend.connect_readonly(Path(db_path), timeout=30, check_same_thread=True)
    except (StorageError, sqlite3.Error) as exc:
        raise QueryError("unavailable", str(exc)) from exc
    with closing(con):
        columns, rows = (_postgres if backend.name == "postgres" else _sqlite)(con, sql)
    return {"columns": columns, "rows": [[_value(v) for v in row] for row in rows]}


def _sqlite(con, sql: str) -> tuple[list, list]:
    con.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in _ALLOWED else sqlite3.SQLITE_DENY)
    try:
        cur = con.execute(sql)
        return [c[0] for c in cur.description or ()], [tuple(row) for row in cur.fetchall()]
    except (sqlite3.Error, sqlite3.Warning, OverflowError) as exc:
        message = str(exc)
        read_only = "not authorized" in message or "readonly" in message or "prohibited" in message
        raise QueryError("read-only" if read_only else "query-failed", message) from exc


def _sqlite_names(sql: str, names: list) -> list:
    """`names` as SQLite would give them. A `*` stands for several columns, so items are matched from the front up
    to the first one and from the back after the last."""
    items = pg_dialect.result_names(sql)
    stars = [i for i, name in enumerate(items) if name is None]
    head = items[:stars[0]] if stars else items
    tail = items[stars[-1] + 1:] if stars else []
    for at, name in [*enumerate(head), *enumerate(tail, len(names) - len(tail))]:
        if name and 0 <= at < len(names):
            names[at] = name
    return names


def _postgres(con, sql: str) -> tuple[list, list]:
    import psycopg
    try:
        statement = pg_dialect.translate(sql, types=con.types_for(sql))
    except Exception as exc:  # noqa: BLE001 - text the translator cannot read is text the caller must change
        raise QueryError("query-failed", str(exc)) from exc
    raw = con._alive()
    try:
        raw.execute(f"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; "
                    f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
        # A server-side prepared statement: the server itself refuses a second command in the text.
        with psycopg.Cursor(raw) as cur:
            cur.execute(statement.sql, prepare=True)
            written = dict(statement.aliases)
            names = _sqlite_names(sql, [written.get(c.name, c.name) for c in cur.description or ()])
            rows = cur.fetchall() if cur.description else []
        raw.execute("ROLLBACK")
    except psycopg.errors.ReadOnlySqlTransaction as exc:
        raise QueryError("read-only", exc.diag.message_primary or str(exc)) from exc
    except psycopg.Error as exc:
        raise QueryError("query-failed", exc.diag.message_primary or str(exc).strip()) from exc
    keep = [i for i, name in enumerate(names) if name != pg_dialect.ROWID]
    return [names[i] for i in keep], [[row[i] for i in keep] for row in rows]
