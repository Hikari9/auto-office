"""`office db setup`: one database and one login role on a Postgres server that is already there.

It creates those two things, when absent, and nothing else: no server setting, no other database or role, no
password. The role has no superuser, createdb, createrole, replication or bypassrls right, and one that already
exists with any of them is refused rather than changed. storage.json is not written here; `office db move`
switches.
"""
from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path

from office.storage import StorageError, config_path, pgtools, postgres

_SOCKET_DIRS = ("/tmp", "/private/tmp", "/var/run/postgresql", "/run/postgresql")
_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_RIGHTS = ("superuser", "createdb", "createrole", "replication", "bypassrls")


def _answers(**where) -> bool:
    """Whether a server answers at `where`, without logging in: one that would refuse the login still answers."""
    psycopg = postgres._driver()
    conninfo = psycopg.conninfo.make_conninfo(connect_timeout=5, **where)
    return psycopg.pq.PGconn.ping(conninfo.encode()) != psycopg.pq.Ping.NO_RESPONSE


def _has_socket(directory: str, port: int) -> bool:
    """Whether a server answers on the socket in `directory`: a stopped one can leave the file behind."""
    if not (directory and os.path.isabs(directory) and os.path.exists(os.path.join(directory, f".s.PGSQL.{port}"))):
        return False
    return _answers(host=directory, hostaddr="", port=port)


def find_host(port: int) -> str:
    """The server's socket directory where it has one, else loopback."""
    for directory in (os.environ.get("PGHOST", ""), *_SOCKET_DIRS):
        if _has_socket(directory, port):
            return directory
    return "127.0.0.1"


def _socket_of(admin, port: int) -> str | None:
    """A socket directory the server itself names, when this role may read the setting."""
    try:
        listed = admin.execute("SHOW unix_socket_directories").fetchone()[0]
    except Exception:  # noqa: BLE001 - psycopg's: the setting is not visible to this role
        return None
    return next((d for d in (part.strip() for part in listed.split(",")) if _has_socket(d, port)), None)


def _require_listener(admin, socket: str, host: str, port: int) -> None:
    """A socket and a loopback port of one number can belong to two servers. Where `host` answers over TCP, the server
    on the socket has to be one that listens there, or setup would make the role and database on the wrong one.
    `listen_addresses` is what the server was told, not proof of what it bound."""
    address = "127.0.0.1" if host == "localhost" else host  # as pgtools.connect dials it
    # A ping that PGSSLMODE makes fail on the client's side would read as no server.
    if not _answers(host=address, hostaddr=address, port=port, sslmode="disable", gssencmode="disable"):
        return
    listed = admin.execute("SHOW listen_addresses").fetchone()[0]
    covering = ("*", "localhost", "::" if ":" in address else "0.0.0.0", address)
    if not any(part.strip() in covering for part in listed.split(",")):
        raise StorageError(f"the server on the socket in {socket} does not listen on {host}, and another server "
                           f"answers on {host}:{port}; nothing was created",
                           next_step=f"pass --host {socket} if the server on that socket is meant")


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def setup(db_path: Path, *, host: str | None = None, port: int = postgres.DEFAULT_PORT, database: str = "office",
          role: str = "office", admin_user: str | None = None, admin_database: str = "postgres") -> dict:
    """Make the database and role, check the role can use them, and record the target beside runs.db."""
    import getpass
    path = config_path(db_path).with_name("storage-postgres.json")
    loopback = host if host in _LOOPBACK else None
    if not host or host in _LOOPBACK:  # before the first connection: TCP may be off, or ask for another login
        found = find_host(port)
        host = found if os.path.isabs(found) else host or found
    config = {"backend": "postgres", "host": host, "port": port, "database": database, "role": role}
    postgres.validate(path, config)  # loopback or a socket, and plain names: before anything is asked of a server
    admin_user = admin_user or os.environ.get("PGUSER") or getpass.getuser()
    created = []
    with closing(pgtools.connect(config, user=admin_user, database=admin_database)) as admin:
        if not os.path.isabs(config["host"]) and (socket := _socket_of(admin, port)):
            config["host"] = socket
        elif loopback and os.path.isabs(config["host"]):
            _require_listener(admin, config["host"], loopback, port)
        _make_role(admin, role, created)
        _make_database(admin, database, role, created)
    try:
        with closing(pgtools.connect(config)) as con:
            version = con.execute("SHOW server_version").fetchone()[0].split()[0]
    except StorageError as exc:
        raise StorageError(f"the database exists but the role cannot use it: {exc.message}",
                           next_step=f"allow {role} to connect in pg_hba.conf, or give it a password in ~/.pgpass") \
            from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=1) + "\n", encoding="utf-8")
    return {"created": created, "config": config, "server_version": version, "recorded": str(path)}


def _make_role(admin, role: str, created: list) -> None:
    row = admin.execute("SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolcanlogin "
                        "FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    if row is None:
        _administer(admin, f"CREATE ROLE {_ident(role)} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                           f"NOBYPASSRLS")
        created.append(f"role {role}")
    elif held := [name for name, has in zip(_RIGHTS, row) if has]:
        raise StorageError(f"the role {role} exists and has {', '.join(held)}; Office's role must have none",
                           next_step="office db setup --role <an unused name>")
    elif not row[5]:
        raise StorageError(f"the role {role} exists and cannot log in", next_step="office db setup --role <another>")


def _make_database(admin, database: str, role: str, created: list) -> None:
    row = admin.execute("SELECT pg_get_userbyid(datdba), pg_encoding_to_char(encoding) FROM pg_database "
                        "WHERE datname = %s", (database,)).fetchone()
    if row is None:
        _administer(admin, f"CREATE DATABASE {_ident(database)} OWNER {_ident(role)} TEMPLATE template0 "
                           f"ENCODING 'UTF8'")
        created.append(f"database {database}")
    elif row != (role, "UTF8"):
        raise StorageError(f"the database {database} exists, owned by {row[0]} with encoding {row[1]}; Office takes "
                           f"only one that {role} owns in UTF8", next_step="office db setup --database <an unused name>")


def _administer(admin, statement: str) -> None:
    try:
        admin.execute(statement)
    except Exception as exc:  # noqa: BLE001 - psycopg's: say what the administrator may not do
        reason = " ".join(str(exc).split())
        raise StorageError(f"Postgres refused: {reason}",
                           next_step="pass --admin-user with a role that may create roles and databases") from exc
