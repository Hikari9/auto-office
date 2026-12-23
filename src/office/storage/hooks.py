"""Where `office db`, `office doctor`, the front door and `office upgrade` ask the storage layer.

SQLite needs nothing from them, so these answer for a machine on SQLite. A second backend and its move tool
fill them in here, without editing the callers.
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing

from office import storage, version
from office.state import TERMINAL_PHASES, Refused


def db_command(argv: list[str], *, as_json: bool) -> int:
    """`office db <argv>`; returns the exit code. `argv` is unparsed, and `as_json` is a `--json` given
    before it."""
    from office.storage import commands
    return commands.run(argv, as_json=as_json)


def doctor(res) -> tuple[int, bool]:
    """Add the storage lines to `office doctor`: (problems found, whether the database can be opened)."""
    try:
        db_path = storage.default_db_path().resolve()
        backend = storage.active(db_path)
    except (storage.StorageError, sqlite3.Error) as exc:
        res.add(f"storage: {getattr(exc, 'message', exc)}")
        return 1, False
    from office.storage import move
    if record := move.read_record(db_path):
        res.add(f"storage: a move to {record['to']} is unfinished at step {record['step']}")
    if backend.name != "postgres":
        res.add(f"storage: sqlite {sqlite3.sqlite_version}")
        if db_path.is_file():
            _holders(res, [backend.inspect_lock(db_path, time.time())])
        return 0, True
    config = backend.config
    where = f"database {config['database']} on {config['host']}:{config['port']}"
    try:
        with closing(backend.connect_readonly(db_path, timeout=5, check_same_thread=True)) as con:
            server = con.execute("SELECT current_setting('server_version')").fetchone()[0].split()[0]
        report = backend.lock_holders(db_path)
    except (storage.StorageError, sqlite3.Error) as exc:
        res.add(f"storage: postgres {where} is DOWN or refuses the connection: {getattr(exc, 'message', exc)}")
        return 1, False
    res.add(f"storage: postgres {server}, {where} as {config['role']}")
    _holders(res, report)
    return 0, True


def _holders(res, reports: list[dict]) -> None:
    held = [r for r in reports if r["lock"] == "held"]
    if not held:
        res.add("write lock holders: none")
    for report in held:
        holder = report["holder"]
        who = f"pid {holder['pid']}: {holder['argv']}" if holder else "a holder with no record"
        since = f", for {report['held_seconds']:.1f} s" if report["held_seconds"] is not None else ""
        res.add(f"write lock holder: {who}{since}")


def serves_in_process(run: dict, current: str) -> bool:
    """True when this process (release `current`) must serve `run` itself rather than re-execute the run's
    pinned release, because that release cannot read the active backend. May raise."""
    if storage.active().name != "postgres":
        return False
    from office.storage import move
    line = version.release_line(run["office_version"])
    if move.can_read(line, "postgres"):
        return False
    if run.get("phase") in TERMINAL_PHASES:
        return True  # a closed run from an older release is still inspected, by the release that can read it
    if version.serves(run["office_version"], current):
        return False  # the normal path already serves it here and moves it onto this line when it is idle
    raise Refused("pinned-runtime-cannot-read-postgres",
                  f"run {run['id'][:8]} is on Auto Office {line}, which cannot read Postgres",
                  preserved="all run state; nothing was changed", next_step=f"office upgrade {run['id'][:8]}")


def check_upgrade(con, run: dict, dest: str) -> None:
    """Raise when release line `dest` cannot use the active backend."""
    from office.storage import move
    name = storage.backend_of(con).name
    if not move.can_read(dest, name):
        raise Refused("target-cannot-read-postgres", f"Auto Office {dest} cannot read Postgres",
                      preserved="all run state; nothing was changed",
                      next_step="office db move --to sqlite, then office upgrade")
