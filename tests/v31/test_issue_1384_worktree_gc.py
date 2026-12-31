"""#1384: squash-aware worktree cleanup at closeout and office gc, in real git worktrees."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from office import cleanup
from test_closeout import _merged


def _run_id(env):
    return env.con().execute("SELECT id FROM runs").fetchone()[0]


def _closed(env, monkeypatch) -> str:
    _merged(env, monkeypatch)
    rid = _run_id(env)
    code, out = env.office("close")
    assert code == 0, out
    return rid


def _leftover(env, rid: str, name: str, *, branch: bool = True) -> Path:
    """A run-owned worktree at origin/main that a crash or old version left behind."""
    wt = env.state / "worktrees" / rid[:8] / name
    wt.parent.mkdir(parents=True, exist_ok=True)
    if branch:
        env.git("worktree", "add", "-q", "-b", f"office/{rid[:8]}/{name}", str(wt), "origin/main")
    else:
        env.git("worktree", "add", "-q", "--detach", str(wt), "origin/main")
    return wt


def _commit(env, wt: Path, name: str, text: str, msg: str) -> str:
    (wt / name).write_text(text)
    env.git("-C", str(wt), "add", name)
    env.git("-C", str(wt), "commit", "-qm", msg)
    return env.git("-C", str(wt), "rev-parse", "HEAD").strip()


def _squash_onto_main(env, wt: Path, title: str):
    """Land wt's work on origin/main as one squash commit with a different title."""
    env.git("fetch", "-q", "origin")
    diff = env.git("-C", str(wt), "diff", "--binary", "origin/main", "HEAD")
    tmp = env.tmp / "squash"
    env.git("worktree", "add", "-q", "--detach", str(tmp), "origin/main")
    (env.tmp / "squash.diff").write_text(diff)
    env.git("-C", str(tmp), "apply", "--index", str(env.tmp / "squash.diff"))
    env.git("-C", str(tmp), "commit", "-qm", title)
    env.git("-C", str(tmp), "push", "-q", "origin", "HEAD:refs/heads/main")
    env.git("worktree", "remove", "--force", str(tmp))
    env.git("fetch", "-q", "origin")


def _no_panes(monkeypatch, cwds=frozenset()):
    monkeypatch.setattr(cleanup, "_live_pane_cwds", lambda: set(cwds))


