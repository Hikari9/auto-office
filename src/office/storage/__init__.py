"""Where runs.db lives: the backend `storage.json` names, and what every backend must provide.

`office.db` is the only way in. It asks `active(db_path)` for the backend of one database and asks
`backend_of(con)` for the backend that opened a connection. Engine-specific code belongs in this package.

`storage.json` sits beside the resolved `runs.db`, so a test home or another data home never picks up the
machine's setting. No file means SQLite. A file that cannot be read, or names a backend this release does not
have, stops the command: falling back to SQLite could write to a database that was moved away.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

CONFIG_NAME = "storage.json"


class StorageError(Exception):
    """storage.json cannot be honoured. Nothing was opened. The CLI reports it as a refusal."""

    category = "storage-config"
    preserved = "no database was opened; Office does not fall back to SQLite"

    def __init__(self, message: str, *, next_step: str | None = None):
        super().__init__(message)
        self.message = message
        self.next_step = next_step


class LockBusy(sqlite3.OperationalError):
    """Another writer held the database for the whole wait a caller allowed; nothing was written."""


def default_db_path() -> Path:
    from office import paths  # needs PyYAML, which a caller that names its database can do without
    return paths.runs_db()


def config_path(db_path: Path | None = None) -> Path:
    return Path(db_path or default_db_path()).resolve().parent / CONFIG_NAME


def _stop(path: Path, why: str) -> StorageError:
    return StorageError(f"{path} {why}", next_step=f"fix {path}")


def read_config(db_path: Path | None = None) -> dict | None:
    """The parsed storage.json, or None when there is no file."""
    path = config_path(db_path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            raise _stop(path, "is a link to a file that does not exist") from None
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise _stop(path, f"cannot be read ({exc})") from exc
    try:
        config = json.loads(text)
    except ValueError as exc:
        raise _stop(path, f"is not valid JSON ({exc})") from exc
    if not isinstance(config, dict):
        raise _stop(path, "is not a JSON object")
    return config


def active(db_path: Path | None = None):
    """The backend that holds the database at `db_path` (default: the resolved runs.db)."""
    from office.storage import sqlite
    db_path = Path(db_path or default_db_path())
    if config_path(db_path).with_name("storage-move.json").exists():
        from office.storage import move
        move.settle(db_path)  # a move whose process died is finished or undone before anything opens
    config = read_config(db_path)
    if config is None:
        return sqlite.BACKEND
    name = config.get("backend")
    if name == sqlite.BACKEND.name:
        return sqlite.BACKEND
    if name == "postgres":
        from office.storage import postgres  # imports no driver until a connection is opened
        return postgres.backend(config_path(db_path), config)
    raise _stop(config_path(db_path), f"names the backend {name!r}, which this release does not have")


def backend_of(con):
    """The backend that opened `con`; a plain sqlite3 connection is SQLite's."""
    from office.storage import sqlite
    return getattr(con, "backend", None) or sqlite.BACKEND
