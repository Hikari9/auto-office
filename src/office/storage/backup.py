"""`office db backup`: a SQLite copy or a Postgres dump, with a manifest of what it holds.

`verify` restores a backup into a throwaway database and compares counts and checksums with that manifest. A
Postgres backup is restored into a database made for the check and dropped after it, which needs a role that may
create databases: the server's administrator, never Office's own role.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from office.storage import StorageError, active, pg_dialect, pgtools, transfer

MANIFEST_SUFFIX = ".manifest.json"


def stamp() -> str:
    """Sortable, unique, and a plain part of a file name or a schema name."""
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "_" + uuid.uuid4().hex[:6]


def default_path(db_path: Path, backend: str) -> Path:
    suffix = "dump" if backend == "postgres" else "sqlite"
    return Path(db_path).resolve().parent / "backups" / f"runs-{stamp()}.{suffix}"


def manifest_path(file: Path) -> Path:
    return file.with_name(file.name + MANIFEST_SUFFIX)


def server_major(con) -> int:
    """`con` is a psycopg connection."""
    return con.info.server_version // 10000


def _open_copy(file: Path):
    con = sqlite3.connect(f"{file.resolve().as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def write_manifest(file: Path, backend: str, tables: dict, server: dict | None = None) -> None:
    record = {"backend": backend, "tables": tables, **({"server": server} if server else {})}
    manifest_path(file).write_text(json.dumps(record, indent=1, sort_keys=True), encoding="utf-8")


def sqlite_counts(file: Path) -> dict[str, int]:
    """Rows per table as a SQLite copy itself holds them, read by opening it."""
    with closing(_open_copy(file)) as con:
        return {table: con.execute(f"SELECT COUNT(*) FROM {transfer.quote(table)}").fetchone()[0]
                for table in transfer.SqliteSide(con).tables()}


def pg_dump(config: dict, dest: Path) -> dict:
    """Dump the Office schema and return the manifest of the very snapshot the dump holds."""
    from office.storage.postgres import Connection, PostgresBackend
    con = Connection(PostgresBackend(config), dest, readonly=True)
    try:
        raw = con._alive()
        raw.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        snapshot = raw.execute("SELECT pg_export_snapshot()").fetchone()[0]
        expected = transfer.manifest(transfer.PgSide(con))
        pgtools.run("pg_dump", server_major(raw), config,
                    ["-d", config["database"], "-n", pg_dialect.SCHEMA, "-Fc", f"--snapshot={snapshot}",
                     "-f", str(dest)])
        raw.execute("COMMIT")
    finally:
        con.close()
    return expected


def dumped_counts(config: dict, file: Path) -> dict[str, int]:
    """Rows per table as the dump itself holds them, read by opening it."""
    with closing(pgtools.connect(config)) as con:
        major = server_major(con)
    counts: dict[str, int] = {}
    table = None
    for line in pgtools.lines("pg_restore", major, config, ["--data-only", "-f", "-", str(file)]):
        if table is None:
            if line.startswith(f"COPY {pg_dialect.SCHEMA}.") and line.endswith(" FROM stdin;"):
                table = line.split()[1].split(".", 1)[1].strip('"')
                counts[table] = 0
        elif line == "\\.":
            table = None
        else:
            counts[table] += 1  # the COPY text format escapes newlines, so a line is a row
    return {name: rows for name, rows in counts.items() if name not in transfer.INTERNAL}


def create(db_path: Path, dest: Path | None = None) -> dict:
    """Back up the active database: {file, backend, tables}. The manifest is written beside the file."""
    backend = active(db_path)
    file = Path(dest) if dest else default_path(db_path, backend.name)
    if file.exists():
        raise StorageError(f"{file} exists already; a backup never overwrites a file")
    if backend.name == "sqlite" and not Path(db_path).is_file():
        raise StorageError(f"there is no database at {db_path}")
    file.parent.mkdir(parents=True, exist_ok=True)
    if backend.name == "postgres":
        tables = pg_dump(backend.config, file)
    else:
        backend.backup(db_path, file)
        with closing(_open_copy(file)) as con:  # the copy is one consistent snapshot: describe what it holds
            tables = transfer.manifest(transfer.SqliteSide(con))
    write_manifest(file, backend.name, tables, backend.config if backend.name == "postgres" else None)
    return {"file": str(file), "backend": backend.name, "tables": tables}


def verify(file: Path, *, admin_user: str | None = None) -> dict:
    """Restore `file` into a throwaway database and compare it with its manifest: {file, backend, tables, differences}."""
    file = Path(file)
    try:
        record = json.loads(manifest_path(file).read_text(encoding="utf-8"))
        backend, expected = record["backend"], record["tables"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StorageError(f"{manifest_path(file)} cannot be read ({exc})") from exc
    if not file.is_file():
        raise StorageError(f"there is no backup at {file}")
    try:
        restored = _restore_pg(record["server"], file, admin_user) if backend == "postgres" else _restore_sqlite(file)
    except sqlite3.DatabaseError as exc:
        raise StorageError(f"{file} cannot be restored: {exc}") from exc
    compared = _without_later_ids(expected, restored) if backend == "postgres" else restored
    return {"file": str(file), "backend": backend, "tables": restored,
            "differences": transfer.differences(expected, compared)}


def _without_later_ids(expected: dict, restored: dict) -> dict:
    """A dump reads sequences outside its snapshot, so ids handed out while it ran leave a restored position past
    the manifest's. Only an earlier one would hand an id out twice."""
    out = {}
    for name, table in restored.items():
        was = expected.get(name, {}).get("position")
        later = was is not None and table["position"] is not None and table["position"] > was
        out[name] = {**table, "position": was} if later else table
    return out


def _restore_sqlite(file: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="office-verify-") as tmp:
        restored = Path(tmp) / "runs.db"
        with closing(_open_copy(file)) as source, closing(sqlite3.connect(restored)) as out:
            source.backup(out)
        with closing(_open_copy(restored)) as con:
            if (found := [row[0] for row in con.execute("PRAGMA integrity_check").fetchmany(5)]) != ["ok"]:
                raise StorageError(f"{file} restores to a damaged database: {'; '.join(found)}")
            return transfer.manifest(transfer.SqliteSide(con))


def _restore_pg(config: dict, file: Path, admin_user: str | None) -> dict:
    from office.storage.postgres import Connection, PostgresBackend
    admin_user = admin_user or os.environ.get("PGUSER") or _os_user()
    name = f"office_verify_{uuid.uuid4().hex[:12]}"
    with closing(pgtools.connect(config, user=admin_user, database="postgres")) as admin:
        major = server_major(admin)
        pgtools.program("pg_restore", major, exact=True)  # refused before there is a database to drop
        try:
            admin.execute(f"CREATE DATABASE {name} TEMPLATE template0 ENCODING 'UTF8'")
        except Exception as exc:  # psycopg's, without importing it
            raise StorageError(f"{admin_user} cannot create the throwaway database: {exc}",
                               next_step="pass --admin-user with a role that may create databases") from exc
        try:
            pgtools.run("pg_restore", major, config, ["-d", name, "--no-owner", "--exit-on-error", str(file)],
                        user=admin_user, exact=True)
            con = Connection(PostgresBackend({**config, "database": name, "role": admin_user}), file)
            try:
                con._alive().execute("BEGIN")  # the streaming cursor needs a transaction
                restored = transfer.manifest(transfer.PgSide(con))
                con._alive().execute("COMMIT")
                return restored
            finally:
                con.close()
        finally:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _os_user() -> str:
    import getpass
    return getpass.getuser()
