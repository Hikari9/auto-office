"""macOS Spotlight marker: office install and the first worktree keep Office's checkouts out of the index."""
from __future__ import annotations

import pytest

from office import paths, spotlight


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state"


def test_ensure_writes_the_marker_in_the_state_home_and_worktrees_root_once(homes, monkeypatch):
    monkeypatch.setattr(spotlight.sys, "platform", "darwin")
    assert "WARNING" in spotlight.doctor_line()
    assert spotlight.ensure() == [homes, paths.worktrees_dir()]
    assert (homes / spotlight.MARKER).is_file() and (paths.worktrees_dir() / spotlight.MARKER).is_file()
    assert spotlight.ensure() == []  # idempotent
    assert "present" in spotlight.install_line() and "WARNING" not in spotlight.doctor_line()


def test_doctor_names_the_one_line_fix(homes, monkeypatch):
    monkeypatch.setattr(spotlight.sys, "platform", "darwin")
    line = spotlight.doctor_line()
    assert f"touch {homes / spotlight.MARKER}" in line and "office install" in line


def test_other_platforms_write_nothing(homes, monkeypatch):
    monkeypatch.setattr(spotlight.sys, "platform", "linux")
    assert spotlight.ensure() == [] and spotlight.install_line() is None and spotlight.doctor_line() is None
    assert not homes.exists()
