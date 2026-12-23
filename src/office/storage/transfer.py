"""Copying every row between the two engines, and proving the copy: rows, checksums and sequence positions.

A `Side` reads one open database. A manifest is `{table: {rows, sha256, position}}`. The checksum covers the
column names and every value of every row in rowid order, the rowid included, and tells 1 from 1.0 and '1'.
`position` is the last id an AUTOINCREMENT table handed out, and None for every other table.
"""
from __future__ import annotations

import hashlib

from office.storage import StorageError, pg_dialect

FENCE = "office_fence"  # marks a database whose rows moved away
MOVE_MARK = "office_move"  # marks a copy whose move has not switched yet
STRAYS = "office_stray_ddl"  # the SQLite text of tables this release's schema does not create
INTERNAL = frozenset({"sqlite_sequence", FENCE, MOVE_MARK, STRAYS})

_BATCH = 500
_PG_TYPES = {"bigint": "INTEGER", "double precision": "REAL", "text": "TEXT", "bytea": "BLOB"}


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def create_all(con) -> None:
    """Every table this release can create, the lazily created ones included: a move copies them all, and a
    fence must cover each, so that no held connection can create one afterwards."""
    from office import db, economics, route_learning, route_override
    db.migrate(con)
    route_learning.ensure_schema(con)
    economics.ensure_schema(con)
    route_override.ensure_schema(con)
    con.execute("CREATE TABLE IF NOT EXISTS route_cooldown_resets(route TEXT PRIMARY KEY)")  # cooldowns.bench


class SqliteSide:
    def __init__(self, con):
        self.con = con

    def tables(self) -> list[str]:
        rows = self.con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite\\_%' "
                                "ESCAPE '\\'")
        return sorted(row[0] for row in rows if row[0] not in INTERNAL)

    def columns(self, table: str) -> dict[str, str]:
        """{name: declared type} in table order."""
        return {row[1].lower(): row[2] for row in self.con.execute(f"PRAGMA table_info({quote(table)})")}

    def rows(self, table: str, columns: list[str]):
        names = ", ".join(quote(c) for c in columns)
        cur = self.con.cursor()
        cur.row_factory = None
        return cur.execute(f"SELECT rowid, {names} FROM {quote(table)} ORDER BY rowid")

    def position(self, table: str) -> int | None:
        sql = self.con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
        if "AUTOINCREMENT" not in sql.upper():
            return None
        used = self.con.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        top = self.con.execute(f"SELECT max(rowid) FROM {quote(table)}").fetchone()[0]
        return max(used[0] if used else 0, top or 0)


class PgSide:
    """`con` is a `postgres.Connection` inside a transaction."""

    def __init__(self, con):
        self.con = con

    def _query(self, sql: str, params: tuple = ()) -> list:
        return self.con._alive().execute(sql, params or None).fetchall()

    def tables(self) -> list[str]:
        rows = self._query("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                           "WHERE n.nspname = %s AND c.relkind = 'r'", (pg_dialect.SCHEMA,))
        return sorted(row[0] for row in rows if row[0] not in INTERNAL)

    def _attributes(self, table: str) -> list:
        return self._query(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attidentity, a.attgenerated "
            "FROM pg_attribute a WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY a.attnum", (f"{pg_dialect.SCHEMA}.{quote(table.lower())}",))

    def columns(self, table: str) -> dict[str, str]:
        return {name: _PG_TYPES.get(kind, "TEXT") for name, kind, _, _ in self._attributes(table)
                if name != pg_dialect.ROWID}

    def lock_writes(self) -> None:
        """Until the transaction ends no session writes a row of these tables. An advisory lock binds only
        Office; a table lock binds every session. Reads go on."""
        if tables := self.tables():
            names = ", ".join(f"{pg_dialect.SCHEMA}.{quote(table)}" for table in tables)
            self.con._guarded_raw(f"LOCK TABLE {names} IN EXCLUSIVE MODE")

    def writable_rowid(self, table: str) -> bool:
        """False when the rowid column is computed from an INTEGER PRIMARY KEY."""
        return any(name == pg_dialect.ROWID and not generated for name, _, _, generated in self._attributes(table))

    def identity_key(self, table: str) -> str | None:
        return next((name for name, _, identity, _ in self._attributes(table)
                     if identity and name != pg_dialect.ROWID), None)

    def rows(self, table: str, columns: list[str]):
        names = ", ".join(quote(c) for c in columns)
        with self.con._alive().cursor(name="office_rows") as cur:  # streamed: a table can be large
            cur.itersize = _BATCH
            cur.execute(f"SELECT {pg_dialect.ROWID}, {names} FROM {pg_dialect.SCHEMA}.{quote(table)} "
                        f"ORDER BY {pg_dialect.ROWID}")
            yield from cur

    def position(self, table: str) -> int | None:
        key = self.identity_key(table)
        if key is None:
            return None
        relation = f"{pg_dialect.SCHEMA}.{quote(table)}"
        return self._query(f"SELECT greatest(coalesce(pg_sequence_last_value(pg_get_serial_sequence(%s, %s)"
                           f"::regclass), 0), coalesce((SELECT max({quote(key)}) FROM {relation}), 0))",
                           (relation, key))[0][0]


def table_manifest(side, table: str) -> dict:
    columns = sorted(side.columns(table))
    digest, count = hashlib.sha256(repr(columns).encode()), 0
    for row in side.rows(table, columns):
        digest.update(repr(tuple(row)).encode("utf-8", "surrogatepass") + b"\n")
        count += 1
    return {"rows": count, "sha256": digest.hexdigest(), "position": side.position(table)}


def manifest(side) -> dict[str, dict]:
    return {table: table_manifest(side, table) for table in side.tables()}


def differences(expected: dict, actual: dict) -> list[str]:
    """What `actual` lacks or holds differently, one line a table; empty when the two are equal."""
    out = []
    for table in sorted(set(expected) | set(actual)):
        a, b = expected.get(table), actual.get(table)
        if a == b:
            continue
        if a is None or b is None:
            out.append(f"{table}: {'not expected' if a is None else 'missing'}")
        else:
            out.append(f"{table}: " + ", ".join(f"{key} {a[key]} != {b[key]}" for key in a if a[key] != b[key]))
    return out


def sqlite_to_pg(source: SqliteSide, pg, *, midway=lambda: None) -> None:
    """Replace every row of the target's Office schema with the source's. `pg` is inside the machine-wide
    transaction and already holds the schema, so a failure leaves nothing behind."""
    target = PgSide(pg)
    raw = pg._alive()
    tables = source.tables()
    have = set(target.tables())
    for table in tables:
        if table.lower() not in have:  # a table this release's schema does not create
            sql = source.con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                                     (table,)).fetchone()[0]
            pg.execute(sql)
            raw.execute(f"CREATE TABLE IF NOT EXISTS {pg_dialect.SCHEMA}.{STRAYS}(name text PRIMARY KEY, sql text)")
            raw.execute(f"INSERT INTO {pg_dialect.SCHEMA}.{STRAYS} VALUES(%s, %s)", (table.lower(), sql))
        known = target.columns(table)
        for name, kind in source.columns(table).items():
            if name not in known:
                pg.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    everything = target.tables()
    for table in everything:  # rows are copied as they are, so no trigger may refuse or rewrite one
        raw.execute(f"ALTER TABLE {pg_dialect.SCHEMA}.{quote(table)} DISABLE TRIGGER USER")
        raw.execute(f"DELETE FROM {pg_dialect.SCHEMA}.{quote(table)}")
    for number, table in enumerate(tables):
        if number == len(tables) // 2:
            midway()
        _copy_in(source, target, raw, table)
    for table in everything:
        raw.execute(f"ALTER TABLE {pg_dialect.SCHEMA}.{quote(table)} ENABLE TRIGGER USER")


