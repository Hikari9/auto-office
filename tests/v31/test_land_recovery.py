"""Partial landing recovery: a PR GitHub reports unmergeable is recovered only when
its tree provably composes to the reviewed integration tree (T4)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from office import prs
from conftest import start_inline
from test_land import SCRIPT, _integration_tree, _main_tree, _plan, _run
from test_landing_gaps import _advance_main
from test_task_prs import PLAN_STACKED, _accepted_commit, gh, github, remote_head

pytestmark = pytest.mark.skipif(
    tuple(int(n) for n in subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.split()[2].split(".")[:2])
    < (2, 38), reason="git merge-tree --write-tree needs git >= 2.38")

SQUASH_ONLY = {"nameWithOwner": "o/r", "defaultBranchRef": {"name": "main"}, "mergeCommitAllowed": False,
               "squashMergeAllowed": True, "rebaseMergeAllowed": False}


def _head_of(env, bare, task: str) -> str:
    return remote_head(bare, next(p["head"] for p in gh(env)["prs"] if f" {task}:" in p["title"]))


def _conflict(env, number: int, head: str) -> None:
    s = gh(env)
    s["conflicting"] = {**s.get("conflicting", {}), str(number): head}
    (env.tmp / "gh.json").write_text(json.dumps(s))


def _task_pr(env, task: str) -> dict:
    con = env.con()
    try:
        return json.loads(con.execute("SELECT pr_json FROM tasks WHERE id=?", (task,)).fetchone()[0])
    finally:
        con.close()


def _events(env, kind: str) -> list[dict]:
    con = env.con()
    try:
        return [json.loads(r[0]) for r in con.execute("SELECT payload_json FROM events WHERE kind=?", (kind,))]
    finally:
        con.close()


def _push_to_branch(env, bare, branch: str, path: str, text: str) -> str:
    clone = env.tmp / "pusher"
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True)
    for args in (("checkout", "-q", branch), ("config", "user.name", "t"), ("config", "user.email", "t@t")):
        subprocess.run(["git", "-C", str(clone), *args], check=True)
    (clone / path).write_text(text)
    for args in (("add", path), ("commit", "-qm", "someone else"), ("push", "-q", "origin", branch)):
        subprocess.run(["git", "-C", str(clone), *args], check=True)
    return remote_head(bare, branch)


# ------------------------------------------------------------------ recovery

@pytest.mark.parametrize("method", ["merge", "squash"])
def test_clean_ancestry_only_conflict_recovers_and_main_matches_the_integration(env, monkeypatch, method):
    kwargs = {"repo": SQUASH_ONLY} if method == "squash" else {}
    bare, _, _ = _run(env, monkeypatch, _plan("merge"), **kwargs)
    t1_head = _head_of(env, bare, "T1")
    assert t1_head == _accepted_commit(env, "T1")
    _conflict(env, 1, t1_head)
    code, out = env.office("land")
    assert code == 0, out
    assert "T1 #1 was not mergeable" in out and f"T1 #1 merged ({method})" in out and f"T2 #2 merged ({method})" in out, out
    assert _main_tree(env, bare) == _integration_tree(env)
    rec = _task_pr(env, "T1")["recovered"]
    assert rec["from"] == t1_head and rec["commit"] == _head_of(env, bare, "T1") and rec["tree"], rec
    parents = env.git("--git-dir", str(bare), "rev-list", "--parents", "-n1", rec["commit"]).split()[1:]
    assert parents[0] == t1_head and len(parents) == 2, parents
    assert [e["commit"] for e in _events(env, "pr.recovered")] == [rec["commit"]]
    assert "recovered" not in _task_pr(env, "T2")
    merges = [c for c in gh(env)["calls"] if c[:3] == ["pr", "merge", "1"]]
    assert merges[-1][-2:] == ["--match-head-commit", rec["commit"]], merges  # pinned to the proven head


def test_multiple_merge_bases_identify_a_real_criss_cross_history(tmp_path):
    """#562: separate merges of A/B in opposite order yield two best bases."""
    from office import land

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=True, check=True).stdout.strip()
    git("config", "user.email", "test@example.test")
    git("config", "user.name", "Test")
    (repo / "common.txt").write_text("root\n")
    git("add", ".")
    git("commit", "-qm", "root")
    root = git("rev-parse", "HEAD")
    git("checkout", "-qb", "A", root)
    (repo / "a.py").write_text("def a():\n    return 1\n")
    git("add", ".")
    git("commit", "-qm", "A")
    git("checkout", "-qb", "B", root)
    (repo / "b.py").write_text("def b():\n    return 2\n")
    git("add", ".")
    git("commit", "-qm", "B")
    git("checkout", "main")
    git("merge", "--no-ff", "--no-edit", "A")
    git("merge", "--no-ff", "--no-edit", "B")
    main = git("rev-parse", "HEAD")
    git("checkout", "-qb", "task", root)
    git("merge", "--no-ff", "--no-edit", "B")
    git("merge", "--no-ff", "--no-edit", "A")
    head = git("rev-parse", "HEAD")

    bases = land._merge_bases(repo, main, head)
    assert len(bases) == 2 and set(bases) == {git("rev-parse", "A"), git("rev-parse", "B")}
    tree, conflicts = land._merge_tree(repo, main, head)
    assert conflicts is None and tree == git("rev-parse", "main^{tree}")


