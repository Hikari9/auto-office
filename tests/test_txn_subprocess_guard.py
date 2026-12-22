"""The guard that keeps processes and connections out of runs.db write transactions (#1698)."""
from __future__ import annotations

import contextlib
import importlib
import socket
import subprocess
import sys

import pytest

from office import db, version
from tests import txn_guard

SOURCE = """
def outer(db, con, act):
    with db.transaction(con):
        with db.transaction(con):  # nested: the outer block holds the lock
            act()
"""


def _office_function():
    scope = {"__name__": "office.made_up"}
    exec(SOURCE, scope)
    return scope["outer"]


def _spawn():
    subprocess.run([sys.executable, "-c", "pass"], check=True)


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_OFFICE_STATE_HOME", str(tmp_path / "state"))
    con = db.connect(tmp_path / "runs.db")
    yield con
    con.close()


def _taken() -> list[str]:
    found, txn_guard.violations[:] = list(txn_guard.violations), []
    return found


def test_a_process_started_inside_a_transaction_is_reported_with_the_function_that_opened_it(con):
    _office_function()(db, con, _spawn)
    found = _taken()
    assert len(found) == 1 and found[0].startswith("office.made_up.outer: subprocess.Popen")


def test_a_connection_opened_inside_a_transaction_is_reported(con):
    def connect():
        with socket.socket() as s, pytest.raises(OSError):
            s.connect(("127.0.0.1", 1))
    _office_function()(db, con, connect)
    assert [f.split(" ")[1] for f in _taken()] == ["socket.connect"]


def test_the_owner_is_cleared_when_the_transaction_ends_either_way(con):
    seen = []
    _office_function()(db, con, lambda: seen.append(db.in_write_transaction()))
    assert seen == ["office.made_up.outer"] and db.in_write_transaction() is None

    def fail():
        raise ValueError("rolled back")
    with pytest.raises(ValueError):
        _office_function()(db, con, fail)
    assert db.in_write_transaction() is None
    _spawn()
    assert _taken() == []


def test_a_transaction_entered_through_an_exit_stack_still_names_the_office_function(con):
    scope = {"__name__": "office.made_up", "ExitStack": contextlib.ExitStack}
    exec("def stacked(db, con, act):\n    with ExitStack() as s:\n        s.enter_context(db.transaction(con))\n        act()\n", scope)
    scope["stacked"](db, con, _spawn)
    assert [f.split(":")[0] for f in _taken()] == ["office.made_up.stacked"]


def test_the_version_every_event_names_is_resolved_before_the_lock_opens(con, monkeypatch):
    """The first event of a process may come from any transaction, so the resolution belongs to all of them."""
    owners, real = [], version.base_version

    def base():
        owners.append(db.in_write_transaction())
        return real()
    monkeypatch.setattr(version, "base_version", base)
    monkeypatch.delenv("OFFICE_VERSION_OVERRIDE", raising=False)
    version.current.cache_clear()
    _office_function()(db, con, version.current)
    assert owners == [None] and _taken() == []


def test_a_version_that_cannot_be_resolved_does_not_stop_a_write(con, monkeypatch):
    def broken():
        raise RuntimeError("not an exact version")
    monkeypatch.setattr(version, "current", broken)
    done = []
    _office_function()(db, con, lambda: done.append(True))
    assert done == [True]


def test_a_listed_cold_path_is_allowed_and_a_new_one_is_not(con, monkeypatch):
    monkeypatch.setattr(txn_guard, "COLD", frozenset({"office.made_up.outer"}))
    _office_function()(db, con, _spawn)
    assert _taken() == []
    monkeypatch.setattr(txn_guard, "COLD", frozenset({"office.made_up.other"}))
    _office_function()(db, con, _spawn)
    assert len(_taken()) == 1


def test_no_hot_path_is_listed_as_cold_and_every_listed_function_exists():
    assert not txn_guard.HOT & txn_guard.COLD
    for name in sorted(txn_guard.HOT | txn_guard.COLD):
        module, _, function = name.rpartition(".")
        assert callable(getattr(importlib.import_module(module), function, None)), f"{name} is gone: update the list"
