"""`office db setup`, what `office doctor` says about the database, and runs from older releases."""
from __future__ import annotations

import json
import shlex
import socket
import sqlite3
import tempfile
from pathlib import Path

import pytest

from office import db, doctor, frontdoor, version
from office.state import Refused
from office.storage import StorageError, hooks, move, pgtools, provision
from office.result import Result
from tests import pg_cluster
from tests.storage import helpers
from tests.storage.helpers import add_run, office, seed, target

pytestmark = pytest.mark.integration


def server_state(cluster) -> dict:
    with cluster.admin() as con:
        return {
            "roles": sorted(con.execute("SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, "
                                        "rolbypassrls, rolcanlogin, rolconfig::text FROM pg_roles")),
            "databases": sorted(con.execute("SELECT datname, pg_get_userbyid(datdba), datacl::text "
                                            "FROM pg_database")),
            "settings": sorted(con.execute("SELECT name, setting FROM pg_settings WHERE source = 'configuration file' "
                                           "OR source = 'database'")),
            "per_database": con.execute("SELECT count(*) FROM pg_db_role_setting").fetchone()[0],
        }


def setup(cluster, capsys, database, role, *more) -> tuple[int, str]:
    return office("db", "setup", "--host", cluster.host, "--port", str(cluster.port), "--admin-user", "office",
                  "--database", database, "--role", role, *more, capsys=capsys)


def test_setup_makes_one_database_and_one_plain_role_and_is_safe_to_repeat(cluster, capsys):
    path = helpers.home()
    name = f"setup_{cluster.create_database()}"
    before = server_state(cluster)
    code, out = setup(cluster, capsys, name, name)
    assert code == 0 and f"created: role {name}, database {name}" in out
    after = server_state(cluster)
    new_roles = set(after["roles"]) - set(before["roles"])
    assert new_roles == {(name, False, False, False, False, False, True, None)}
    assert set(before["roles"]) <= set(after["roles"])
    assert set(after["databases"]) - set(before["databases"]) == {(name, name, None)}
    assert set(before["databases"]) <= set(after["databases"])
    assert (after["settings"], after["per_database"]) == (before["settings"], before["per_database"])

    recorded = json.loads(path.with_name("storage-postgres.json").read_text())
    assert recorded == {"backend": "postgres", "host": cluster.host, "port": cluster.port, "database": name,
                        "role": name}
    assert not path.with_name("storage.json").exists()  # Office is unchanged until a move

    code, out = setup(cluster, capsys, name, name)
    assert code == 0 and "nothing was created" in out
    assert server_state(cluster) == after

    seed(path)
    helpers.move_to(path, "postgres")  # the role setup made is enough to move onto, and back off
    helpers.move_to(path, "sqlite")


def test_setup_refuses_a_role_with_rights_and_a_database_that_is_not_its_own(cluster, capsys):
    theirs = cluster.create_database()
    before = server_state(cluster)
    code, out = setup(cluster, capsys, "unused_db", "office")  # the cluster's own superuser
    assert code == 4 and "superuser" in out
    assert server_state(cluster) == before
    code, out = setup(cluster, capsys, theirs, f"r_{theirs}")
    assert code == 4 and "owned by office" in out
    assert not helpers.home().with_name("storage-postgres.json").exists()


def test_setup_refuses_a_server_that_is_not_local(capsys):
    code, out = office("db", "setup", "--host", "db.example.com", capsys=capsys)
    assert code == 4 and "neither loopback nor a local socket" in out


def test_the_socket_is_used_where_the_server_has_one_and_loopback_where_not(cluster, monkeypatch, tmp_path):
    monkeypatch.setattr(provision, "_SOCKET_DIRS", (str(tmp_path),))
    monkeypatch.setenv("PGHOST", cluster.host)
    if not cluster.tcp:
        assert provision.find_host(cluster.port) == cluster.host
    monkeypatch.delenv("PGHOST")
    assert provision.find_host(cluster.port) == "127.0.0.1"
    (tmp_path / f".s.PGSQL.{cluster.port}").touch()  # a file nothing answers on is not a socket
    assert provision.find_host(cluster.port) == "127.0.0.1"


class BothTransports(pg_cluster.Cluster):
    """A throwaway cluster on its private socket and on a free loopback port; `listen=""` turns TCP off, and
    `socketed=False` the socket."""

    def __init__(self, listen: str, port: int | None = None, socketed: bool = True):
        super().__init__()
        self.listen, self.port, self.socketed = listen, port or self._free_port(), socketed
        if not socketed:
            self.host = listen  # where `admin` reaches it

    def start(self) -> None:
        sockets = shlex.quote(str(self.root)) if self.socketed else "''"
        options = f"-h {shlex.quote(self.listen)} -k {sockets} -p {self.port} -c fsync=off"
        self._run("pg_ctl", "start", "-D", str(self.data), "-l", str(self.log), "-w", "-o", options)
        self.running = True