def test_criss_cross_recovery_succeeds_only_for_a_proven_matching_tree(env, monkeypatch):
    from office import land

    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    head = _head_of(env, bare, "T1")
    _conflict(env, 1, head)
    monkeypatch.setattr(land, "_merge_bases", lambda *args: ["a" * 40, "b" * 40])
    code, out = env.office("land")
    assert code == 0 and "criss-cross ancestry: 2 merge bases" in out, out
    assert "matches the reviewed integration despite 2 merge bases" in out, out
    assert _main_tree(env, bare) == _integration_tree(env)


def test_criss_cross_tree_mismatch_refuses_unsafe_repair_without_pushing(env, monkeypatch):
    from office import land

    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    head = _head_of(env, bare, "T1")
    # This local bare fixture has no default HEAD until explicitly assigned.
    subprocess.run(["git", "--git-dir", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
    _advance_main(env, bare, "NOTES.md", "unreviewed\n")
    main = remote_head(bare, "main")
    _conflict(env, 1, head)
    monkeypatch.setattr(land, "_merge_bases", lambda *args: ["a" * 40, "b" * 40])
    code, out = env.office("land")
    assert code == 4 and "criss-cross ancestry: 2 merge bases" in out, out
    assert "clean merge may duplicate changes" in out and "independent review" in out, out
    assert "changed files: NOTES.md" in out, out
    assert _head_of(env, bare, "T1") == head and remote_head(bare, "main") == main
    assert "recovered" not in _task_pr(env, "T1")


def test_manual_recovery_instructions_work_with_merge_commit_revisions():
    from office import land
    instruction = land.COMPOSE_BY_HAND.format(base="main")
    assert "merge the accepted task revisions" in instruction
    assert "dependency order" in instruction and "do not blindly cherry-pick" in instruction
    assert "reviewed integration" in instruction


def test_a_real_conflict_refuses_naming_files_and_pushes_nothing(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    t1_head = _head_of(env, bare, "T1")
    _advance_main(env, bare, "calc.py", "def add(a, b):\n    return b + a  # main\n")
    main = remote_head(bare, "main")
    _conflict(env, 1, t1_head)
    code, out = env.office("land")
    assert code == 4 and "merge-conflict" in out and "calc.py" in out and "office land --rebase" in out, out
    assert _head_of(env, bare, "T1") == t1_head and remote_head(bare, "main") == main
    assert "recovered" not in _task_pr(env, "T1") and not _events(env, "pr.recovered")


def test_a_moved_remote_branch_refuses_branch_moved(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    branch = next(p["head"] for p in gh(env)["prs"] if " T1:" in p["title"])
    moved = _push_to_branch(env, bare, branch, "extra.txt", "not reviewed\n")
    assert moved != _accepted_commit(env, "T1")
    _conflict(env, 1, moved)
    main = remote_head(bare, "main")
    code, out = env.office("land")
    assert code == 4 and "branch-moved" in out and moved[:12] in out, out
    assert _head_of(env, bare, "T1") == moved and remote_head(bare, "main") == main
    assert not _events(env, "pr.recovered")


def test_a_tree_that_differs_from_the_integration_refuses_before_pushing(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    t1_head = _head_of(env, bare, "T1")
    _advance_main(env, bare, "NOTES.md", "unrelated\n")  # composes cleanly, but not into the reviewed tree
    main = remote_head(bare, "main")
    _conflict(env, 1, t1_head)
    code, out = env.office("land")
    assert code == 4 and "recovery-tree-mismatch" in out and "compose by hand" in out, out
    assert _head_of(env, bare, "T1") == t1_head and remote_head(bare, "main") == main
    assert "recovered" not in _task_pr(env, "T1")


def test_ask_mode_never_recovers_or_pushes(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    t1_head = _head_of(env, bare, "T1")
    _conflict(env, 1, t1_head)
    code, out = env.office("land")
    assert code == 0 and "office land --merge" in out, out
    assert _head_of(env, bare, "T1") == t1_head and not _events(env, "pr.recovered")
    assert not [c for c in gh(env)["calls"] if c[:2] == ["pr", "merge"]]


# ------------------------------------------------------------------ mid-land state

def _stall_t2_on_a_real_conflict(env, monkeypatch, method="merge"):
    """T1 merges; main moves only then, and T2 is reported unmergeable and really conflicts with it."""
    from office import land
    if method == "merge":
        bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    else:  # T2 must not build on T1, by `depends:` or by one dispatch of both: a squashed parent's child is restacked
        bare = github(env, monkeypatch, repo=SQUASH_ONLY)
        env.trust()
        env.script(**SCRIPT)
        start_inline(env, plan=_plan("merge").replace("depends: T1", "depends: none"), extra=("--issue", "7"))
        env.office("approve", "plan", "--quote", "go end to end", check=0)
        env.office("dispatch", "T1", check=0)
        env.office("dispatch", "T2", check=0)
        assert env.ojson("status")[1]["data"]["tasks"] == {"T1": "accepted", "T2": "accepted"}
    t2_head = _head_of(env, bare, "T2")
    real = land._merge_pinned

    def main_moves_after_t1(con, run, task, *args):
        proc = real(con, run, task, *args)
        if task["id"] == "T1":
            _advance_main(env, bare, "mul.py", "def mul(a, b):\n    return b * a  # main\n")
            _conflict(env, 2, t2_head)
        return proc

    with monkeypatch.context() as patch:
        patch.setattr(land, "_merge_pinned", main_moves_after_t1)
        code, out = env.office("land")
    assert code == 4 and "merge-conflict" in out and "mul.py" in out, out
    assert "merged so far: T1" in out, out  # the refusal names what the land already merged
    return bare, t2_head


def test_rebase_after_a_partial_merge_still_refuses_with_the_real_recovery(env, monkeypatch):
    bare, _ = _stall_t2_on_a_real_conflict(env, monkeypatch)
    assert gh(env)["prs"][0]["state"] == "merged"
    t2_head, main = _head_of(env, bare, "T2"), remote_head(bare, "main")
    calls = len(gh(env)["calls"])
    code, out = env.office("land", "--rebase")
    assert code == 4 and "already-merging" in out, out
    assert _head_of(env, bare, "T2") == t2_head and remote_head(bare, "main") == main and len(gh(env)["calls"]) == calls
    assert "recovered when it provably composes to the reviewed tree" in out and "by-hand" in out, out


def test_the_retargeted_base_is_recorded_so_a_retry_does_not_retarget_again(env, monkeypatch):
    bare, t2_head = _stall_t2_on_a_real_conflict(env, monkeypatch)
    assert _task_pr(env, "T2")["base"] == "main"
    edits = lambda: [c for c in gh(env)["calls"] if c[:2] == ["pr", "edit"] and "--base" in c and c[2] == "2"]
    assert len(edits()) == 1
    code, out = env.office("land")
    assert code == 4 and "merge-conflict" in out, out
    assert len(edits()) == 1 and _head_of(env, bare, "T2") == t2_head


# ------------------------------------------------------------------ leases

def test_restack_pushes_with_an_explicit_lease(env, monkeypatch):
    pushes = []
    real = prs.push

    def spy(run, dispatch, **kw):
        pushes.append((dispatch["branch"], kw))
        return real(run, dispatch, **kw)

    monkeypatch.setattr(prs, "push", spy)
    bare, _, _ = _run(env, monkeypatch, _plan("merge"), repo=SQUASH_ONLY)
    pushes.clear()
    code, out = env.office("land")
    assert code == 0, out
    forced = [(b, kw) for b, kw in pushes if kw.get("force")]
    assert len(forced) == 1 and forced[0][1]["expected"] == _accepted_commit(env, "T2"), pushes


def test_push_leases_force_to_the_expected_sha_and_refuses_a_bare_force(monkeypatch):
    seen = []

    def fake_run(args, **kw):
        seen.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(prs.subprocess, "run", fake_run)
    d = {"worktree": "/wt", "branch": "office/x/T1"}
    assert prs.push({}, d, commit="abc", force=True, expected="def")[0]
    assert "--force-with-lease=refs/heads/office/x/T1:def" in seen[-1] and "--force-with-lease" not in seen[-1]
    assert prs.push({}, d, commit="abc")[0] and not any(a.startswith("--force") for a in seen[-1])
    with pytest.raises(ValueError):
        prs.push({}, d, commit="abc", force=True)


def test_recovery_waits_for_github_to_show_the_pushed_head(monkeypatch):
    from office import land
    from office.state import Refused
    heads = iter(["old", "old", "new"])
    monkeypatch.setattr(land, "_gh", lambda run, *a, **k: subprocess.CompletedProcess(
        a, 0, json.dumps({"headRefOid": next(heads)}), ""))
    monkeypatch.setattr("time.sleep", lambda s: None)
    land._await_head({}, 1, "new")  # returns once the PR shows the pushed head
    monkeypatch.setattr(land, "_gh", lambda run, *a, **k: subprocess.CompletedProcess(
        a, 0, json.dumps({"headRefOid": "old"}), ""))
    with pytest.raises(Refused) as exc:
        land._await_head({}, 1, "new", tries=3)
    assert exc.value.category == "head-not-synced"


def test_a_branch_policy_refusal_is_not_recovered_or_pushed(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    t1_head = _head_of(env, bare, "T1")
    s = gh(env)
    s["merge_error"] = {"1": "X Pull request #1 is not mergeable: the base branch policy prohibits the merge."}
    (env.tmp / "gh.json").write_text(json.dumps(s))
    code, out = env.office("land")
    assert code == 4 and "merge-failed" in out and "policy" in out, out
    assert _head_of(env, bare, "T1") == t1_head and not _events(env, "pr.recovered")


@pytest.mark.parametrize("mergeable,state", [("UNKNOWN", "UNKNOWN"), ("MERGEABLE", "BEHIND"), ("MERGEABLE", "DRAFT"),
                                              ("UNKNOWN", "BLOCKED")], ids=["unknown", "not-up-to-date", "draft", "blocked"])
def test_recovery_runs_only_when_github_reports_conflicting_or_dirty(env, monkeypatch, mergeable, state):
    """`gh pr merge` can say "not mergeable" for reasons that are no conflict: GitHub's own mergeability decides."""
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    t1_head = _head_of(env, bare, "T1")
    s = gh(env)
    s["merge_error"] = {"1": "X Pull request #1 is not mergeable: the merge commit cannot be cleanly created."}
    s["mergeable"], s["merge_state"] = mergeable, state
    (env.tmp / "gh.json").write_text(json.dumps(s))
    code, out = env.office("land")
    assert code == 4 and "merge-failed" in out, out
    calls = gh(env)["calls"]
    assert ["pr", "view", "1", "--json", "mergeable,mergeStateStatus"] in calls, calls
    assert _head_of(env, bare, "T1") == t1_head and not _events(env, "pr.recovered"), "nothing was pushed"
    assert "recovered" not in _task_pr(env, "T1") and "recovering" not in _task_pr(env, "T1")


def test_a_conflicting_state_alone_does_not_recover_a_merge_that_failed_for_another_reason(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    t1_head = _head_of(env, bare, "T1")
    _conflict(env, 1, t1_head)
    s = gh(env)
    s["merge_error"] = {"1": "X Pull request #1 is not mergeable: the base branch policy prohibits the merge."}
    (env.tmp / "gh.json").write_text(json.dumps(s))
    code, out = env.office("land")
    assert code == 4 and "merge-failed" in out and _head_of(env, bare, "T1") == t1_head, out


def test_a_recovery_push_that_timed_out_does_not_claim_it_pushed_nothing(env, monkeypatch):
    real = prs.push
    monkeypatch.setattr(prs, "push", lambda run, dispatch, **kw: (False, "push timed out after 120s") if kw.get("force") else real(run, dispatch, **kw))
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    _conflict(env, 1, _head_of(env, bare, "T1"))
    code, out = env.office("land")
    assert code == 4 and "recovery-push-failed" in out and "timed out" in out, out
    assert "recovery pushed nothing" not in out and "may already hold the recovery merge" in out, out
    rec = _task_pr(env, "T1")["recovering"]
    assert rec["commit"][:12] in out, (rec, out)  # the head a retry will recognise as Office's own


def test_a_recovery_push_that_failed_outright_still_says_it_pushed_nothing(env, monkeypatch):
    real = prs.push
    monkeypatch.setattr(prs, "push", lambda run, dispatch, **kw: (False, "remote: permission denied") if kw.get("force") else real(run, dispatch, **kw))
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    _conflict(env, 1, _head_of(env, bare, "T1"))
    code, out = env.office("land")
    assert code == 4 and "recovery-push-failed" in out and "recovery pushed nothing" in out, out


def test_recovery_pushes_from_the_task_worktree_and_a_push_timeout_is_a_refusal(monkeypatch):
    def slow(args, **kw):
        raise subprocess.TimeoutExpired(args, 120)

    monkeypatch.setattr(prs.subprocess, "run", slow)
    ok, err = prs.push({}, {"worktree": "/wt", "branch": "b"}, commit="abc")
    assert not ok and "timed out" in err


def test_a_restacked_child_is_recognised_and_recovered_on_squash(env, monkeypatch):
    """The head land itself pushed when it restacked the child is a head Office knows (not branch-moved)."""
    real, restacks = prs.push, []

    def push_then_report_conflict(run, dispatch, **kw):
        ok, err = real(run, dispatch, **kw)
        if kw.get("force") and ok and not restacks:  # the restack push; the recovery's own push comes later
            restacks.append(dispatch["branch"])
            _conflict(env, 2, remote_head(Path(env.tmp / "origin.git"), dispatch["branch"]))
        return ok, err

    monkeypatch.setattr(prs, "push", push_then_report_conflict)
    bare, _, _ = _run(env, monkeypatch, _plan("merge"), repo=SQUASH_ONLY)
    code, out = env.office("land")
    assert code == 0 and "T2 #2 was not mergeable" in out, out
    assert _main_tree(env, bare) == _integration_tree(env)
    pr = _task_pr(env, "T2")
    assert pr["restacked"]["base"] == "main" and pr["recovered"]["from"] == pr["restacked"]["commit"], pr
    assert pr["recovered"]["from"] != _accepted_commit(env, "T2") and "recovering" not in pr


def test_a_restacked_child_is_not_restacked_again_on_retry(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"), repo=SQUASH_ONLY)
    s = gh(env)
    s["merge_error"] = {"2": "X Pull request #2 is not mergeable: the base branch policy prohibits the merge."}
    (env.tmp / "gh.json").write_text(json.dumps(s))
    code, out = env.office("land")
    assert code == 4 and "merge-failed" in out, out
    restacked = _task_pr(env, "T2")["restacked"]["commit"]
    pushes = lambda: [c for c in gh(env)["calls"] if c[:3] == ["pr", "edit", "2"] and "--base" in c]
    s = gh(env)
    s["merge_error"] = {}
    (env.tmp / "gh.json").write_text(json.dumps(s))
    code, out = env.office("land")
    assert code == 0 and "T2 #2 merged" in out, out
    assert len(pushes()) == 1 and _main_tree(env, bare) == _integration_tree(env)
    assert restacked == _task_pr(env, "T2")["restacked"]["commit"]


def test_rebase_method_is_never_recovered_by_pushing_a_merge_commit(env, monkeypatch):
    repo = {**SQUASH_ONLY, "squashMergeAllowed": False, "rebaseMergeAllowed": True}
    bare, _, _ = _run(env, monkeypatch, _plan("merge"), repo=repo)
    t1_head = _head_of(env, bare, "T1")
    _conflict(env, 1, t1_head)
    code, out = env.office("land")
    assert code == 4 and "merge-failed" in out and not _events(env, "pr.recovered"), out
    assert _head_of(env, bare, "T1") == t1_head


def test_a_second_recovery_of_an_already_recovered_head_refuses(env, monkeypatch):
    real = prs.push

    def push_then_stay_conflicting(run, dispatch, **kw):
        ok, err = real(run, dispatch, **kw)
        if kw.get("force") and ok:  # GitHub still calls the recovered head unmergeable
            _conflict(env, 1, remote_head(env.tmp / "origin.git", dispatch["branch"]))
        return ok, err

    monkeypatch.setattr(prs, "push", push_then_stay_conflicting)
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    _conflict(env, 1, _head_of(env, bare, "T1"))
    code, out = env.office("land")
    assert code == 4 and "merge-failed" in out, out
    rec = _task_pr(env, "T1")["recovered"]
    code, out = env.office("land")
    assert code == 4 and "not-mergeable" in out and "earlier recovery" in out, out
    assert _head_of(env, bare, "T1") == rec["commit"]  # no second merge commit was stacked on it


def test_a_land_killed_after_the_recovery_push_still_knows_the_head_is_its_own(env, monkeypatch):
    real = prs.push

    def push_then_die(run, dispatch, **kw):
        real(run, dispatch, **kw)
        raise KeyboardInterrupt("killed after the push")

    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    monkeypatch.setattr(prs, "push", push_then_die)
    _conflict(env, 1, _head_of(env, bare, "T1"))
    assert env.office("land")[0] == 130
    pushed = _head_of(env, bare, "T1")
    pr = _task_pr(env, "T1")
    assert pr["recovering"]["commit"] == pushed and "recovered" not in pr, pr
    monkeypatch.setattr(prs, "push", real)
    _conflict(env, 1, pushed)  # GitHub still calls it unmergeable
    code, out = env.office("land")
    assert code == 4 and "branch-moved" not in out and "earlier recovery" in out, out


def test_main_already_holding_the_same_change_recovers_with_main_folded_in(env, monkeypatch):
    """An ancestry-only conflict: main has T1's change under another commit, so main is not an ancestor of the PR head."""
    from conftest import GOOD_ADD
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    t1_head = _head_of(env, bare, "T1")
    _advance_main(env, bare, "calc.py", GOOD_ADD)
    main = remote_head(bare, "main")
    assert subprocess.run(["git", "--git-dir", str(bare), "merge-base", "--is-ancestor", main, t1_head]).returncode == 1
    _conflict(env, 1, t1_head)
    code, out = env.office("land")
    assert code == 0 and "T1 #1 was not mergeable" in out, out
    rec = _task_pr(env, "T1")["recovered"]
    parents = env.git("--git-dir", str(bare), "rev-list", "--parents", "-n1", rec["commit"]).split()[1:]
    assert parents == [t1_head, main], parents  # the recovery commit folds in the default branch's tip
    assert _main_tree(env, bare) == _integration_tree(env)


def test_mid_land_recovery_of_the_second_pr_matches_the_integration_tree(env, monkeypatch):
    from conftest import GOOD_MUL
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    t2_head = _head_of(env, bare, "T2")
    _advance_main(env, bare, "mul.py", GOOD_MUL)  # main already holds T2's change
    _conflict(env, 2, t2_head)
    code, out = env.office("land")
    assert code == 0 and "T1 #1 merged" in out and "T2 #2 was not mergeable" in out, out
    assert _main_tree(env, bare) == _integration_tree(env)
    assert _task_pr(env, "T2")["recovered"]["from"] == t2_head and "recovered" not in _task_pr(env, "T1")


def test_a_competing_push_between_the_proof_and_the_push_is_refused_by_the_lease(env, monkeypatch):
    real, raced = prs.push, []

    def race_then_push(run, dispatch, **kw):
        if kw.get("force") and not raced:
            raced.append(_push_to_branch(env, bare, dispatch["branch"], "race.txt", "competing\n"))
        return real(run, dispatch, **kw)

    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    _conflict(env, 1, _head_of(env, bare, "T1"))
    monkeypatch.setattr(prs, "push", race_then_push)
    code, out = env.office("land")
    assert code == 4 and "recovery-push-failed" in out, out
    assert _head_of(env, bare, "T1") == raced[0] and "recovered" not in _task_pr(env, "T1")


def test_a_failed_retarget_after_the_restack_push_does_not_restack_again(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"), repo=SQUASH_ONLY)
    real, forced = prs.push, []
    monkeypatch.setattr(prs, "push", lambda run, d, **kw: (forced.append(d["branch"]) if kw.get("force") else None,
                                                           real(run, d, **kw))[1])
    s = gh(env)
    s["edit_failures"] = {"2": 1}
    (env.tmp / "gh.json").write_text(json.dumps(s))
    code, out = env.office("land")
    assert code == 4 and "retarget-failed" in out, out
    restacked = _task_pr(env, "T2")["restacked"]["commit"]
    assert restacked == _head_of(env, bare, "T2") and _task_pr(env, "T2")["base"] != "main"
    code, out = env.office("land")
    assert code == 0 and "T2 #2 merged (squash)" in out, out
    assert _main_tree(env, bare) == _integration_tree(env)
    assert len(forced) == 1, forced  # the retry only retargets


def test_a_git_without_merge_tree_write_tree_refuses_with_the_by_hand_steps(monkeypatch, tmp_path):
    from office import land
    from office.state import Refused
    monkeypatch.setattr(land, "_git", lambda *a, **k: subprocess.CompletedProcess(a, 129, "", "usage: git merge-tree"))
    with pytest.raises(Refused) as exc:
        land._merge_tree(tmp_path, "a" * 40, "b" * 40)
    assert exc.value.category == "recovery-failed" and "git >= 2.38" in exc.value.message and "compose by hand" in exc.value.next_step


def test_1624_a_conflict_of_a_later_pr_refuses_before_the_first_merge_and_rebase_goes_on(env, monkeypatch):
    """main moved during the run and only T2 conflicts with it: T1 must not be merged first."""
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    _advance_main(env, bare, "mul.py", "def mul(a, b):\n    return b * a  # main\n")
    main = remote_head(bare, "main")
    _conflict(env, 2, _head_of(env, bare, "T2"))
    code, out = env.office("land")
    assert code == 4 and "merge-conflict" in out and "T2 conflicts" in out and "mul.py" in out, out
    assert "nothing was merged" in out and "office land --rebase" in out, out
    assert [p["state"] for p in gh(env)["prs"]] == ["open", "open"] and remote_head(bare, "main") == main
    code, out = env.office("land", "--rebase")
    assert "already-merging" not in out and code == 0, out


def test_1624_a_moved_default_branch_without_a_conflict_still_lands(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    _advance_main(env, bare, "NOTES.md", "unrelated\n")
    code, out = env.office("land")
    assert code == 0 and "T1 #1 merged" in out and "T2 #2 merged" in out, out


@pytest.mark.parametrize("method", ["merge", "squash"])
def test_1624_a_partly_landed_run_stops_before_the_next_merge_when_a_later_pr_conflicts(env, monkeypatch, method):
    bare, _ = _stall_t2_on_a_real_conflict(env, monkeypatch, method)
    merges = [c for c in gh(env)["calls"] if c[:2] == ["pr", "merge"]]
    code, out = env.office("land")
    assert code == 4 and "merge-conflict" in out and "nothing more was merged" in out and "compose by hand" in out, out
    assert "office land --rebase" not in out, "it is refused once a PR is merged"
    assert [c for c in gh(env)["calls"] if c[:2] == ["pr", "merge"]] == merges


def test_1624_a_pr_merged_outside_office_does_not_hide_the_conflict_of_a_later_one(env, monkeypatch):
    from office import land
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    t1 = _head_of(env, bare, "T1")
    clone = env.tmp / "outside"
    subprocess.run(["git", "clone", "-q", "--branch", "main", str(bare), str(clone)], check=True)
    for args in (("config", "user.name", "t"), ("config", "user.email", "t@t"), ("merge", "-q", "--no-ff", "-m", "by hand", t1)):
        subprocess.run(["git", "-C", str(clone), *args], check=True)
    (clone / "mul.py").write_text("def mul(a, b):\n    return b * a  # main\n")
    for args in (("add", "mul.py"), ("commit", "-qm", "main moved"), ("push", "-q", "origin", "main")):
        subprocess.run(["git", "-C", str(clone), *args], check=True)
    view = land._view_pr
    monkeypatch.setattr(land, "_view_pr", lambda run, number: {"state": "MERGED", "base": "main", "head": t1} if number == 1
                        else view(run, number))
    code, out = env.office("land")
    assert code == 4 and "merge-conflict" in out and "T2 conflicts" in out and "nothing more was merged" in out, out
    assert not [c for c in gh(env)["calls"] if c[:2] == ["pr", "merge"]]


def test_1624_a_default_branch_that_cannot_be_read_stops_the_land_before_any_merge(env, monkeypatch):
    from office import land
    _run(env, monkeypatch, _plan("merge"))
    real = land._git
    monkeypatch.setattr(land, "_git", lambda repo, *args, **kw: subprocess.CompletedProcess(args, 128, "", "no route to host")
                        if args == ("fetch", "-q", "origin", "main") else real(repo, *args, **kw))
    code, out = env.office("land")
    assert code == 4 and "fetch-failed" in out and "nothing was merged" in out, out
    assert [p["state"] for p in gh(env)["prs"]] == ["open", "open"]


@pytest.mark.parametrize("old_git", [False, True])
def test_1624_only_a_git_too_old_for_the_check_goes_on_without_it(env, monkeypatch, old_git):
    from office import land
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    _advance_main(env, bare, "NOTES.md", "unrelated\n")
    real = land._git

    def git(repo, *args, **kw):
        if args[:2] == ("merge-tree", "--write-tree") and (old_git or len(set(args[-2:])) == 2):
            return subprocess.CompletedProcess(args, 129 if old_git else 128, "", "it failed")
        return real(repo, *args, **kw)

    monkeypatch.setattr(land, "_git", git)
    code, out = env.office("land")
    if old_git:
        assert code == 0 and "T2 #2 merged" in out, out
    else:
        assert code == 4 and "git merge-tree" in out and [p["state"] for p in gh(env)["prs"]] == ["open", "open"], out
