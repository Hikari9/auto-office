"""`office db setup`, what `office doctor` says about the database, and runs from older releases."""
from __future__ import annotations

import json
import sqlite3

import pytest

from office import db, doctor, frontdoor, version
from office.state import Refused
from office.storage import StorageError, hooks, move, provision
from office.result import Result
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
    (tmp_path / f".s.PGSQL.{cluster.port}").touch()
    assert provision.find_host(cluster.port) == str(tmp_path)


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
