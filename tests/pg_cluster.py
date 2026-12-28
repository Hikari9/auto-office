"""A throwaway Postgres cluster on a private socket, for tests.

It listens on no TCP port (except on Windows, where it binds loopback only), trusts whoever can reach its
socket directory (mode 0700) and is deleted when stopped. Nothing here touches an installed server.
"""
from __future__ import annotations

import atexit
import contextlib
import glob
import itertools
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROLE = "office"
_BINARIES = ("initdb", "pg_ctl", "postgres")
_SEARCH = ("/opt/homebrew/opt/postgresql*/bin", "/usr/local/opt/postgresql*/bin", "/usr/lib/postgresql/*/bin",
           "/usr/pgsql-*/bin", "/Applications/Postgres.app/Contents/Versions/*/bin",
           "C:/Program Files/PostgreSQL/*/bin")
_OWNER = "office-test-owner"  # in a cluster's directory: the token its guard was started with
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
        self._guard = self._start_guard()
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

    def _start_guard(self) -> subprocess.Popen:
        """A process that outlives this one and stops the server when this one is gone, killed included (#1745): atexit
        does not run on SIGKILL, and a leftover server keeps one of the few shared memory segments a Mac has."""
        token = uuid.uuid4().hex
        (self.root / _OWNER).write_text(token, encoding="utf-8")
        apart = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        # Its stdin is the lifeline: the kernel closes our end however this process ends.
        return subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "--guard", str(self.root), token,
                                 str(_exe(self.bin, "pg_ctl"))], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, cwd=tempfile.gettempdir(), **apart)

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
            if not self.running:
                shutil.rmtree(self.root, ignore_errors=True)
            self._guard.stdin.close()  # the guard goes on with a server that is still up
            self._guard.wait(timeout=180)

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


def _serves(pid: int, data: Path) -> bool:
    """Whether this process was started on this data directory. A pid file can outlive its server, and its number can
    belong to another program by then."""
    seen = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=30)
    return f" -D {data} " in f"{seen.stdout.strip()} "


def _kill_server(data: Path) -> bool:
    """End the server pg_ctl could not stop, only while the pid in its directory still is that server. Whether it is
    known to be gone: without a `ps` (Windows) that cannot be told, and nothing is killed on a guess."""
    try:
        pid = int((data / "postmaster.pid").read_text().split()[0])
        if _serves(pid, data):
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            time.sleep(0.2)
        return not _serves(pid, data)
    except FileNotFoundError:
        return not (data / "postmaster.pid").is_file()  # the server removes this file when it ends
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return False


def _guard(root: Path, token: str, pg_ctl: str) -> None:
    """Wait for the owner's end of stdin to close, then stop its server and remove its directory. Only the directory
    that still holds this guard's own token is touched, so no other server ever is."""
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):  # whoever stops the test run stops its process tree too
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    sys.stdin.buffer.read()
    marker = root / _OWNER
    # The owner may have died while pg_ctl was still starting the server. pg_ctl gives up after 60 seconds, and a server
    # writes its pid file first of all, so none can appear after this.
    deadline = time.monotonic() + 90
    while marker.is_file() and marker.read_text(encoding="utf-8") == token:
        if (root / "data" / "postmaster.pid").is_file():
            try:
                subprocess.run([pg_ctl, "stop", "-D", str(root / "data"), "-m", "immediate", "-w"], check=True, timeout=60,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                if not _kill_server(root / "data"):
                    if time.monotonic() > deadline:
                        return  # its directory stays, so that a later look can still find the server
                    time.sleep(0.5)
                    continue
            deadline = 0  # the one server this cluster can have has started and is stopped
        if time.monotonic() > deadline or not (root / "data" / "postgresql.conf").is_file():
            shutil.rmtree(root, ignore_errors=True)
            return
        time.sleep(0.2)


if __name__ == "__main__" and sys.argv[1:2] == ["--guard"]:
    _guard(Path(sys.argv[2]), sys.argv[3], sys.argv[4])
elif __name__ == "__main__":  # pragma: no cover - a manual check that a cluster starts here
    print(unavailable_reason() or bin_dir(), file=sys.stderr)
