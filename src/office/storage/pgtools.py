"""The Postgres client programs and the connections made outside a backend: dump, restore and administration.

No password is passed or stored: libpq reads ~/.pgpass or PGPASSWORD itself.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from office.storage import StorageError

_SEARCH = ("/opt/homebrew/opt/postgresql*/bin", "/usr/local/opt/postgresql*/bin", "/usr/lib/postgresql/*/bin",
           "/usr/pgsql-*/bin", "/Applications/Postgres.app/Contents/Versions/*/bin",
           "C:/Program Files/PostgreSQL/*/bin")
# Each would send a client program or an admin connection somewhere other than the server it was given.
_REDIRECTS = ("PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGSERVICE", "PGOPTIONS")


def environment(host: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _REDIRECTS}
    if host == "localhost":  # as `connect` dials it: libpq would try ::1 first, which can be another server
        env["PGHOSTADDR"] = "127.0.0.1"
    return env


def _major(exe: Path) -> int:
    try:
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    found = re.search(r"\) (\d+)", out)
    return int(found.group(1)) if found else 0


def _installed(name: str) -> list[Path]:
    """Every `name` program there is, in the order searched: OFFICE_PG_BIN, then PATH, then the usual install
    locations."""
    suffix = ".exe" if os.name == "nt" else ""
    found = [Path(os.environ["OFFICE_PG_BIN"]) / (name + suffix)] if os.environ.get("OFFICE_PG_BIN") else []
    if on_path := shutil.which(name):
        found.append(Path(on_path))
    found += [Path(directory) / (name + suffix) for pattern in _SEARCH for directory in glob.glob(pattern)]
    return [exe for exe in found if exe.is_file()]


def program(name: str, server_major: int, *, exact: bool = False) -> str:
    """`pg_dump` or `pg_restore` of the server's own major, else the lowest newer one, never an older one; the first
    searched among equals. `exact` refuses a newer one too: restoring into a server, it can send settings that server
    does not know."""
    seen, newer = set(), None
    for exe in _installed(name):
        major = _major(exe)
        if major == server_major:
            return str(exe)
        seen.add(major)
        if major > server_major and (newer is None or major < newer[0]):
            newer = (major, exe)
    if newer and not exact:
        return str(newer[1])
    wanted = f"version {server_major}" if exact else f"version {server_major} or newer"
    versions = ", ".join(str(major) for major in sorted(seen - {0})) or "none"
    raise StorageError(f"no {name} of {wanted} was found (versions found: {versions})",
                       next_step=f"install the Postgres {server_major} client programs, or name their directory in "
                                 f"OFFICE_PG_BIN")


def _argv(name: str, server_major: int, config: dict, args: list[str], user: str | None,
          exact: bool = False) -> list[str]:
    return [program(name, server_major, exact=exact), "--no-password", "-h", config["host"],
            "-p", str(config["port"]), "-U", user or config["role"], *args]


def run(name: str, server_major: int, config: dict, args: list[str], *, user: str | None = None,
        exact: bool = False) -> None:
    done = subprocess.run(_argv(name, server_major, config, args, user, exact), capture_output=True, text=True,
                          errors="replace", env=environment(config["host"]))
    if done.returncode:
        raise StorageError(f"{name} failed: {done.stderr.strip()[:2000]}")


def lines(name: str, server_major: int, config: dict, args: list[str]):
    """The program's output a line at a time, without the newline: a dump does not fit in memory."""
    with tempfile.TemporaryFile("w+", errors="replace") as errors, subprocess.Popen(
            _argv(name, server_major, config, args, None), stdout=subprocess.PIPE, stderr=errors,
            encoding="utf-8", errors="replace", env=environment(config["host"])) as proc:  # COPY text escapes CR and LF
        for line in proc.stdout:
            yield line.removesuffix("\n")
        if proc.wait():
            errors.seek(0)
            raise StorageError(f"{name} failed: {errors.read().strip()[:2000]}")


def connect(config: dict, *, user: str | None = None, database: str | None = None):
    """A plain autocommit psycopg connection to the server `config` names."""
    from office.storage.postgres import _driver
    psycopg = _driver()
    host = config["host"]
    is_socket = host.startswith("/") or os.path.isabs(host)
    try:
        return psycopg.connect(host=host, hostaddr="" if is_socket else ("127.0.0.1" if host == "localhost" else host),
                               port=config["port"], user=user or config["role"],
                               dbname=database or config["database"], connect_timeout=10, autocommit=True,
                               client_encoding="utf8")
    except psycopg.Error as exc:
        raise StorageError(f"cannot connect to Postgres at {host}:{config['port']} as "
                           f"{user or config['role']}: {str(exc).strip()}") from exc