def test_squash_merged_branch_worktree_is_removed_with_patch_and_branch_deleted(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T7")
    _commit(env, wt, "feature-a.txt", "a\n", "T7: first step")
    _commit(env, wt, "feature-b.txt", "b\n", "T7: second step")
    _squash_onto_main(env, wt, "Squashed feature (#77)")
    code, out = env.office("gc", "--dry-run")
    assert code == 0 and "would remove" in out and str(wt) in out and wt.exists(), out
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    assert "removed" in out and "GB freed" in out, out
    assert not env.git("branch", "--list", f"office/{rid[:8]}/T7").strip(), out
    assert env.git("ls-remote", "--heads", "origin", "main").strip(), "remote branches are never deleted"
    patches = list((env.state / "worktree-patches" / rid[:8]).glob("T7-*.patch"))
    assert len(patches) == 1 and "T7: first step" in patches[0].read_text(), patches
    branch_patches = list((env.state / "worktree-patches" / rid[:8]).glob(f"office_{rid[:8]}_T7-*.patch"))
    assert branch_patches, "a branch deleted on a content proof keeps a .patch"


def test_unmerged_commits_are_kept_and_a_patch_is_saved(env, monkeypatch):
    # #1393: the worktree is removed once its patch is saved; the branch and patch keep the commits.
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T8")
    head = _commit(env, wt, "private.txt", "unmerged work\n", "T8: work nobody merged")
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    patch = env.state / "worktree-patches" / rid[:8] / f"T8-{head[:12]}.patch"
    assert patch.is_file() and "T8: work nobody merged" in patch.read_text(), out
    assert env.git("branch", "--list", f"office/{rid[:8]}/T8").strip(), "an unmerged branch is kept"


def test_live_run_worktree_is_never_touched(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    code, out = env.office("start", "still working", "--planner", "inline")
    assert code == 0, out
    live = env.con().execute("SELECT id FROM runs WHERE id<>?", (rid,)).fetchone()[0]
    wt = _leftover(env, live, "T1", branch=False)  # at origin/main: merged by any proof
    code, out = env.office("gc")
    assert code == 0 and wt.is_dir() and str(wt) not in out, out
    code, out = env.office("gc", "--dry-run")
    assert code == 0 and str(wt) not in out, out


def test_dirty_tree_with_real_changes_is_kept(env, monkeypatch):
    # #1393: tracked edits are saved as a .wip diff, then the worktree is removed.
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T9", branch=False)
    tracked = next(p for p in wt.iterdir() if p.is_file() and p.name != ".git")
    tracked.write_text("uncommitted real change\n")
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    wip = list((env.state / "worktree-patches" / rid[:8]).glob("T9-*.wip-*.diff"))
    assert len(wip) == 1 and "uncommitted real change" in wip[0].read_text(), out


def test_live_herdr_pane_cwd_inside_a_worktree_keeps_it(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    wt = _leftover(env, rid, "T6", branch=False)
    (wt / "sub").mkdir()
    _no_panes(monkeypatch, {wt / "sub"})
    code, out = env.office("gc")
    assert code == 0 and "live Herdr pane cwd" in out and wt.is_dir(), out
    monkeypatch.setattr(cleanup, "_live_pane_cwds", lambda: None)
    code, out = env.office("gc")
    assert code == 0 and "Herdr pane list unavailable" in out and wt.is_dir(), out
    _no_panes(monkeypatch)
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out


def test_older_than_skips_recent_runs(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T5", branch=False)
    code, out = env.office("gc", "--older-than", "30")
    assert code == 0 and wt.is_dir() and "0 finished run(s) checked" in out, out


def test_close_runs_gc_over_older_finished_runs(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T4", branch=False)
    # The close-time pass revisits runs whose own sweep kept something.
    con = env.con()
    con.execute("UPDATE cleanup_runs SET status='incomplete' WHERE run_id=?", (rid,))
    con.commit()
    code, out = env.office("start", "next task", "--planner", "inline")
    assert code == 0, out
    code, out = env.office("close", "--abandon", "not needed")
    assert code == 0 and "gc:" in out and not wt.exists(), out


def test_prune_saves_a_patch_for_unmerged_work_and_keeps_dirty_trees(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    dirty = _leftover(env, rid, "T3d", branch=False)
    tracked = next(p for p in dirty.iterdir() if p.is_file() and p.name != ".git")
    tracked.write_text("uncommitted\n")
    code, out = env.office("prune", "-f", "--run", rid)
    # prune keeps its own stricter guard: a tree with unrecorded changes skips the run.
    assert "pruned 0" in out and "T3d" in out and tracked.read_text() == "uncommitted\n", out
    env.git("-C", str(dirty), "checkout", "--", tracked.name)
    wt = _leftover(env, rid, "T3")
    _commit(env, wt, "keep.txt", "keep\n", "T3: unmerged")
    code, out = env.office("prune", "-f", "--run", rid)
    # #1393: unmerged work is saved as a .patch and removed, so prune proceeds.
    assert code == 0 and not wt.exists(), out
    patches = list((env.state / "worktree-patches" / rid[:8]).glob("T3-*.patch"))
    assert patches and "T3: unmerged" in patches[0].read_text(), out


def test_title_match_alone_never_proves_a_merge(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T2")
    env.git("-C", str(wt), "reset", "-q", "--hard", "origin/main~1")  # the title is then after the merge-base
    title = env.git("log", "-1", "--format=%s", "origin/main").strip()
    head = _commit(env, wt, "different.txt", "content main never had\n", title)
    code, out = env.office("gc")
    # Not proven merged, so its commits are saved before removal (#1393).
    patch = env.state / "worktree-patches" / rid[:8] / f"T2-{head[:12]}.patch"
    assert code == 0 and not wt.exists() and patch.is_file(), out
    assert "content main never had" in patch.read_text(), out


def test_dry_run_mutates_nothing_and_remote_office_branches_survive(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T1b")
    _commit(env, wt, "pushed.txt", "pushed\n", "T1b: pushed work")
    env.git("-C", str(wt), "push", "-q", "origin", f"HEAD:refs/heads/office/{rid[:8]}/T1b")
    _squash_onto_main(env, wt, "Squash of pushed work")
    snapshot = lambda: (env.git("show-ref"), env.git("worktree", "list", "--porcelain"),  # noqa: E731
                        list(env.con().execute("SELECT * FROM cleanup_runs")),
                        sorted((env.state / "worktree-patches").rglob("*")) if (env.state / "worktree-patches").exists() else [])
    before = snapshot()
    code, out = env.office("gc", "--dry-run")
    assert code == 0 and "would remove" in out and snapshot() == before, out
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    assert env.git("ls-remote", "--heads", "origin", f"office/{rid[:8]}/T1b").strip(), "remote branch kept"


def test_closed_run_worktree_recorded_by_a_live_run_is_kept(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T0", branch=False)
    code, out = env.office("start", "still working", "--planner", "inline")
    assert code == 0, out
    con = env.con()
    live = con.execute("SELECT id FROM runs WHERE id<>?", (rid,)).fetchone()[0]
    con.execute("INSERT INTO dispatches(id, run_id, task_id, role, status, worktree, started_at) "
                "VALUES('d-live', ?, 'T1', 'executor', 'running', ?, '2026-11-28')", (live, str(wt)))
    con.commit()
    code, out = env.office("gc")
    assert code == 0 and "in use by a different active run" in out and wt.is_dir(), out



# --- unit checks of the merge proofs and guards (#1384 self-review findings) ---
import json as _json
import os as _os
import subprocess as _sp


def _g(repo, *args):
    return _sp.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _g(repo, "init", "-q", "-b", "main")
    _g(repo, "config", "user.email", "t@example.test")
    _g(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a\n")
    _g(repo, "add", "a.txt")
    _g(repo, "commit", "-qm", "base")
    return repo


def _fake_bin(tmp_path, monkeypatch, name, body):
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / name
    exe.write_text("#!/bin/sh\n" + body + "\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{_os.pathsep}{_os.environ['PATH']}")
    return exe


def test_merge_resolution_content_blocks_the_per_commit_proof(tmp_path):
    repo = _repo(tmp_path)
    _g(repo, "checkout", "-qb", "side")
    (repo / "s.txt").write_text("side\n")
    _g(repo, "add", "s.txt")
    _g(repo, "commit", "-qm", "side work")
    _g(repo, "checkout", "-qb", "feature", "main")
    (repo / "f.txt").write_text("feature\n")
    _g(repo, "add", "f.txt")
    _g(repo, "commit", "-qm", "feature work")
    _g(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    (repo / "resolution.txt").write_text("only in the merge commit\n")
    _g(repo, "add", "resolution.txt")
    _g(repo, "commit", "-qm", "merge side")
    head = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", "main")
    _g(repo, "cherry-pick", "side")
    _g(repo, "cherry-pick", _g(repo, "rev-parse", "feature^1"))
    assert cleanup._merged_by_content(repo, head, "main") is None


def test_pr_proof_requires_the_default_branch_as_base(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    head = _g(repo, "rev-parse", "HEAD")
    reply = _json.dumps([{"number": 1, "headRefOid": head, "baseRefName": "stack-parent"}])
    _fake_bin(tmp_path, monkeypatch, "gh", f"echo '{reply}'")
    assert cleanup._pr_merged(repo, "office/x/T1", head, "main") is False
    reply = _json.dumps([{"number": 1, "headRefOid": head, "baseRefName": "main"}])
    _fake_bin(tmp_path, monkeypatch, "gh", f"echo '{reply}'")
    assert cleanup._pr_merged(repo, "office/x/T1", head, "main") is True


def test_pane_without_cwd_fails_closed_and_the_pane_list_is_cached(tmp_path, monkeypatch):
    counter = tmp_path / "calls"
    panes = _json.dumps({"result": {"panes": [{"pane_id": "p1"}]}})
    _fake_bin(tmp_path, monkeypatch, "herdr", f"echo x >> {counter.as_posix()}; echo '{panes}'")
    monkeypatch.setattr(cleanup, "_PANES", [0.0, None])
    assert cleanup._query_pane_cwds() is None
    panes = _json.dumps({"result": {"panes": [{"pane_id": "p1", "cwd": str(tmp_path)}]}})
    _fake_bin(tmp_path, monkeypatch, "herdr", f"echo x >> {counter.as_posix()}; echo '{panes}'")
    counter.unlink()
    assert cleanup._live_pane_cwds() == {tmp_path.absolute()}
    assert cleanup._live_pane_cwds() == {tmp_path.absolute()}
    assert counter.read_text().count("x") == 1


def test_one_failing_run_never_stops_gc(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    def boom(*_a, **_k):
        raise RuntimeError("simulated git timeout")
    monkeypatch.setattr(cleanup, "sweep", boom)
    report = cleanup.gc(env.con())
    assert any("gc error: simulated git timeout" in k["reason"] and k["run_id"] == rid for k in report["kept"])



def test_merge_tree_proof_writes_no_objects_into_the_repository(tmp_path):
    repo = _repo(tmp_path)
    _g(repo, "checkout", "-qb", "side")
    (repo / "s.txt").write_text("side\n")
    _g(repo, "add", "s.txt")
    _g(repo, "commit", "-qm", "side work")
    side = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", "main")
    _g(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    merged = _g(repo, "rev-parse", "HEAD")
    # A merge-only branch: one merge commit whose resolution adds content.
    (repo / "resolution.txt").write_text("content only this merge adds\n")
    _g(repo, "add", "resolution.txt")
    tree = _g(repo, "write-tree")
    head = _g(repo, "commit-tree", tree, "-p", merged, "-p", side, "-m", "merge with a resolution")
    _g(repo, "rm", "-q", "--cached", "resolution.txt")
    (repo / "resolution.txt").unlink()
    (repo / "m2.txt").write_text("main moved on\n")  # so the merge result is a brand-new tree
    _g(repo, "add", "m2.txt")
    _g(repo, "commit", "-qm", "main moves")
    _g(repo, "gc", "-q")
    before = _g(repo, "count-objects", "-v")
    assert cleanup._merged_by_content(repo, head, "main") is None
    assert _g(repo, "count-objects", "-v") == before



def test_destructive_recheck_queries_herdr_fresh(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    wt = _leftover(env, rid, "T5f", branch=False)
    calls = []
    def query():
        calls.append(1)
        return set() if len(calls) == 1 else {wt}  # a pane moves in after the first check
    monkeypatch.setattr(cleanup, "_PANES", [0.0, None])
    monkeypatch.setattr(cleanup, "_query_pane_cwds", query)
    code, out = env.office("gc")
    assert code == 0 and wt.is_dir() and "live Herdr pane cwd" in out, out


def test_unmerged_merge_only_worktree_keeps_its_resolution_in_a_full_diff(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T5m")
    base = env.git("-C", str(wt), "rev-parse", "HEAD").strip()
    _commit(env, wt, "side.txt", "side\n", "T5m: side")
    side = env.git("-C", str(wt), "rev-parse", "HEAD").strip()
    env.git("-C", str(wt), "reset", "-q", "--hard", base)
    env.git("-C", str(wt), "merge", "-q", "--no-ff", "--no-commit", side)
    (wt / "resolution.txt").write_text("resolution only in the merge\n")
    env.git("-C", str(wt), "add", "resolution.txt")
    env.git("-C", str(wt), "commit", "-qm", "T5m: merge with resolution")
    head = env.git("-C", str(wt), "rev-parse", "HEAD").strip()
    from office import state as _state
    run = _state.get_run(env.con(), rid)
    cleanup.save_patch(run, wt, head, None)  # an earlier attempt saved the .patch ...
    diffs = list((env.state / "worktree-patches" / rid[:8]).glob("T5m-*.diff"))
    assert diffs and "resolution only in the merge" in diffs[0].read_text()
    diffs[0].unlink()  # ... and its .diff went missing: the removal still writes it first
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    assert diffs[0].is_file() and "resolution only in the merge" in diffs[0].read_text(), out


def test_a_merge_only_branch_with_the_merge_base_tree_is_merged_without_merge_tree(tmp_path, monkeypatch):
    """The composed convergence branch after landing: merge commits only, tree equal to its
    merge-base with main. Proven merged on a git without `merge-tree --write-tree`."""
    repo = _repo(tmp_path)
    earlier = _g(repo, "rev-parse", "main")
    (repo / "m.txt").write_text("main work\n")
    _g(repo, "add", "m.txt")
    _g(repo, "commit", "-qm", "main work")
    base_tip = _g(repo, "rev-parse", "main")
    head = _g(repo, "commit-tree", _g(repo, "rev-parse", "main^{tree}"), "-p", base_tip, "-p", earlier,
              "-m", "compose nothing new")
    assert len(_g(repo, "rev-list", "--parents", "-n1", head).split()) == 3
    real = cleanup.subprocess.run

    def old_git(cmd, *a, **kw):
        if "merge-tree" in cmd:
            return cleanup.subprocess.CompletedProcess(cmd, 129, "", "usage: git merge-tree")
        return real(cmd, *a, **kw)

    monkeypatch.setattr(cleanup.subprocess, "run", old_git)
    assert cleanup._merged_by_content(repo, head, "main") == "merging it into the default branch changes nothing"


def test_a_failed_merge_base_diff_proves_nothing_even_with_partial_output(tmp_path, monkeypatch):
    """Git printed some paths and then failed: the partial list must not prove a merge."""
    repo = _repo(tmp_path)
    _g(repo, "checkout", "-qb", "side")
    (repo / "s.txt").write_text("side\n")
    _g(repo, "add", "s.txt")
    _g(repo, "commit", "-qm", "side work")
    head = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", "main")
    (repo / "s.txt").write_text("side\n")  # main holds s.txt's content, but not the unlisted path
    _g(repo, "add", "s.txt")
    _g(repo, "commit", "-qm", "main has s.txt")
    real = cleanup._git

    def flaky(r, *argv):
        if argv[:2] == ("diff", "--name-only"):
            return cleanup.subprocess.CompletedProcess(argv, 128, "s.txt\0", "fatal: read error")
        return real(r, *argv)

    monkeypatch.setattr(cleanup, "_git", flaky)
    assert cleanup._merged_by_content(repo, head, "main") is None


def _other_finished_run(env, monkeypatch) -> tuple[str, Path]:
    """A finished run with a removable leftover worktree, for the close of another run to find."""
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    return rid, _leftover(env, rid, "T7")


def test_1823_a_close_leaves_older_runs_to_the_gc_that_is_running(env, monkeypatch):
    rid, wt = _other_finished_run(env, monkeypatch)
    real, lines = cleanup._gc_one, []

    def while_gc_runs(con, run, out, **kw):
        if not lines:  # another run closes while the nightly gc is in its sweep
            lines.extend(cleanup.auto_gc(env.con(), {"id": "another-run"}, sweep_own=False))
            assert wt.is_dir(), "the close swept beside the running gc"
        real(con, run, out, **kw)

    monkeypatch.setattr(cleanup, "_gc_one", while_gc_runs)
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    assert lines == ["gc: another office gc is running; older finished runs are left to it"]
    wt = _leftover(env, rid, "T9")
    env.con().execute("DELETE FROM cleanup_runs").connection.commit()
    lines = cleanup.auto_gc(env.con(), {"id": "another-run"}, sweep_own=False)
    assert not wt.exists() and "removed 1 worktree(s)" in lines[0], "the ended gc still holds back later closes"


def test_1823_a_close_still_sweeps_its_own_run_beside_a_running_gc(env, monkeypatch):
    rid, wt = _other_finished_run(env, monkeypatch)
    with cleanup._gc_mark():
        lines = cleanup.auto_gc(env.con(), {"id": rid})
    assert not wt.exists(), lines
    assert lines[-1] == "gc: another office gc is running; older finished runs are left to it", lines


def test_1823_a_gc_that_died_does_not_block_later_sweeps(env, monkeypatch):
    rid, wt = _other_finished_run(env, monkeypatch)
    code = "import time\nfrom office import cleanup\nwith cleanup._gc_mark():\n    print('held', flush=True)\n    time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONPATH": str(Path(cleanup.__file__).parents[1])})
    try:
        assert proc.stdout.readline().strip() == "held"
        assert cleanup._gc_running()
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()
    env.con().execute("DELETE FROM cleanup_runs").connection.commit()
    lines = cleanup.auto_gc(env.con(), {"id": "another-run"}, sweep_own=False)
    assert not wt.exists() and "removed 1 worktree(s)" in lines[0], lines


def test_1823_a_dry_run_holds_no_close_back(env, monkeypatch):
    _other_finished_run(env, monkeypatch)
    real, seen = cleanup._gc_one, []
    monkeypatch.setattr(cleanup, "_gc_one", lambda *a, **kw: (seen.append(cleanup._gc_running()), real(*a, **kw)))
    code, out = env.office("gc", "--dry-run")
    assert code == 0 and seen and not any(seen), out


def test_1823_two_closes_do_not_sweep_older_runs_side_by_side(env, monkeypatch):
    _, wt = _other_finished_run(env, monkeypatch)
    real, lines = cleanup._gc_one, []

    def while_a_close_sweeps(con, run, out, **kw):
        if not lines:
            lines.extend(cleanup.auto_gc(env.con(), {"id": "second-close"}, sweep_own=False))
            assert wt.is_dir(), "the second close swept beside the first"
        real(con, run, out, **kw)

    monkeypatch.setattr(cleanup, "_gc_one", while_a_close_sweeps)
    env.con().execute("DELETE FROM cleanup_runs").connection.commit()
    first = cleanup.auto_gc(env.con(), {"id": "first-close"}, sweep_own=False)
    assert lines == ["gc: another office close is sweeping; older finished runs are left to it"]
    assert not wt.exists() and "removed 1 worktree(s)" in first[0], first


def test_1823_a_close_stops_before_the_next_run_when_a_gc_starts(env, monkeypatch):
    rid, wt = _other_finished_run(env, monkeypatch)
    con = env.con()
    row = dict(con.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())
    row["id"] = "ffffffff" + rid[8:]
    con.execute(f"INSERT INTO runs ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    con.execute("DELETE FROM cleanup_runs")
    con.commit()
    swept = []
    with cleanup._gc_lock_file() as fd:
        def gc_starts(con, run, out, **kw):
            swept.append(run["id"])
            cleanup.portable.lock_shared(fd)

        monkeypatch.setattr(cleanup, "_gc_one", gc_starts)
        lines = cleanup.auto_gc(con, {"id": "another-run"}, sweep_own=False)
    assert len(swept) == 1 and wt.is_dir(), swept
    assert "1 run(s) left to the office gc that started meanwhile" in lines[0], lines


def test_1823_a_gc_inside_the_closing_run_cleans_it_and_the_close_says_so(env, monkeypatch):
    rid, wt = _other_finished_run(env, monkeypatch)
    real, lines = cleanup._registered, []

    def close_meanwhile(repo):
        if not lines:  # the gc holds this run's lock when its close comes to its own sweep
            lines.extend(cleanup.auto_gc(env.con(), {"id": rid}))
        return real(repo)

    monkeypatch.setattr(cleanup, "_registered", close_meanwhile)
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    assert lines == [f"gc: another Office command is cleaning up run {rid[:8]} now",
                     "gc: another office gc is running; older finished runs are left to it"]


def test_1824_over_the_cap_is_said_with_what_holds_the_space(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    code, out = env.office("start", "still working", "--planner", "inline")
    assert code == 0, out
    live = env.con().execute("SELECT id FROM runs WHERE id<>?", (rid,)).fetchone()[0]
    wt = _leftover(env, live, "T1", branch=False)
    (wt / "big.bin").write_bytes(b"x" * 3_000_000)
    report = cleanup.gc(env.con(), max_gb=0.001)
    line = cleanup._gc_summary(report)
    assert wt.is_dir() and "under cap" not in line, line
    assert "over the cap by ~0.0 GB: unfinished runs hold ~0.0 GB, finished runs and other files ~0.0 GB" in line, line
    cap = report["cap"]
    assert cap["unfinished"] >= 3_000_000 and cap["after"] - cap["max_bytes"] >= 1_900_000, cap
    assert "(under cap)" in cleanup._gc_summary(cleanup.gc(env.con(), max_gb=1))


def test_1824_a_run_is_swept_and_counted_once_past_the_cap(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    real, swept = cleanup.sweep, []
    monkeypatch.setattr(cleanup, "sweep", lambda con, run, **kw: (swept.append(run["id"]), real(con, run, **kw))[1])
    wt = _leftover(env, rid, "T2", branch=False)
    env.git("worktree", "lock", str(wt))
    report = cleanup.gc(env.con(), max_gb=0.0000001)
    assert swept == [rid] and report["runs"] == 1, (swept, report)
    assert [k["path"] for k in report["kept"]] == [str(wt)] and wt.is_dir(), report
    swept.clear()  # a run the age limit left out is still swept for the cap
    report = cleanup.gc(env.con(), max_gb=0.0000001, older_than=5)
    assert swept == [rid] and report["runs"] == 1, (swept, report)


def test_1824_doctors_probe_rows_are_no_runs_and_a_missing_receipt_names_its_run(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    from office import candidates, doctor
    monkeypatch.setattr(candidates, "build_candidates", lambda *a, **kw: ([], []))
    con = env.con()
    assert doctor._probe_all(con) == ["no visual-capable routes installed"]
    con.commit()
    code, out = env.office("gc")
    assert code == 0 and "1 finished run(s) checked" in out and "receipt" not in out and "kept doctor" not in out, out
    con.execute("UPDATE runs SET archive_digest=NULL, terminal_reason='cut short' WHERE id=?", (rid,))
    con.commit()
    wt = _leftover(env, rid, "T3")
    code, out = env.office("gc")
    assert code == 0 and wt.is_dir(), "a run with no receipt keeps its worktrees"
    assert f"kept {rid[:8]}: close archive receipt is missing (end reason: cut short); retain until recovery" in out, out


def test_1824_work_that_is_not_utf8_is_saved_byte_for_byte(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    main = env.tmp / "latin"
    env.git("worktree", "add", "-q", "--detach", str(main), "origin/main")
    (main / "base.txt").write_bytes(b"\xd1and\xfa on main\n")
    env.git("-C", str(main), "add", "base.txt")
    env.git("-C", str(main), "commit", "-qm", "latin-1 file on main")
    wt = _leftover(env, rid, "T5")  # before the push: gc reads main's patches since here
    env.git("-C", str(main), "push", "-q", "origin", "HEAD:refs/heads/main")
    env.git("worktree", "remove", "--force", str(main))
    committed, edited = b"ma\xf1ana\r\nsecond\r\n", b"ma\xf1ana\r\nchanged \xd1\r\n"
    (wt / "note.txt").write_bytes(committed)
    env.git("-C", str(wt), "-c", "core.autocrlf=false", "add", "note.txt")
    env.git("-C", str(wt), "commit", "-qm", "T5: latin-1 work")
    head = env.git("-C", str(wt), "rev-parse", "HEAD").strip()
    (wt / "note.txt").write_bytes(edited)
    code, out = env.office("gc")
    assert code == 0 and "gc error" not in out and not wt.exists(), out
    saved = env.state / "worktree-patches" / rid[:8]
    again = env.tmp / "again"
    env.git("worktree", "add", "-q", "--detach", str(again), head + "^")
    env.git("-C", str(again), "apply", "--whitespace=nowarn", str(saved / f"T5-{head[:12]}.patch"))
    assert (again / "note.txt").read_bytes() == committed
    (wip,) = saved.glob(f"T5-{head[:12]}.wip-*.diff")
    env.git("-C", str(again), "apply", "--whitespace=nowarn", str(wip))
    assert (again / "note.txt").read_bytes() == edited


def test_1824_a_run_whose_sweep_failed_is_tried_again_for_the_cap(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T2")
    real, tries = cleanup.sweep, []

    def flaky(con, run, **kw):
        tries.append(run["id"])
        if len(tries) <= failures:
            raise RuntimeError("busy")
        return real(con, run, **kw)

    monkeypatch.setattr(cleanup, "sweep", flaky)
    failures = 2  # fails both times: one run, one error line
    report = cleanup.gc(env.con(), max_gb=0.0000001)
    assert tries == [rid, rid] and report["runs"] == 1 and wt.is_dir(), (tries, report)
    assert [k["reason"] for k in report["kept"]] == ["gc error: busy"], report
    tries.clear()
    failures = 1  # the second try works: no error line is left
    report = cleanup.gc(env.con(), max_gb=0.0000001)
    assert tries == [rid, rid] and report["runs"] == 1 and not wt.exists(), (tries, report)
    assert report["kept"] == [] and [r["path"] for r in report["removed"]] == [str(wt)], report


def test_budget_exhaustion_defers_only_incomplete_worktree_sweeps(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE cleanup_runs SET status='complete' WHERE run_id=?", (rid,))
    report = cleanup.gc(con, budget=-1)
    assert rid not in report['deferred']
    con.execute("UPDATE cleanup_runs SET status='incomplete' WHERE run_id=?", (rid,))
    report = cleanup.gc(con, budget=-1)
    assert rid in report['deferred']


def test_pycache_gc_dry_run_and_completed_receipt(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    cache = env.state / 'runs' / rid / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    env.con().execute("UPDATE cleanup_runs SET status='complete' WHERE run_id=?", (rid,))
    report = cleanup.gc(env.con(), dry_run=True)
    assert cache.exists() and report['cache_folders'] == 1 and report['cache_bytes'] == 7
    assert '1 pycache folder(s)' in cleanup._gc_summary(report)
    cleanup.gc(env.con(), budget=30)
    assert not cache.exists()


def test_pycache_gc_refuses_symlink(env, monkeypatch, tmp_path):
    rid = _closed(env, monkeypatch)
    target = tmp_path / 'outside'
    target.mkdir()
    (target / 'keep').write_text('safe')
    cache = env.state / 'runs' / rid / 'pycache'
    cache.symlink_to(target, target_is_directory=True)
    report = cleanup.gc(env.con())
    assert cache.is_symlink() and (target / 'keep').exists()
    assert any('pycache:' in item['reason'] for item in report['kept'])


def test_pycache_removed_on_close_and_abandon(env, monkeypatch):
    _merged(env, monkeypatch)
    rid = _run_id(env)
    cache = env.state / 'runs' / rid / 'pycache' / 'D1'
    cache.mkdir(parents=True)
    (cache / 'x.pyc').write_bytes(b'cache')
    code, out = env.office('close')
    assert code == 0 and not cache.parent.exists(), out
    code, out = env.office('start', 'abandon cache', '--planner', 'inline')
    assert code == 0, out
    rid = env.con().execute("SELECT id FROM runs WHERE phase NOT IN ('closed','abandoned')").fetchone()[0]
    cache = env.state / 'runs' / rid / 'pycache' / 'unprovable'
    cache.mkdir(parents=True)
    (cache / 'x.pyc').write_bytes(b'cache')
    code, out = env.office('close', '--abandon', 'not needed')
    assert code == 0 and not cache.parent.exists(), out


def test_pycache_failure_does_not_fail_close_and_gc_retries(env, monkeypatch, tmp_path):
    _merged(env, monkeypatch)
    rid = _run_id(env)
    cache = env.state / 'runs' / rid / 'pycache'
    target = tmp_path / 'outside-cache'
    target.mkdir()
    (target / 'keep').write_text('safe')
    cache.symlink_to(target, target_is_directory=True)
    code, out = env.office('close')
    assert code == 0 and cache.is_symlink() and 'pycache' in out, out
    cache.unlink()
    (cache / 'unprovable').mkdir(parents=True)
    (cache / 'unprovable' / 'x.pyc').write_bytes(b'cache')
    report = cleanup.gc(env.con())
    assert report['cache_folders'] == 1 and not cache.exists()
    assert (target / 'keep').read_text() == 'safe'


def test_pycache_cleared_when_the_budget_is_spent(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE cleanup_runs SET status='incomplete' WHERE run_id=?", (rid,))
    cache = env.state / 'runs' / rid / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    report = cleanup.gc(con, budget=-1)  # spent before the first run
    assert rid in report['deferred'] and not cache.exists(), report
    assert report['cache_folders'] == 1 and report['cache_bytes'] == 7


def test_pycache_cleared_beside_a_running_gc(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    cache = env.state / 'runs' / rid / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    with cleanup._gc_mark():  # another office gc is sweeping
        report = cleanup.gc(env.con(), budget=30)
    assert report.get('gc_started') and not cache.exists(), report
    assert report['cache_folders'] == 1 and report['cache_bytes'] == 7


def test_pycache_pass_applies_skip_run_and_older_than(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    con = env.con()
    leftover = _leftover(env, rid, 'L1')
    cache = env.state / 'runs' / rid / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    report = cleanup.gc(con, older_than=5)  # age limits worktrees only: a run this recent still loses its cache
    assert report['cache_folders'] == 1 and not cache.exists() and leftover.exists(), report
    assert cleanup.gc(con, dry_run=True)['would_remove'], 'without an age limit the leftover worktree would go'
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    assert cleanup.gc(con, skip_run=rid)['cache_folders'] == 0 and cache.exists()  # nor is the run that is closing
    con.execute("UPDATE cleanup_runs SET status='incomplete' WHERE run_id=?", (rid,))
    report = cleanup.gc(con, budget=-1)  # a spent budget does not keep the cache
    assert not cache.exists() and report['cache_folders'] == 1, report


def test_pycache_pass_ignores_a_declined_receipt(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE cleanup_runs SET status='declined' WHERE run_id=?", (rid,))
    cache = env.state / 'runs' / rid / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    report = cleanup.gc(con, dry_run=True)
    assert cache.exists() and report['cache_folders'] == 1 and report['cache_bytes'] == 7, report
    report = cleanup.gc(con)
    assert not cache.exists() and report['cache_folders'] == 1, report
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    with cleanup._gc_mark():  # a close that finds another gc running uses the same selection
        cleanup.auto_gc(con, {"id": "another-run"}, sweep_own=False)
    assert not cache.exists()


def test_pycache_pass_leaves_an_unfinished_run_alone(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE runs SET phase='dispatch' WHERE id=?", (rid,))
    cache = env.state / 'runs' / rid / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    assert cleanup.gc(con)['cache_folders'] == 0 and cache.exists()
    with cleanup._gc_mark():
        cleanup.auto_gc(con, {"id": "another-run"}, sweep_own=False)
    assert cache.exists()


def test_pycache_cleared_by_a_close_while_a_gc_runs(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    cache = env.state / 'runs' / rid / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'file.pyc').write_bytes(b'1234567')
    with cleanup._gc_mark():  # the close finds the sweep taken and leaves the worktrees to it
        lines = cleanup.auto_gc(env.con(), {"id": "another-run"}, sweep_own=False)
    assert not cache.exists(), lines
    assert lines[-1] == "gc: another office gc is running; older finished runs are left to it", lines
