"""macOS Spotlight marker: office install, the first worktree and office doctor --fix keep Office's checkouts out of the index."""
from __future__ import annotations

import sqlite3

import pytest

from office import paths, spotlight


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    db_path = tmp_path / "runs-test.db"
    monkeypatch.setattr(paths, "runs_db", lambda: db_path)
    return tmp_path / "state"


def _record_runs(*repos) -> None:
    con = sqlite3.connect(paths.runs_db())
    con.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT, repo_root TEXT)")
    con.executemany("INSERT INTO runs VALUES (?, ?)", [(str(i), str(r) if r is not None else None) for i, r in enumerate(repos)])
    con.commit()
    con.close()


def test_ensure_writes_the_marker_in_the_state_home_worktrees_root_and_data_home_once(homes, monkeypatch):
    monkeypatch.setattr(spotlight.sys, "platform", "darwin")
    assert "WARNING" in spotlight.doctor_line()
    assert spotlight.ensure() == [homes, paths.worktrees_dir(), paths.data_home()]
    for root in (homes, paths.worktrees_dir(), paths.data_home()):
        assert (root / spotlight.MARKER).is_file()
    assert spotlight.ensure() == []  # idempotent
    assert "present" in spotlight.install_line() and "WARNING" not in spotlight.doctor_line()


def test_existing_linked_worktree_roots_of_run_repos_are_marked_and_missing_ones_never_created(homes, tmp_path, monkeypatch):
    monkeypatch.setattr(spotlight.sys, "platform", "darwin")
    repo = tmp_path / "git" / "app"
    dot, claude, sibling = repo / ".worktrees", repo / ".claude" / "worktrees", tmp_path / "git" / "app-worktrees"
    for root in (dot, claude, sibling):
        root.mkdir(parents=True)
    gone_sibling = tmp_path / "git" / "gone-worktrees"
    gone_sibling.mkdir()
    bare = tmp_path / "git" / "bare"
    bare.mkdir()
    _record_runs(repo, repo, bare, tmp_path / "git" / "gone", None)
    assert spotlight.repo_roots() == [dot, claude, sibling]
    written = spotlight.ensure()
    assert set(written) >= {dot, claude, sibling}
    assert all((root / spotlight.MARKER).is_file() for root in (dot, claude, sibling))
    assert not (bare / ".worktrees").exists() and not (tmp_path / "git" / "gone").exists()
    assert not (gone_sibling / spotlight.MARKER).exists()  # a deleted repo's leftover sibling is skipped
    assert spotlight.missing() == []


def test_doctor_reports_without_writing_and_fix_repairs(homes, tmp_path, monkeypatch):
    monkeypatch.setattr(spotlight.sys, "platform", "darwin")
    repo = tmp_path / "repo"
    (repo / ".worktrees").mkdir(parents=True)
    _record_runs(repo)
    line = spotlight.doctor_line()
    assert f"touch {repo / '.worktrees' / spotlight.MARKER}" in line and "office doctor --fix" in line
    assert not (repo / ".worktrees" / spotlight.MARKER).exists()  # reporting writes nothing
    assert spotlight.ensure()  # what doctor --fix calls
    assert "present" in spotlight.doctor_line()


def test_unreadable_runs_db_falls_back_to_office_homes(homes, monkeypatch):
    monkeypatch.setattr(spotlight.sys, "platform", "darwin")
    paths.runs_db().write_text("not a database")
    assert spotlight.repo_roots() == []
    assert spotlight.roots() == [homes, paths.worktrees_dir(), paths.data_home()]


def test_other_platforms_write_nothing(homes, monkeypatch):
    monkeypatch.setattr(spotlight.sys, "platform", "linux")
    assert spotlight.ensure() == [] and spotlight.install_line() is None and spotlight.doctor_line() is None
    assert not homes.exists()
