"""A throwaway Postgres cluster on a private socket, for tests.

It listens on no TCP port (except on Windows, where it binds loopback only), trusts whoever can reach its
socket directory (mode 0700) and is deleted when stopped. Nothing here touches an installed server.
"""
from __future__ import annotations

import atexit
import glob
import itertools
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

ROLE = "office"
_BINARIES = ("initdb", "pg_ctl", "postgres")
_SEARCH = ("/opt/homebrew/opt/postgresql*/bin", "/usr/local/opt/postgresql*/bin", "/usr/lib/postgresql/*/bin",
           "/usr/pgsql-*/bin", "/Applications/Postgres.app/Contents/Versions/*/bin",
           "C:/Program Files/PostgreSQL/*/bin")
_SOCKET_PATH_LIMIT = 100  # sun_path holds 104 bytes on macOS and 108 on Linux


class Unavailable(Exception):
    """No throwaway cluster can be started here; the message says why."""


def required() -> bool:
    """With OFFICE_REQUIRE_POSTGRES=1 an unavailable cluster is a failure instead of a skip."""
    return os.environ.get("OFFICE_REQUIRE_POSTGRES") == "1"


def _exe(directory: Path, name: str) -> Path:
    return directory / (name + (".exe" if os.name == "nt" else ""))


def bin_dir() -> Path:
    """The directory with initdb, pg_ctl and postgres. OFFICE_PG_BIN names it; else PATH, else the usual
    install locations, newest version first."""
    named = os.environ.get("OFFICE_PG_BIN")
    if named:
        candidates = [Path(named)]
    else:
        found = shutil.which("pg_ctl")
        installed = [Path(p) for pattern in _SEARCH for p in glob.glob(pattern)]
        installed.sort(key=lambda p: [int(n) if n.isdigit() else 0 for n in p.as_posix().replace("@", "/").replace("-", "/").split("/")],
                       reverse=True)
        candidates = ([Path(found).resolve().parent] if found else []) + installed
    for directory in candidates:
        if all(_exe(directory, name).is_file() for name in _BINARIES):
            return directory
    raise Unavailable("no Postgres server binaries (initdb, pg_ctl, postgres) "
                      + (f"in OFFICE_PG_BIN={named}" if named else "on PATH or in the usual install locations"))


def unavailable_reason() -> str | None:
    try:
        bin_dir()
    except Unavailable as exc:
        return str(exc)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "initdb refuses to run as root"
    try:
        import psycopg  # noqa: F401
    except ImportError as exc:
        return f"psycopg cannot be imported ({exc})"
    return None


class Cluster:
    """One server in a temporary directory. `start`, `stop` (keeps the data) and `destroy` (removes it)."""

    def __init__(self):
        if reason := unavailable_reason():
            raise Unavailable(reason)
        self.bin = bin_dir()
        self.root = Path(tempfile.mkdtemp(prefix="opg-"))
        if len(str(self.root)) + len("/.s.PGSQL.65535") > _SOCKET_PATH_LIMIT:
            self.root.rmdir()
            self.root = Path(tempfile.mkdtemp(prefix="opg-", dir="/tmp"))  # a unix socket path must be short
        self.data = self.root / "data"
        self.log = self.root / "server.log"
        self.tcp = os.name == "nt"
        self.host = "127.0.0.1" if self.tcp else str(self.root)
        self.port = self._free_port() if self.tcp else 5432
        self.running = False
        self._names = itertools.count(1)
        initdb = ("initdb", "-D", str(self.data), "-U", ROLE, "--auth=trust", "--no-sync", "--encoding=UTF8")
        try:
            # A default collation that is not byte order, as a real server has: a missing COLLATE "C" then shows.
            self._run(*initdb, "--locale=C", "--locale-provider=icu", "--icu-locale=en-US")
        except Exception:  # an older server, or one built without ICU
            shutil.rmtree(self.data, ignore_errors=True)
            self._run(*initdb, "--no-locale")
        atexit.register(self.destroy)

    @staticmethod
    def _free_port() -> int:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _run(self, name: str, *args: str) -> None:
        # A file, not a pipe: the server pg_ctl starts keeps its parent's pipe open, and reading it would hang.
        with open(self.root / f"{name}.out", "w+", encoding="utf-8", errors="replace") as out:
            code = subprocess.run([str(_exe(self.bin, name)), *args], stdout=out, stderr=out,
                                  stdin=subprocess.DEVNULL, timeout=120).returncode
            if code:
                out.seek(0)
                log = self.log.read_text(errors="replace")[-2000:] if self.log.is_file() else ""
                raise RuntimeError(f"{name} failed ({code}):\n{out.read()[-2000:]}{log}")

    def start(self) -> None:
        listen = f"-h 127.0.0.1" if self.tcp else f"-h '' -k {shlex.quote(str(self.root))}"
        options = f"{listen} -p {self.port} -c fsync=off -c max_connections=200"
        self._run("pg_ctl", "start", "-D", str(self.data), "-l", str(self.log), "-w", "-o", options)
        self.running = True

    def stop(self, mode: str = "fast") -> None:
        if self.running:
            self._run("pg_ctl", "stop", "-D", str(self.data), "-m", mode, "-w")
            self.running = False

    def restart(self) -> None:
        self.stop()
        self.start()

    def destroy(self) -> None:
        atexit.unregister(self.destroy)
        try:
            self.stop("immediate")
        finally:
            shutil.rmtree(self.root, ignore_errors=True)

    # -- databases

    def config(self, database: str) -> dict:
        """The storage.json content that names `database` on this cluster."""
        return {"backend": "postgres", "host": self.host, "port": self.port, "database": database, "role": ROLE}

    def admin(self, database: str = "postgres"):
        """An autocommit psycopg connection, for test setup and inspection."""
        import psycopg
        return psycopg.connect(host=self.host, port=self.port, user=ROLE, dbname=database, autocommit=True)

    def create_database(self, template: str | None = None) -> str:
        name = f"office_{os.getpid()}_{next(self._names)}"
        with self.admin() as con:
            if template:
                con.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s "
                            "AND pid<>pg_backend_pid()", (template,))
            con.execute(f'CREATE DATABASE "{name}"' + (f' TEMPLATE "{template}"' if template else ""))
        return name


if __name__ == "__main__":  # pragma: no cover - a manual check that a cluster starts here
    print(unavailable_reason() or bin_dir(), file=sys.stderr)
