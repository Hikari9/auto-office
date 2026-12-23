"""`office db status | setup | move | verify | backup | query`, each with --json."""
from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from office import db, storage
from office.state import OfficeError, Refused, Usage
from office.storage import StorageError, backup, move, provision, query, transfer


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Usage("usage", f"office db: {message}", next_step="office db --help")


def _parser() -> argparse.ArgumentParser:
    shared = _Parser(add_help=False)
    shared.add_argument("--json", action="store_true", help="print JSON")
    parser = _Parser(prog="office db", description="The database Office keeps its runs in.")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    def command(name, help_text):
        return commands.add_parser(name, help=help_text, description=help_text, parents=[shared])

    command("status", "which engine holds the database, and any unfinished move")
    setup = command("setup", "create a database and a login role on a local Postgres server")
    setup.add_argument("--host", help="a socket directory or a loopback address (default: the server's socket)")
    setup.add_argument("--port", type=int, default=5432)
    setup.add_argument("--database", default="office")
    setup.add_argument("--role", default="office")
    setup.add_argument("--admin-user", help="a role that may create both (default: PGUSER or your user name)")
    setup.add_argument("--admin-database", default="postgres")
    moving = command("move", "move the database to the other engine")
    moving.add_argument("--to", required=True, choices=("postgres", "sqlite"))
    moving.add_argument("--yes", action="store_true", help="do it; without this only the plan is printed")
    verify = command("verify", "check a backup, or with no file the active database")
    verify.add_argument("file", nargs="?")
    verify.add_argument("--admin-user", help="for a Postgres dump: a role that may create the throwaway database")
    copy = command("backup", "write a SQLite copy or a Postgres dump")
    copy.add_argument("file", nargs="?", help="default: a new file in backups/ beside runs.db")
    copy.add_argument("--verify", action="store_true", help="restore it into a throwaway database and compare")
    copy.add_argument("--admin-user")
    ask = command("query", "run one read-only statement and print JSON")
    ask.add_argument("statement", nargs="?")
    ask.add_argument("--sql", help="the statement, when it is not given as an argument")
    return parser


def run(argv: list[str], *, as_json: bool) -> int:
    as_json = as_json or "--json" in argv
    asked_query = next((a for a in argv if not a.startswith("-")), None) == "query"
    try:
        try:
            args = _parser().parse_args(argv)
        except OfficeError as exc:
            if asked_query:
                return _query_error("usage", exc.message)
            raise
        except SystemExit as exc:  # --help
            return int(exc.code or 0)
        return _COMMANDS[args.command](args, as_json=as_json or args.json)
    except StorageError as exc:
        error = Refused(exc.category, exc.message, preserved=exc.preserved, next_step=exc.next_step)
    except OfficeError as exc:
        error = exc
    except Exception as exc:
        if not (isinstance(exc, (sqlite3.Error, OSError)) or type(exc).__module__.split(".")[0] == "psycopg"):
            raise
        error = Refused("database-error", f"{type(exc).__name__}: {exc}".strip(), next_step="office doctor")
    if not as_json:
        raise error
    print(json.dumps({"ok": False, "error": {"category": error.category, "message": error.message,
                                             "next": error.next_step, **error.data}}, indent=2, sort_keys=True))
    return error.exit_code


def _show(data: dict, lines: list[str], as_json: bool) -> int:
    print(json.dumps({"ok": True, **data}, indent=2, sort_keys=True) if as_json else "\n".join(lines))
    return 0


def _status(args, *, as_json: bool) -> int:
    db_path = storage.default_db_path().resolve()
    unfinished = move.read_record(db_path)
    backend = storage.active(db_path)  # settles an unfinished move first
    data = {"backend": backend.name, "database": str(db_path), "move": move.read_record(db_path)}
    lines = [f"backend: {backend.name}", f"runs.db: {db_path}"]
    if unfinished and data["move"] is None:
        lines.append(f"an unfinished move to {unfinished['to']} was settled: Office is on {backend.name}")
    elif data["move"]:
        lines.append(f"a move to {data['move']['to']} is unfinished at step {data['move']['step']}")
    if backend.name == "postgres":
        data.update({key: backend.config[key] for key in ("host", "port", "role")},
                    database_name=backend.config["database"])
        lines.append(f"postgres database {backend.config['database']} on {backend.config['host']}:"
                     f"{backend.config['port']} as {backend.config['role']}")
    if backend.name == "postgres" or db_path.is_file():
        try:
            with closing(backend.connect_readonly(db_path, timeout=10, check_same_thread=True)) as con:
                data["server_version"] = _engine_version(backend, con)
        except sqlite3.Error as exc:
            raise StorageError(f"the database cannot be opened: {exc}", next_step="office doctor") from exc
        lines.append(f"version: {data['server_version']}")
    return _show(data, lines, as_json)


def _engine_version(backend, con) -> str:
    if backend.name == "sqlite":
        return sqlite3.sqlite_version
    return con.execute("SELECT current_setting('server_version')").fetchone()[0].split()[0]


