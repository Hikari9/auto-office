"""Where `office db`, `office doctor`, the front door and `office upgrade` ask the storage layer.

SQLite needs nothing from them, so these answer for a machine on SQLite. A second backend and its move tool
fill them in here, without editing the callers.
"""
from __future__ import annotations

from office import storage
from office.state import OfficeError


def db_command(argv: list[str], *, as_json: bool) -> int:
    """`office db <argv>`; returns the exit code. `argv` is unparsed, and `as_json` is a `--json` given
    before it."""
    raise OfficeError("db-unavailable", "this release has no `office db` commands yet; runs.db is on SQLite",
                      next_step="office doctor")


def doctor(res) -> tuple[int, bool]:
    """Add the storage lines to `office doctor`: (problems found, whether the database can be opened)."""
    try:
        storage.active()
    except storage.StorageError as exc:
        res.add(f"storage: {exc.message}")
        return 1, False
    return 0, True


def serves_in_process(run: dict, current: str) -> bool:
    """True when this process (release `current`) must serve `run` itself rather than re-execute the run's
    pinned release, because that release cannot read the active backend. May raise."""
    return False


def check_upgrade(con, run: dict, dest: str) -> None:
    """Raise when release line `dest` cannot use the active backend."""
