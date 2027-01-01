"""#1848: a saved copy leaves out output a tool can make again, by fixed names and only when ignored, and names it with
its size. office gc reports what Office's stores hold and deletes none of it."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from office import cleanup, deploy_artifacts, portable, storage_report
from test_issue_1384_worktree_gc import _closed, _leftover, _no_panes

FOLDERS = ["test-results", "playwright-report", "coverage", ".nyc_output", "graft", ".trail/cache"]


def _exclude(env, *patterns: str) -> None:
    with (env.repo / ".git" / "info" / "exclude").open("a") as fh:
        fh.write("".join(p + "\n" for p in patterns))


def _put(wt: Path, name: str, text: str = "x") -> None:
    (wt / name).parent.mkdir(parents=True, exist_ok=True)
    (wt / name).write_text(text)


@pytest.fixture
def tree(env, monkeypatch):
    """(run id, a worktree a finished run left behind)."""
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    return rid, _leftover(env, rid, "T1", branch=False)


def _gc(env, *flags: str) -> dict:
    code, body = env.ojson("gc", *flags, cwd=env.tmp)
    assert code == 0, body
    return body["data"]


def _saved(env, rid: str) -> set[str]:
    root = env.state / "worktree-patches" / rid[:8] / "untracked"
    return {p.relative_to(files).as_posix() for files in root.glob("*/files") for p in files.rglob("*")
            if p.is_symlink() or not p.is_dir()}


def _left(data: dict) -> dict[str, int]:
    return {item["path"]: item["bytes"] for entry in data["left_out"] for item in entry["left_out"]}


@pytest.mark.parametrize("folder", FOLDERS)
def test_ignored_output_is_left_out_and_named_with_its_size(env, tree, folder):
    rid, wt = tree
    _exclude(env, folder + "/", ".env")
    _put(wt, f"{folder}/deep/a.json", "a" * 1500)
    _put(wt, f"{folder}/b.json", "b" * 500)
    _put(wt, ".env", "S=1")
    code, out = env.office("gc", cwd=env.tmp)
    assert code == 0 and not wt.exists(), out
    assert f"left out of the saved copy of {wt}: {folder} (0.0 MB)" in out, out
    assert _saved(env, rid) == {".env"}


def test_the_json_report_has_the_bytes_and_the_coverage_file(env, tree):
    rid, wt = tree
    _exclude(env, "test-results/", ".coverage", "sub/")
    _put(wt, "sub/test-results/a.json", "a" * 1500)
    _put(wt, "sub/test-results/b/c.json", "b" * 500)
    _put(wt, ".coverage", "c" * 70)
    data = _gc(env)
    assert data["left_out"] == [{"path": str(wt), "left_out": [
        {"path": ".coverage", "bytes": 70}, {"path": "sub/test-results", "bytes": 2000}]}], data
    assert not wt.exists() and _saved(env, rid) == set()


def test_output_that_is_not_ignored_is_saved(env, tree):
    rid, wt = tree
    names = {f"{folder}/a.json" for folder in FOLDERS} | {".coverage"}
    # A machine-wide ignore file must not decide this test.
    env.git("config", "core.excludesFile", str(env.tmp / "none"))
    for name in names:
        _put(wt, name)
    data = _gc(env)
    assert not wt.exists() and _left(data) == {} and _saved(env, rid) == names, data


def test_only_the_ignored_part_of_a_mixed_folder_is_left_out(env, tree):
    rid, wt = tree
    _exclude(env, "test-results/*.zip")
    _put(wt, "test-results/trace.zip")
    _put(wt, "test-results/mine.json")
    data = _gc(env)
    assert _left(data) == {"test-results": 1} and _saved(env, rid) == {"test-results/mine.json"}, data


def test_a_file_or_link_named_like_a_folder_is_saved(env, tree):
    rid, wt = tree
    _exclude(env, "coverage", "graft", "test-results", "kept/")
    _put(wt, "coverage")
    _put(wt, "graft")
    _put(wt, "kept/a.json")
    expected = {"coverage", "graft", "kept/a.json"}
    if not portable.IS_WINDOWS:
        (wt / "test-results").symlink_to("kept")
        expected.add("test-results")
    data = _gc(env)
    assert not wt.exists() and _left(data) == {} and _saved(env, rid) == expected, data


PROTECTED = [".env", ".env.local", "prod.env", "deep/db-backup.sql", "backups/1.json", "page.bak", "read-back.json",
             "readback-2.json", "receipt-7.json", "notes.json", "my-note.html", "why.md", "log.txt", "signing.key"]


@pytest.mark.parametrize("folder", ["test-results", "coverage"])
def test_a_protected_file_saves_the_whole_folder(env, folder):
    _exclude(env, folder + "/")
    _put(env.repo, f"{folder}/a.json")
    assert deploy_artifacts.left_out(env.repo) == [{"path": folder, "bytes": 1}]
    for name in PROTECTED:
        _put(env.repo, f"{folder}/{name}")
        assert deploy_artifacts.left_out(env.repo) == [], name
        assert {f"{folder}/a.json", f"{folder}/{name}"} <= set(deploy_artifacts.inventory(env.repo)), name
        (env.repo / folder / name).unlink()


def test_the_sweep_copies_a_folder_with_a_protected_file(env, tree):
    rid, wt = tree
    _exclude(env, "coverage/")
    _put(wt, "coverage/a.json")
    _put(wt, "coverage/.env", "S=1")
    data = _gc(env)
    assert not wt.exists() and _left(data) == {}, data
    assert _saved(env, rid) == {"coverage/a.json", "coverage/.env"}


@pytest.mark.parametrize("folder", ["graft", ".trail/cache"])
def test_an_index_card_is_no_note_but_a_note_in_the_index_is(env, tree, folder):
    rid, wt = tree
    _exclude(env, "graft/", ".trail/")
    _put(wt, "src/notes.py")
    env.git("-C", str(wt), "add", "src")
    env.git("-C", str(wt), "commit", "-qm", "notes")
    for name in ("INDEX.md", "src/notes.md", "src/a.md"):
        _put(wt, f"{folder}/{name}")
    assert deploy_artifacts.left_out(wt) == [{"path": folder, "bytes": 3}]
    _put(wt, f"{folder}/src/handover-notes.md")
    data = _gc(env)
    assert not wt.exists() and _left(data) == {}, data
    assert f"{folder}/src/handover-notes.md" in _saved(env, rid) and f"{folder}/INDEX.md" in _saved(env, rid)


def test_a_git_repository_in_the_folder_saves_it(env, tree):
    _rid, wt = tree
    _exclude(env, "test-results/")
    _put(wt, "test-results/a.json")
    env.git("init", "-q", str(wt / "test-results" / "clone"))
    assert deploy_artifacts.left_out(wt) == []
    assert "test-results/a.json" in deploy_artifacts.inventory(wt)


def test_a_protected_file_that_is_not_ignored_still_saves_its_folder(env, tree):
    rid, wt = tree
    _exclude(env, "test-results/*.zip")
    _put(wt, "test-results/trace.zip")
    _put(wt, "test-results/receipt.json")
    data = _gc(env)
    assert _left(data) == {} and _saved(env, rid) == {"test-results/trace.zip", "test-results/receipt.json"}, data


def test_playwright_text_files_are_output(env, tree):
    _rid, wt = tree
    _exclude(env, "playwright-report/", "test-results/")
    _put(wt, "test-results/login/error-context.md")
    _put(wt, "playwright-report/data/" + "a1" * 20 + ".md")
    assert _left(_gc(env)) == {"playwright-report": 1, "test-results": 1}


@pytest.mark.skipif(portable.IS_WINDOWS or getattr(os, "geteuid", lambda: 1)() == 0, reason="needs POSIX permissions")
def test_an_unreadable_folder_keeps_the_worktree(env, tree):
    _rid, wt = tree
    _exclude(env, "test-results/")
    _put(wt, "test-results/a.json")
    hidden = wt / "test-results" / "hidden"
    hidden.mkdir()
    hidden.chmod(0)
    try:
        data = _gc(env)
        assert wt.exists() and data["removed"] == [], data
    finally:
        hidden.chmod(0o700)


def test_a_protected_file_written_after_the_save_keeps_the_worktree(env, tree, monkeypatch):
    _rid, wt = tree
    _exclude(env, "test-results/")
    _put(wt, "test-results/a.json")
    real, calls = deploy_artifacts.preserve_or_refuse, []

    def late(*args, **kwargs):
        done = real(*args, **kwargs)
        if not calls:
            _put(wt, "test-results/receipt.json")
        calls.append(1)
        return done

    monkeypatch.setattr(deploy_artifacts, "preserve_or_refuse", late)
    data = _gc(env)
    assert wt.exists() and data["left_out"] == [] and len(calls) == 2, data
    assert any("local evidence changed since archive" in k["reason"] for k in data["kept"]), data


def test_a_deploy_checkout_keeps_every_file(env, tree):
    rid, _wt = tree
    checkout = env.state / "runs" / rid / "checkouts" / "deploy-prod-1"
    checkout.parent.mkdir(parents=True, exist_ok=True)
    env.git("worktree", "add", "-q", "--detach", str(checkout), "origin/main")
    _exclude(env, *(f + "/" for f in FOLDERS), ".coverage")
    names = {f"{folder}/a.json" for folder in FOLDERS} | {".coverage"}
    for name in names:
        _put(checkout, name)
    data = _gc(env)
    assert not checkout.exists() and data["left_out"] == [], data
    [files] = (env.state / "deploy-artifacts" / rid).glob("*/files")
    assert {p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file()} == names


@pytest.mark.parametrize("action", ["abandon", "prune", "cleanup"])
def test_every_removal_report_names_what_was_left_out(env, tree, action):
    rid, wt = tree
    _exclude(env, "test-results/")
    _put(wt, "test-results/a.json")
    if action == "abandon":
        lines = cleanup.auto_gc(env.con(), cleanup.state.get_run(env.con(), rid))
    elif action == "prune":
        code, out = env.office("prune", "-f", "--run", rid, cwd=env.tmp)
        lines = out.splitlines()
    else:
        code, out = env.office("cleanup", "--run", rid, "--apply", cwd=env.tmp)
        lines = out.splitlines()
    assert not wt.exists() and any(f"left out of the saved copy of {wt}: test-results" in line for line in lines), lines


def _age(path: Path, days: float) -> None:
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))


def _tree_state(root: Path) -> dict:
    return {str(p): (p.lstat().st_mtime_ns, p.lstat().st_size) for p in sorted(root.rglob("*"))} if root.exists() else {}


@pytest.fixture
def stores(env, tree):
    rid, wt = tree
    env.git("worktree", "remove", "--force", str(wt))
    con = env.con()
    con.execute("UPDATE runs SET terminal_at=? WHERE id=?", ("2020-01-02T03:04:05+00:00", rid))
    con.commit()
    for i in range(12):
        _put(env.state, f"worktree-patches/{i:08x}/a.diff", "d" * 8192 * (i + 1))
    _put(env.state, "worktree-saves/tree-1/commits.patch", "p" * 100)
    _put(env.state, "deploy-artifacts/gone-run/x/manifest.json")
    _put(env.state, f"deploy-artifacts/{rid}/x/manifest.json")
    _age(env.state / "worktree-patches" / f"{3:08x}", 400)
    return rid


def test_gc_prints_one_size_line_per_store_and_deletes_nothing(env, stores):
    watched = [env.state / name for name in ("worktree-patches", "worktree-saves", "runs", "deploy-artifacts")]
    before = [_tree_state(root) for root in watched]
    assert all(before)
    code, out = env.office("gc", cwd=env.tmp)
    assert code == 0, out
    found = [line for line in out.splitlines() if "report only" in line]
    assert len(found) == 3, out
    saved, runs, deploys = found
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 400 * 86400))
    # 12 patch folders, one saved worktree and the copy the closed run made itself
    assert saved.startswith("saved copies: 14 folder(s), ~0.00 GB") and f"oldest {day}" in saved, saved
    assert runs.startswith("data of runs finished over 30 days ago: 1 folder(s)") and "oldest 2020-01-02" in runs, runs
    assert deploys.startswith("deploy output: 2 folder(s)") and "1 without a run record" in deploys, deploys
    assert str(env.state / "worktree-patches" / f"{11:08x}") not in out, "the biggest copies are named in a dry run only"
    assert [_tree_state(root) for root in watched] == before


def test_a_dry_run_names_the_ten_biggest_saved_copies(env, stores):
    code, out = env.office("gc", "--dry-run", cwd=env.tmp)
    named = [line.split()[-1] for line in out.splitlines() if " GB " in line and "worktree-patches/" in line]
    assert code == 0 and named == [str(env.state / "worktree-patches" / f"{i:08x}") for i in range(11, 1, -1)], out


def test_a_run_finished_recently_is_not_old_run_data(env, tree):
    found = _gc(env)["storage"]
    assert found["old_run_data"] == {"count": 0, "bytes": 0, "exact": True, "oldest": None}, found
    assert (env.state / "runs" / tree[0]).is_dir()


def test_the_sweep_finishes_when_the_report_fails(env, tree, monkeypatch):
    _rid, wt = tree

    def broken(con):
        raise OSError("disk says no")

    monkeypatch.setattr(storage_report, "_measure", broken)
    code, out = env.office("gc", cwd=env.tmp)
    assert code == 0 and not wt.exists() and "size report skipped: disk says no" in out, out


def test_a_size_that_was_not_read_is_a_lower_bound(env, stores, monkeypatch):
    monkeypatch.setattr(storage_report, "BUDGET_SECONDS", -1.0)
    found = _gc(env)["storage"]
    assert found["saved_copies"]["count"] == 14 and found["saved_copies"]["exact"] is False, found
    assert any("at least ~0.00 GB" in line for line in storage_report.lines(found, biggest=False))
