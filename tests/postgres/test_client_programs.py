"""Which `pg_dump` and `pg_restore` Office runs when more than one major is installed."""
from __future__ import annotations

import glob
import json
import os
from pathlib import Path

import pytest

from office.storage import StorageError
from tests import pg_cluster
from tests.storage import helpers
from tests.storage.helpers import office, seed, target

pytestmark = pytest.mark.integration


@pytest.fixture
def stand_ins(tmp_path, monkeypatch):
    """`install(*majors)` makes stand-ins of those majors the only client programs there are, searched in the order
    given: the first directory is OFFICE_PG_BIN."""
    if os.name == "nt":
        pytest.skip("shell scripts stand in for the programs")
    from office.storage import pgtools

    def install(*majors: int) -> list[Path]:
        made = []
        for n, major in enumerate(majors):
            directory = tmp_path / "stand-ins" / f"{n}-{major}"
            directory.mkdir(parents=True)
            for name in ("pg_dump", "pg_restore"):
                program = directory / name
                program.write_text(f"#!/bin/sh\necho '{name} (PostgreSQL) {major}.1'\n")
                program.chmod(0o755)
            made.append(directory)
        monkeypatch.setenv("OFFICE_PG_BIN", str(made[0]))
        monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
        monkeypatch.setattr(pgtools, "_SEARCH", tuple(str(directory) for directory in made[1:]))
        return made

    return install


@pytest.mark.parametrize("majors,chosen", [
    ((16, 18), 0), ((18, 16), 1), ((18, 17, 16), 2), ((16, 16), 0),  # the server's own major, wherever it is
    ((18, 17), 1), ((15, 18, 17), 2), ((17, 17), 0),  # else the lowest newer one
])
def test_the_servers_own_major_is_taken_before_a_newer_one(stand_ins, majors, chosen):
    from office.storage import pgtools
    directories = stand_ins(*majors)
    assert pgtools.program("pg_restore", 16) == str(directories[chosen] / "pg_restore")
    assert pgtools.program("pg_dump", 16) == str(directories[chosen] / "pg_dump")


def test_an_older_program_is_never_taken(stand_ins):
    from office.storage import pgtools
    stand_ins(15, 14)
    with pytest.raises(StorageError, match=r"version 16 or newer was found \(versions found: 14, 15\)") as caught:
        pgtools.program("pg_dump", 16)
    assert "OFFICE_PG_BIN" in caught.value.next_step


def server_databases(cluster) -> list[str]:
    with cluster.admin() as con:
        return sorted(row[0] for row in con.execute("SELECT datname FROM pg_database"))


def test_verify_refuses_newer_only_programs_before_it_makes_a_database(cluster, stand_ins, monkeypatch):
    from office.storage import backup, pgtools
    path = helpers.home()
    seed(path)
    target(cluster, path)
    helpers.move_to(path, "postgres")
    made = backup.create(path)
    with cluster.admin() as con:
        major = backup.server_major(con)
    before, statements, connect = server_databases(cluster), [], pgtools.connect

    def spy(config, **kwargs):
        con = connect(config, **kwargs)
        execute = con.execute
        con.execute = lambda query, *a, **k: statements.append(str(query)) or execute(query, *a, **k)
        return con

    monkeypatch.setattr(pgtools, "connect", spy)
    stand_ins(major + 1)
    with pytest.raises(StorageError) as caught:
        backup.verify(Path(made["file"]), admin_user="office")
    assert f"no pg_restore of version {major} was found (versions found: {major + 1})" in caught.value.message
    assert "OFFICE_PG_BIN" in caught.value.next_step
    assert not [s for s in statements if "DATABASE" in s], statements
    assert server_databases(cluster) == before


def installed() -> dict[int, Path]:
    """The installed majors that have both a server and the client programs."""
    from office.storage import pgtools
    names = ("initdb", "pg_ctl", "postgres", "pg_dump", "pg_restore")
    found = {}
    for directory in (Path(p) for pattern in pg_cluster._SEARCH for p in glob.glob(pattern)):
        if all((directory / name).is_file() for name in names):
            found.setdefault(pgtools._major(directory / "pg_restore"), directory)
    return found


@pytest.mark.parametrize("which", ["oldest", "newest"])
def test_a_real_dump_verifies_with_another_major_searched_first(which, monkeypatch, capsys):
    if reason := pg_cluster.unavailable_reason():
        pytest.skip(reason)
    from office.storage import pgtools
    majors = installed()
    if len(majors) < 2:
        pytest.skip("only one Postgres major is installed")
    ordered = sorted(majors)
    major, other = (ordered[0], ordered[-1]) if which == "oldest" else (ordered[-1], ordered[0])
    monkeypatch.setenv("OFFICE_PG_BIN", str(majors[major]))
    server = pg_cluster.Cluster()
    try:
        server.start()
        path = helpers.home()
        seed(path)
        target(server, path)
        helpers.move_to(path, "postgres")
        monkeypatch.setenv("OFFICE_PG_BIN", str(majors[other]))
        ran, program = [], pgtools.program

        def spy(name, server_major, **kwargs):
            exe = program(name, server_major, **kwargs)
            ran.append((name, pgtools._major(Path(exe))))
            return exe

        monkeypatch.setattr(pgtools, "program", spy)
        code, out = office("db", "backup", "--verify", "--admin-user", "office", "--json", capsys=capsys)
        assert code == 0, out
        assert json.loads(out)["verified"]
        assert set(ran) == {("pg_dump", major), ("pg_restore", major)}
    finally:
        server.destroy()
