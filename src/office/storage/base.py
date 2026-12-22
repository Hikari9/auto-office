"""The backend interface. `office.db` and `office.db_lock` call only these, so a new engine implements this
class in this package and edits neither.

Connections a backend returns take `?` placeholders, give rows by name and index, expose `rowcount`,
`in_transaction` and `backend`, and raise the `sqlite3` exception classes callers already catch.
"""
from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path


class Backend:
    name: str = ""

    # -- opening
    def connect(self, db_path: Path, *, busy_timeout: float | None):
        """The full connection, before `db.migrate`. `busy_timeout` is a total budget for every lock wait."""
        raise NotImplementedError

    def connect_plain(self, db_path: Path, *, timeout: float, isolation_level: str | None,
                      check_same_thread: bool):
        """An existing database as it is: no journal switch and no migration."""
        raise NotImplementedError

    def connect_readonly(self, db_path: Path, *, timeout: float, check_same_thread: bool):
        """A connection that cannot write and never creates a database."""
        raise NotImplementedError

    def backup(self, db_path: Path, dest: Path) -> None:
        """A consistent copy of the database at `db_path`."""
        raise NotImplementedError

    # -- transactions
    def write_transaction(self, con, *, run_id: str | None, rules: tuple) -> AbstractContextManager[None]:
        """Take the write locks for this scope, commit on a clean exit and roll back on an error. Raise
        `storage.LockBusy` when the connection's lock budget runs out before the locks are free."""
        raise NotImplementedError

    def check_nested(self, con, run_id: str | None, rules: tuple) -> None:
        """A transaction opened inside another: raise before any write when the outer scope does not cover it."""
        raise NotImplementedError

    def bounded(self, con, wait: float) -> AbstractContextManager[None]:
        """Give the connection a lock budget of `wait` seconds, or less when it already has a tighter one."""
        raise NotImplementedError

    # -- schema and catalog
    def migrate(self, con) -> None:
        raise NotImplementedError

    def drifted(self, con) -> bool:
        """True when a table, index, trigger or shared column this version expects is absent."""
        raise NotImplementedError

    def table_names(self, con) -> set[str]:
        raise NotImplementedError

    def column_names(self, con, table: str) -> set[str]:
        """Empty for a table that does not exist."""
        raise NotImplementedError

    def index_names(self, con, table: str | None = None) -> set[str]:
        raise NotImplementedError

    # -- diagnostics
    def lock_state(self, db_path: Path) -> str:
        """'held' or 'free' for the write lock of an existing database, 'missing' when there is none."""
        raise NotImplementedError

    def data_version(self, con) -> int:
        """A number that changes when another connection commits."""
        raise NotImplementedError

    def describe(self, con) -> str:
        """The engine detail `office doctor` prints beside the database path."""
        raise NotImplementedError

    def integrity_check(self, con) -> list[str]:
        """`["ok"]` for a sound database, else its first problems."""
        raise NotImplementedError

    def inspect_lock(self, db_path: Path, now: float) -> dict:
        """The write lock and its holder, in the shape `db_lock.inspect` documents."""
        raise NotImplementedError
