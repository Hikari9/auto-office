"""#1848: a gone repository is counted by gc instead of repeated as a dead entry, and leftover folders Git does not
register are one output line with their count and size."""
from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from office import cleanup
from test_issue_1384_worktree_gc import _closed, _leftover, _no_panes


def _gc_data(env) -> dict:
    code, body = env.ojson("gc", cwd=env.tmp)
    assert code == 0, body
    return body["data"]


def _status(env, rid: str) -> str:
    return env.con().execute("SELECT status FROM cleanup_runs WHERE run_id=?", (rid,)).fetchone()[0]


def test_gone_repository_is_counted_not_listed(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    monkeypatch.chdir(env.tmp)  # the worker's own cwd must not be the folder removed
    shutil.rmtree(env.repo)
    code, out = env.office("gc", cwd=env.tmp)
    assert code == 0 and "discovery failed" not in out and "kept 0," in out, out
    assert "1 finished run(s) with a gone repository and no folder left" in out, out
    assert _status(env, rid) == "incomplete", "the receipt keeps the run open, so a returning repository is swept"


def test_gone_repository_is_counted_in_a_dry_run(env, monkeypatch):
    _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    monkeypatch.chdir(env.tmp)  # the worker's own cwd must not be the folder removed
    shutil.rmtree(env.repo)
    code, out = env.office("gc", "--dry-run", cwd=env.tmp)
    assert code == 0 and "cannot list Git worktrees" not in out, out
    assert "1 finished run(s) with a gone repository and no folder left" in out, out


def test_gone_repository_still_lists_the_folders_it_holds(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    folder = env.state / "worktrees" / rid[:8] / "T1"
    folder.mkdir(parents=True)
    (folder / ".git").write_text("gitdir: /gone/.git/worktrees/T1\n")
    monkeypatch.chdir(env.tmp)  # the worker's own cwd must not be the folder removed
    shutil.rmtree(env.repo)
    data = _gc_data(env)
    assert {"run_id": rid, "path": str(folder), "reason": cleanup.GONE_REASON} in data["kept"], data
    assert data["gone_repos"] == 0 and folder.is_dir(), data


def test_gone_repository_still_lists_its_folders_in_a_dry_run(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    folder = env.state / "worktrees" / rid[:8] / "T1"
    folder.mkdir(parents=True)
    (folder / ".git").write_text("gitdir: /gone/.git/worktrees/T1\n")
    monkeypatch.chdir(env.tmp)  # the worker's own cwd must not be the folder removed
    shutil.rmtree(env.repo)
    code, body = env.ojson("gc", "--dry-run", cwd=env.tmp)
    assert code == 0, body
    data = body["data"]
    assert {"run_id": rid, "path": str(folder), "reason": cleanup.GONE_REASON} in data["kept"], data
    assert data["gone_repos"] == 0 and folder.is_dir(), data


def test_a_path_that_is_no_repository_counts_as_gone(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    monkeypatch.chdir(env.tmp)  # the worker's own cwd must not be the folder removed
    shutil.rmtree(env.repo)
    env.repo.mkdir()
    data = _gc_data(env)
    assert data["gone_repos"] == 1 and not [k for k in data["kept"] if k["run_id"] == rid], data


def test_a_repository_that_returns_is_swept_again(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    away = env.tmp / "repo-away"
    env.repo.rename(away)
    data = _gc_data(env)
    assert data["gone_repos"] == 1, data
    away.rename(env.repo)
    wt = _leftover(env, rid, "T1", branch=False)
    code, out = env.office("gc", cwd=env.tmp)
    assert code == 0 and not wt.exists() and "kept 0," in out, out
    assert _status(env, rid) == "complete", out


def test_missing_parent_folder_is_not_proof_that_the_repository_is_gone(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    con = env.con()
    unmounted = env.tmp / "unmounted" / "repo"  # the volume, its parent and the Git folder inside all absent
    con.execute("UPDATE runs SET repo_root=?, git_common_dir=? WHERE id=?", (str(unmounted), str(unmounted / ".git"), rid))
    con.commit()
    data = _gc_data(env)
    mine = [k for k in data["kept"] if k["run_id"] == rid]
    assert data["gone_repos"] == 0 and len(mine) == 1 and mine[0]["reason"].startswith("discovery failed"), data


@pytest.mark.parametrize("failure", ["denied", "timeout"])
def test_an_unclear_git_failure_is_kept_with_its_reason(env, monkeypatch, failure):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    real = cleanup._git

    def failing(repo, *argv, **kwargs):
        if argv[:1] == ("worktree",):
            if failure == "timeout":
                raise subprocess.TimeoutExpired(["git", *argv], 45)
            return subprocess.CompletedProcess(["git", *argv], 128, "",
                                               "fatal: unable to access config: Permission denied\n")
        return real(repo, *argv, **kwargs)

    monkeypatch.setattr(cleanup, "_git", failing)
    data = _gc_data(env)
    mine = [k for k in data["kept"] if k["run_id"] == rid]
    assert data["gone_repos"] == 0 and len(mine) == 1 and mine[0]["reason"].startswith("discovery failed"), data


def _unregistered_folders(env, rid: str):
    root = env.state / "worktrees" / rid[:8]
    for name in ("T1", "T2"):
        (root / name).mkdir(parents=True)
        (root / name / ".git").write_text("gitdir: /nowhere\n")
        (root / name / "data.txt").write_text("x" * 4096)
    return root


def test_unregistered_folders_are_one_line(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    root = _unregistered_folders(env, rid)
    (root / "link").symlink_to(env.repo, target_is_directory=True)
    code, out = env.office("gc", cwd=env.tmp)
    assert code == 0 and out.count("not registered as a Git worktree") == 1, out
    assert "2 leftover folder(s) not registered as a Git worktree" in out, out
    assert re.search(r"kept 2 leftover folder\(s\) not registered as a Git worktree \((at least )?~\d+\.\d{2} GB\); not deleted or moved", out), out
    assert f"kept {root / 'link'}: primary checkout or symlink" in out, out
    assert str(root / "T1") not in out and str(root / "T2") not in out, out
    assert (root / "T1").is_dir() and (root / "T2").is_dir(), out
    code, verbose = env.office("gc", "--verbose", cwd=env.tmp)
    assert f"kept {root / 'T1'}: not registered as a Git worktree" in verbose, verbose
    reasons = {k["path"]: k["reason"] for k in _gc_data(env)["kept"]}
    assert reasons[str(root / "T1")] == reasons[str(root / "T2")] == "not registered as a Git worktree", reasons


def test_cleanup_run_lists_the_same_leftovers_once(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    root = _unregistered_folders(env, rid)
    code, out = env.office("cleanup", "--run", rid)
    assert code == 0 and out.count("not registered as a Git worktree") == 1, out
    assert str(root / "T1") not in out, out
    code, out = env.office("cleanup", "--run", rid, "--apply")
    assert code == 0 and out.count("not registered as a Git worktree") == 1 and (root / "T2").is_dir(), out