@pytest.fixture
def transports(cluster, monkeypatch):
    """`make(listen)` starts a cluster; the socket directory of the last one with a socket is the only one searched,
    so no installed server can be reached."""
    if cluster.tcp:
        pytest.skip("unix sockets only")
    monkeypatch.delenv("PGHOST", raising=False)
    made = []

    def make(listen: str = "127.0.0.1", **kwargs) -> BothTransports:
        made.append(server := BothTransports(listen, **kwargs))
        server.start()
        if server.socketed:
            monkeypatch.setattr(provision, "_SOCKET_DIRS", (server.host,))
        return server

    yield make
    for server in made:
        server.destroy()


@pytest.fixture
def connections_made(monkeypatch):
    """Each connection setup opens: the host asked for and the server address it reached, None over a socket."""
    made, connect = [], pgtools.connect

    def spy(config, **kwargs):
        made.append([config["host"], "refused"])
        con = connect(config, **kwargs)
        address = con.execute("SELECT host(inet_server_addr())").fetchone()[0]
        made[-1][1] = address
        return con

    monkeypatch.setattr(pgtools, "connect", spy)
    return made


def plain_setup(server, capsys, name: str, *host: str) -> tuple[int, str]:
    return office("db", "setup", *host, "--port", str(server.port), "--admin-user", "office", "--database", name,
                  "--role", name, capsys=capsys)


def recorded_host() -> str:
    return json.loads(helpers.home().with_name("storage-postgres.json").read_text())["host"]


def test_setup_takes_the_socket_over_loopback_from_the_first_connection(transports, connections_made, capsys):
    server = transports()
    for n, host in enumerate([(), ("--host", "127.0.0.1"), ("--host", "localhost"), ("--host", "::1")]):
        connections_made.clear()
        code, out = plain_setup(server, capsys, f"both_{n}", *host)
        assert code == 0, out
        assert connections_made == [[server.host, None], [server.host, None]], host
        assert recorded_host() == server.host


def test_setup_with_a_loopback_host_needs_no_tcp(transports, capsys):
    server = transports(listen="")
    code, out = plain_setup(server, capsys, "no_tcp", "--host", "127.0.0.1")
    assert code == 0, out
    assert recorded_host() == server.host


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_setup_refuses_a_socket_and_a_loopback_port_that_are_two_servers(transports, capsys, host):
    socketed = transports(listen="")
    over_tcp = transports(port=socketed.port, socketed=False)
    before = server_state(socketed), server_state(over_tcp)
    code, out = plain_setup(socketed, capsys, "which_one", "--host", host)
    assert code == 4, out
    assert f"socket in {socketed.host} does not listen on {host}" in out, out
    assert f"{host}:{socketed.port}" in out and f"--host {socketed.host}" in out, out
    assert (server_state(socketed), server_state(over_tcp)) == before
    assert not helpers.home().with_name("storage-postgres.json").exists()

    for name, args in (("named", ("--host", socketed.host)), ("unnamed", ())):  # neither asks for loopback
        code, out = plain_setup(socketed, capsys, name, *args)
        assert code == 0 and recorded_host() == socketed.host, out
    assert server_state(over_tcp) == before[1]


def test_a_demand_for_ssl_in_the_environment_does_not_skip_the_listener_check(transports, monkeypatch, capsys):
    socketed = transports(listen="")
    transports(port=socketed.port, socketed=False)
    monkeypatch.setenv("PGSSLMODE", "require")  # neither throwaway server offers SSL
    code, out = plain_setup(socketed, capsys, "with_ssl", "--host", "127.0.0.1")
    assert code == 4 and "does not listen on 127.0.0.1" in out, out


def test_setup_takes_the_socket_of_a_server_listening_on_localhost(transports, capsys):
    server = transports(listen="localhost")
    for n, host in enumerate(["127.0.0.1", "localhost", "::1"]):
        code, out = plain_setup(server, capsys, f"named_{n}", "--host", host)
        assert code == 0 and recorded_host() == server.host, out


@pytest.mark.parametrize("listed,host,taken", [
    ("*", "127.0.0.1", True), ("*", "::1", True), ("0.0.0.0", "localhost", True), ("::", "::1", True),
    ("10.0.0.5, 127.0.0.1", "127.0.0.1", True), ("localhost", "::1", True),
    ("", "127.0.0.1", False), ("0.0.0.0", "::1", False), ("::", "127.0.0.1", False), ("::1", "localhost", False),
    ("10.0.0.5", "127.0.0.1", False),
])
def test_which_listen_addresses_cover_a_loopback_host(monkeypatch, listed, host, taken):
    monkeypatch.setattr(provision, "_answers", lambda **where: True)

    class Admin:
        def execute(self, query):
            assert query == "SHOW listen_addresses"
            return self

        def fetchone(self):
            return (listed,)

    if taken:
        provision._require_listener(Admin(), "/a/socket", host, 5432)
    else:
        with pytest.raises(StorageError, match=f"does not listen on {host}"):
            provision._require_listener(Admin(), "/a/socket", host, 5432)


