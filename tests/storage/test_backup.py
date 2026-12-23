"""`office db backup` and `office db verify`."""
from __future__ import annotations

import glob
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from office import db
from office.storage import StorageError
from tests import pg_cluster
from tests.storage import helpers
from tests.storage.helpers import office, seed, snapshot, target

pytestmark = pytest.mark.integration


@pytest.fixture(params=["sqlite", "postgres"])
def path(request) -> Path:
    path = helpers.home()
    seed(path)
    if request.param == "postgres":
        target(request.getfixturevalue("cluster"), path)
        helpers.move_to(path, "postgres")
    return path


def make_backup(path, capsys, *flags) -> dict:
    admin = ["--admin-user", "office"] if helpers.backend(path) == "postgres" else []
    code, out = office("db", "backup", *flags, *admin, "--json", capsys=capsys)
    assert code == 0, out
    return json.loads(out)


def databases(path) -> list[str]:
    if helpers.backend(path) != "postgres":
        return []
    from office.storage import pgtools
    with pgtools.connect(json.loads(path.with_name("storage.json").read_text()), database="postgres") as con:
        return sorted(r[0] for r in con.execute("SELECT datname FROM pg_database"))


def test_a_backup_restores_with_the_same_counts_and_checksums(path, capsys):
    before = databases(path)
    made = make_backup(path, capsys, "--verify")
    assert made["verified"] and made["tables"] == snapshot(path)
    assert Path(made["file"]).suffix == (".dump" if helpers.backend(path) == "postgres" else ".sqlite")
    assert databases(path) == before  # the throwaway database is gone
    admin = ["--admin-user", "office"] if before else []
    code, out = office("db", "verify", made["file"], *admin, capsys=capsys)
    assert code == 0 and "match" in out


def test_an_id_handed_out_while_the_dump_runs_is_not_a_difference(cluster, capsys, monkeypatch):
    from office.storage import backup, pgtools
    path = helpers.home()
    seed(path)
    target(cluster, path)
    helpers.move_to(path, "postgres")
    run = pgtools.run

    def write_first(name, *args, **kwargs):
        if name == "pg_dump":  # after the manifest was read
            con = db.connect(path)
            with db.transaction(con, "run-live"):
                helpers.add_event(con, "run-live", "during the dump")
            con.close()
        run(name, *args, **kwargs)

    monkeypatch.setattr(pgtools, "run", write_first)
    made = make_backup(path, capsys, "--verify")
    assert made["verified"]

    manifest = Path(made["file"] + ".manifest.json")  # a restore that is behind the manifest is still one
    record = json.loads(manifest.read_text())
    record["tables"]["events"]["position"] += 5
    manifest.write_text(json.dumps(record))
    assert any("position" in line for line in backup.verify(Path(made["file"]), admin_user="office")["differences"])


def test_the_client_programs_dial_localhost_where_office_does():
    from office.storage import pgtools
    assert pgtools.environment("localhost")["PGHOSTADDR"] == "127.0.0.1"
    assert "PGHOSTADDR" not in pgtools.environment("/tmp")


def test_verify_refuses_a_backup_that_does_not_restore_to_what_was_backed_up(path, capsys):
    made = make_backup(path, capsys)
    manifest = Path(made["file"] + ".manifest.json")
    record = json.loads(manifest.read_text())
    record["tables"]["events"]["sha256"] = "0" * 64
    record["tables"]["runs"]["rows"] += 1
    manifest.write_text(json.dumps(record))
    admin = ["--admin-user", "office"] if record["backend"] == "postgres" else []
    code, out = office("db", "verify", made["file"], *admin, capsys=capsys)
    assert code == 4 and "backup-differs" in out and "events: sha256" in out and "runs: rows" in out
    Path(made["file"]).write_bytes(b"not a backup")
    code, out = office("db", "verify", made["file"], *admin, capsys=capsys)
    assert code == 4 and "storage-config" in out


def test_a_backup_never_overwrites_a_file(path, tmp_path, capsys):
    taken = tmp_path / "taken"
    taken.write_text("mine")
    code, out = office("db", "backup", str(taken), capsys=capsys)
    assert code == 4 and "never overwrites" in out and taken.read_text() == "mine"


def test_verify_without_a_file_reports_every_table_of_the_active_database(path, capsys):
    code, out = office("db", "verify", "--json", capsys=capsys)
    assert code == 0
    assert json.loads(out)["tables"] == snapshot(path)


def test_status_names_the_backend_and_its_server(path, capsys):
    code, out = office("db", "status", "--json", capsys=capsys)
    answer = json.loads(out)
    assert code == 0 and answer["backend"] == helpers.backend(path) and answer["move"] is None
    assert answer["server_version"][0].isdigit() and answer["database"] == str(path.resolve())


# Which `pg_dump` and `pg_restore` run when more than one major is installed.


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


def test_a_backup_that_cannot_be_verified_is_named(cluster, stand_ins, capsys):
    from office.storage import backup
    path = helpers.home()
    seed(path)
    target(cluster, path)
    helpers.move_to(path, "postgres")
    with cluster.admin() as con:
        major = backup.server_major(con)
    dump = next(d for d in installed().items() if d[0] == major)[1]
    file = path.parent / "kept.dump"
    stand_ins(major + 1)
    stand_in = Path(os.environ["OFFICE_PG_BIN"]) / "pg_dump"
    stand_in.unlink()
    stand_in.symlink_to(dump / "pg_dump")  # a real dump, and only a newer pg_restore
    code, out = office("db", "backup", str(file), "--verify", "--admin-user", "office", capsys=capsys)
    assert code == 4 and f"{file} was written but not verified: no pg_restore of version {major}" in out, out
    assert file.is_file()


def installed() -> dict[int, Path]:
    """The installed majors that have both a server and the client programs."""
    from office.storage import pgtools
    names = ("initdb", "pg_ctl", "postgres", "pg_dump", "pg_restore")
    found = {}
    named, on_path = os.environ.get("OFFICE_PG_BIN"), shutil.which("pg_ctl")
    first = ([Path(named)] if named else []) + ([Path(on_path).resolve().parent] if on_path else [])
    for directory in first + [Path(p) for pattern in pg_cluster._SEARCH for p in glob.glob(pattern)]:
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