def _copy_in(source: SqliteSide, target: PgSide, raw, table: str) -> None:
    import psycopg
    name = table.lower()
    columns = list(source.columns(table))
    rowid = target.writable_rowid(name)
    named = ([pg_dialect.ROWID] if rowid else []) + columns
    relation = f"{pg_dialect.SCHEMA}.{quote(name)}"
    top = 0
    try:
        with raw.cursor().copy(f"COPY {relation} ({', '.join(map(quote, named))}) FROM STDIN") as copy:
            for row in source.rows(table, columns):
                top = max(top, row[0])
                copy.write_row(row if rowid else row[1:])
    except (psycopg.Error, ValueError, TypeError) as exc:
        raise StorageError(f"table {name} holds a value Postgres cannot take: {str(exc).splitlines()[0]}") from exc
    # The next insert must not reuse an id that was copied or once handed out.
    sequences = [(pg_dialect.ROWID, top)] if rowid else []
    if (key := target.identity_key(name)) is not None:
        sequences.append((key, source.position(table) or 0))
    for column, value in sequences:
        if value > 0:
            raw.execute("SELECT setval(pg_get_serial_sequence(%s, %s)::regclass, %s)", (relation, column, value))


def pg_to_sqlite(source: PgSide, con, *, midway=lambda: None) -> None:
    """Fill the SQLite database `con`, which holds the schema and nothing anyone uses yet."""
    target = SqliteSide(con)
    tables = source.tables()
    have = {t.lower() for t in target.tables()}
    strays = [t for t in tables if t not in have]
    if strays:
        known = dict(source._query(f"SELECT name, sql FROM {pg_dialect.SCHEMA}.{STRAYS}")) if source._query(
            "SELECT to_regclass(%s) IS NOT NULL", (f"{pg_dialect.SCHEMA}.{STRAYS}",))[0][0] else {}
        if unknown := [t for t in strays if t not in known]:
            raise StorageError(f"Postgres holds tables this release cannot create in SQLite: {', '.join(unknown)}")
        for table in strays:
            con.execute(known[table])
    for table in tables:
        present = target.columns(table)
        for name, kind in source.columns(table).items():
            if name not in present:
                con.execute(f"ALTER TABLE {quote(table)} ADD COLUMN {quote(name)} {kind}")
    triggers = con.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'").fetchall()
    for name, _ in triggers:
        con.execute(f"DROP TRIGGER {quote(name)}")
    con.execute("BEGIN")
    for table in target.tables():
        con.execute(f"DELETE FROM {quote(table)}")
    for number, table in enumerate(tables):
        if number == len(tables) // 2:
            midway()
        columns = list(source.columns(table))
        # A computed rowid is the INTEGER PRIMARY KEY itself, which is among the columns.
        rowid = source.writable_rowid(table)
        named = (["rowid"] if rowid else []) + [quote(c) for c in columns]
        rows = source.rows(table, columns)
        con.executemany(f"INSERT INTO {quote(table)}({', '.join(named)}) VALUES({', '.join('?' * len(named))})",
                        rows if rowid else (row[1:] for row in rows))
        if (position := source.position(table)) is not None:
            con.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
            if position:
                con.execute("INSERT INTO sqlite_sequence(name, seq) VALUES(?, ?)", (table, position))
    con.execute("COMMIT")
    for _, sql in triggers:
        con.execute(sql)