def _setup(args, *, as_json: bool) -> int:
    done = provision.setup(storage.default_db_path(), host=args.host, port=args.port, database=args.database,
                           role=args.role, admin_user=args.admin_user, admin_database=args.admin_database)
    config = done["config"]
    lines = [f"created: {', '.join(done['created'])}" if done["created"] else "already set up; nothing was created",
             f"postgres {done['server_version']}: database {config['database']} on {config['host']}:{config['port']} "
             f"as {config['role']}",
             f"recorded in {done['recorded']}; Office is unchanged until: office db move --to postgres"]
    return _show(done, lines, as_json)


def _move(args, *, as_json: bool) -> int:
    db_path = storage.default_db_path()
    plan = move.plan(db_path, args.to)
    header = [f"move {plan['database']} from {plan['from']} to {plan['to']}: {plan['tables']} tables, "
              f"{plan['rows']} rows"]
    if not args.yes:
        fenced = ("rename the old tables, switch storage.json, replace runs.db" if args.to == "postgres"
                  else "rename the Postgres schema, switch storage.json, put the SQLite file at runs.db")
        lines = header + [f"1. back up into {plan['backups']} and check the backup",
                          "2. take the write lock and hold it, copy, compare counts and checksums",
                          f"3. {fenced}",
                          f"nothing was changed; to do it: office db move --to {args.to} --yes"]
        return _show({"changed": False, "plan": plan}, lines, as_json)
    done = move.move(db_path, args.to)
    lines = header + [f"backup: {done['backup']}",
                      f"copied and compared {done['tables']} tables, {done['rows']} rows",
                      "seconds: " + ", ".join(f"{name} {at}" for name, at in done["seconds"].items()),
                      f"Office is on {args.to}"]
    if not done["finished"]:
        lines.append("a reader still holds the old runs.db; the next command puts it aside")
    return _show({"changed": True, **done}, lines, as_json)


def _verify(args, *, as_json: bool) -> int:
    if args.file:
        found = backup.verify(Path(args.file), admin_user=args.admin_user)
        _require_equal(found)
        rows = sum(t["rows"] for t in found["tables"].values())
        return _show(found, [f"{found['file']}: restored, {len(found['tables'])} tables and {rows} rows match"],
                     as_json)
    db_path = storage.default_db_path()
    backend = storage.active(db_path)
    if backend.name == "sqlite" and not db_path.is_file():
        raise StorageError(f"there is no database at {db_path}")
    con = db.connect(db_path)
    try:
        problems = db.integrity_check(con)
        with db.transaction(con):  # one consistent state across every table
            side = transfer.PgSide(con) if backend.name == "postgres" else transfer.SqliteSide(con)
            tables = transfer.manifest(side)
    finally:
        con.close()
    if problems != ["ok"]:
        raise StorageError("the database is damaged: " + "; ".join(problems))
    lines = [f"{name}: {t['rows']} rows, {t['sha256'][:16]}"
             + (f", position {t['position']}" if t["position"] is not None else "")
             for name, t in tables.items()]
    return _show({"backend": backend.name, "tables": tables}, lines + [f"{backend.name}: integrity ok"], as_json)


def _require_equal(found: dict) -> None:
    if found["differences"]:
        raise Refused("backup-differs", f"{found['file']} does not restore to what was backed up: "
                      + "; ".join(found["differences"]), preserved="the backup file and the database")


def _backup(args, *, as_json: bool) -> int:
    made = backup.create(storage.default_db_path(), Path(args.file) if args.file else None)
    rows = sum(t["rows"] for t in made["tables"].values())
    lines = [f"backup: {made['file']} ({len(made['tables'])} tables, {rows} rows)"]
    if args.verify:
        try:
            found = backup.verify(Path(made["file"]), admin_user=args.admin_user)
        except StorageError as exc:  # the file is written and stays: say which one it is
            raise StorageError(f"{made['file']} was written but not verified: {exc.message}",
                               next_step=exc.next_step) from exc
        _require_equal(found)
        lines.append("verified: restored into a throwaway database, counts and checksums match")
    return _show({**made, "verified": bool(args.verify)}, lines, as_json)


def _query_error(code: str, message: str) -> int:
    print(json.dumps({"ok": False, "error": {"code": code, "message": message}}))
    return query.EXIT_CODES[code]


def _query(args, *, as_json: bool) -> int:
    """Always JSON: see `query` for the pinned shape."""
    given = [s for s in (args.statement, args.sql) if s is not None]
    if len(given) != 1:
        return _query_error("usage", "give one statement: office db query \"SELECT ...\"")
    try:
        answer = query.run(storage.default_db_path(), given[0])
    except query.QueryError as exc:
        return _query_error(exc.code, exc.message)
    print(json.dumps({"ok": True, **answer}, allow_nan=False))
    return 0


_COMMANDS = {"status": _status, "setup": _setup, "move": _move, "verify": _verify, "backup": _backup,
             "query": _query}
