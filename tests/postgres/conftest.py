"""Fixtures for the Postgres backend: a throwaway cluster, a database per test, and both engines side by side."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from office import db  # noqa: E402
from tests import pg_cluster  # noqa: E402


@pytest.fixture(scope="session")
def cluster():
    if reason := pg_cluster.unavailable_reason():
        if pg_cluster.required():
            pytest.fail(f"OFFICE_REQUIRE_POSTGRES=1: {reason}", pytrace=False)
        pytest.skip(reason)
    server = pg_cluster.Cluster()
    server.start()
    yield server
    server.destroy()


@pytest.fixture(autouse=True)
def _homes(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("AUTO_OFFICE_RUNS_DB", raising=False)


def configure(home: Path, config: dict) -> Path:
    """Write storage.json in `home` and return the runs.db path beside it."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "storage.json").write_text(json.dumps(config), encoding="utf-8")
    return home / "runs.db"


@pytest.fixture
def pg_path(cluster, tmp_path) -> Path:
    """The runs.db path of a new, empty Postgres database."""
    return configure(tmp_path / "pg", cluster.config(cluster.create_database()))


@pytest.fixture
def connections():
    """`open(path, **kwargs)` is `db.connect`, closed when the test ends."""
    opened = []

    def open_one(path, **kwargs):
        opened.append(db.connect(path, **kwargs))
        return opened[-1]

    yield open_one
    for con in opened:
        con.close()


@pytest.fixture(params=["sqlite", "postgres"])
def engine(request, tmp_path) -> Path:
    """The runs.db path on each engine in turn."""
    if request.param == "sqlite":
        return configure(tmp_path / "sqlite", {"backend": "sqlite"})
    return request.getfixturevalue("pg_path")
