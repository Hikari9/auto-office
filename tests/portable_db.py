"""What a test needs from a database that only one engine spells its own way. SQLite's catalog, PRAGMAs and
`iterdump` have no Postgres form, so a test that uses one for setup or comparison asks here instead."""
from __future__ import annotations

from office import db


def is_sqlite(con) -> bool:
    backend = getattr(con, "backend", None)  # a plain sqlite3 connection has none
    return backend is None or backend.name == "sqlite"


def foreign_keys_off(con) -> None:
    """Let a test insert only the rows it reads. Postgres has no foreign keys in this schema to turn off."""
    if is_sqlite(con):
        con.execute("PRAGMA foreign_keys=OFF")


def dump(con) -> str:
    """Every row of every table, in a fixed order: equal before and after a command that wrote nothing."""
    if is_sqlite(con):
        return "\n".join(con.iterdump())
    lines = []
    for table in sorted(db.table_names(con)):
        rows = sorted(repr(tuple(row)) for row in con.execute(f"SELECT * FROM {table}"))
        lines.extend(f"{table} {row}" for row in rows)
    return "\n".join(lines)


def drop_trigger(con, name: str, table: str) -> None:
    """SQLite names a trigger alone; Postgres needs its table."""
    on = "" if is_sqlite(con) else f" ON {table}"
    con.execute(f"DROP TRIGGER {name}{on}")
