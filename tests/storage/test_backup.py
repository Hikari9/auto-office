"""`office db backup` and `office db verify`."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from office import db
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