@pytest.mark.parametrize("searched", ["a stale socket", "no socket"])
def test_setup_uses_loopback_first_where_no_searched_socket_answers(transports, connections_made, monkeypatch,
                                                                    capsys, searched):
    server = transports()
    with tempfile.TemporaryDirectory(prefix="opg-", dir="/tmp") as directory:
        if searched == "a stale socket":
            with socket.socket(socket.AF_UNIX) as stale:
                stale.bind(str(Path(directory) / f".s.PGSQL.{server.port}"))
        monkeypatch.setattr(provision, "_SOCKET_DIRS", (directory,))
        code, out = plain_setup(server, capsys, "fallback", "--host", "127.0.0.1")
    assert code == 0, out
    assert connections_made[0] == ["127.0.0.1", "127.0.0.1"]
    assert recorded_host() == server.host  # the server names its socket, in a directory Office does not search


def test_setup_reports_a_login_refused_on_the_socket_and_does_not_try_tcp(transports, connections_made, capsys):
    server = transports()
    (server.data / "pg_hba.conf").write_text("local all all reject\nhost all all 127.0.0.1/32 trust\n")
    server._run("pg_ctl", "reload", "-D", str(server.data))
    code, out = plain_setup(server, capsys, "refused", "--host", "127.0.0.1")
    assert code == 4 and f"cannot connect to Postgres at {server.host}:{server.port}" in out and "reject" in out, out
    assert connections_made == [[server.host, "refused"]]
    assert not helpers.home().with_name("storage-postgres.json").exists()


def test_doctor_names_the_backend_the_server_version_and_the_lock_holders(cluster, capsys):
    path = helpers.home()
    seed(path)
    target(cluster, path)

    def lines() -> tuple[tuple[int, bool], str]:
        res = Result()
        return hooks.doctor(res), "\n".join(res.lines)

    status, text = lines()
    assert status == (0, True) and f"storage: sqlite {sqlite3.sqlite_version}" in text
    assert "write lock holders: none" in text
    helpers.move_to(path, "postgres")
    status, text = lines()
    assert status == (0, True) and "storage: postgres " in text and "as office" in text
    assert "write lock holders: none" in text

    first, second = db.connect(path), db.connect(path)
    with db.transaction(first, "run-live"), db.transaction(second, "run-closed"):
        status, text = lines()
    assert text.count("write lock holder: pid ") == 2
    first.close()
    second.close()


def test_doctor_reports_a_server_that_is_down(cluster, capsys):
    path = helpers.home()
    config = {"backend": "postgres", "host": "127.0.0.1", "port": 1, "database": "office", "role": "office"}
    path.with_name("storage.json").write_text(json.dumps(config))
    res = Result()
    assert hooks.doctor(res) == (1, False)
    assert any("database office on 127.0.0.1:1 is DOWN" in line for line in res.lines)
    report = doctor.doctor()
    assert report.exit_code == 1 and any("database checks skipped" in line for line in report.lines)


@pytest.fixture
def moved(cluster):
    path = helpers.home()
    seed(path)
    target(cluster, path)
    helpers.move_to(path, "postgres")
    return path


def test_a_closed_run_from_an_older_release_is_still_inspected_on_postgres(moved, capsys):
    con = db.connect(moved)
    closed = dict(con.execute("SELECT * FROM runs WHERE id='run-closed'").fetchone())
    con.close()
    assert closed["office_version"] == "2.9"
    frontdoor.ensure_runtime(closed)  # a major this release does not serve, and no runtime for it installed
    code, out = office("--run", "run-closed", "status", capsys=capsys)
    assert code == 0 and "next: none; the run is closed" in out, out


def test_an_older_line_that_cannot_read_postgres_is_not_handed_the_run(moved, monkeypatch):
    major, minor = version.release_line(version.current()).split(".")
    older = f"{major}.{int(minor) - 1}"
    monkeypatch.setattr(frontdoor, "newest_on_line", lambda line: {"office_version": line + ".0", "argv": ["x"]})
    monkeypatch.setattr(frontdoor.portable, "execve", lambda *a: pytest.fail("handed to a release without Postgres"))
    frontdoor.ensure_runtime({"id": "r" * 8, "office_version": older, "phase": "closed"})
    frontdoor.ensure_runtime({"id": "r" * 8, "office_version": older, "phase": "executing"})
    with pytest.raises(Refused, match="cannot read Postgres"):
        frontdoor.ensure_runtime({"id": "r" * 8, "office_version": "2.9", "phase": "executing"})


def test_an_upgrade_to_a_line_without_the_backend_is_refused(moved):
    con = db.connect(moved)
    with pytest.raises(Refused, match="cannot read Postgres"):
        hooks.check_upgrade(con, {}, "2.9")
    hooks.check_upgrade(con, {}, version.release_line(version.current()))
    con.close()
    helpers.move_to(moved, "sqlite")
    con = db.connect(moved)
    hooks.check_upgrade(con, {}, "2.9")
    con.close()
