"""#1719: a repaired lane lands as one PR.

Each land here is the real `office land` against a real bare git origin. GitHub is the scripted fake `gh`, so these
show the git result, the pinned head and the order of calls, never GitHub's branch protection, merge queue or how
it marks a member PR whose commits reached the default branch.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from conftest import GOOD_ADD, GOOD_MUL, start_inline
from office import briefs, contract, db, jobs, land, paths, prs, state
from tests import pg_cluster
from tests.storage import helpers
from test_land import SQUASH_ONLY, _integration_tree, _main_tree
from test_task_prs import gh, github, remote_head

GOOD_SUB = "def sub(a, b):\n    return a - b\n"
GOOD_NEG = "def neg(a):\n    return -a\n"
REPAIRED_ADD = "def add(a, b):\n    return b + a\n"  # the same line T1 wrote
REPAIRED_SUB = "def sub(a, b):\n    return -(b - a)\n"
APPROVED = {"reply": "VERDICT: APPROVED\nNEXT proceed"}
MERGE = ("land", "--merge", "--quote", "merge the lane")
MEMBERS = ["T1", "T2", "T3"]
REBASE_ONLY = {"nameWithOwner": "o/r", "defaultBranchRef": {"name": "main"}, "mergeCommitAllowed": False,
               "squashMergeAllowed": False, "rebaseMergeAllowed": True}


def _task_block(tid: str, file: str, check: str, depends: str) -> str:
    return (f"### {tid}: Implement {file}\nscope: {file}\ndepends: {depends}\nchecks: python3 -c \"{check}\"\n"
            "task_size: M\ntask_size_rationale: fixture task sized M so the plan passes the unsized-task refusal\n"
            f"accept:\n- {file} works\nvisual: none\n\n")


def _plan(end_state: str = "merge", *extra: str) -> str:
    tasks = [_task_block("T1", "calc.py", "import calc; assert calc.add(2, 3) == 5", "none"),
             _task_block("T2", "mul.py", "import mul; assert mul.mul(2, 3) == 6", "T1"),
             _task_block("T3", "sub.py", "import sub; assert sub.sub(3, 2) == 1", "T2"), *extra]
    return (f"# Plan\n\n## Requirements\ndone:\n- add, mul and sub exist\nblast_radius: repo\nend_state: {end_state}\n"
            "\n## Tasks\n" + "".join(tasks))


def _stack(env, monkeypatch, *, plan: str | None = None, mode: str = "lane", add: str = GOOD_ADD,
           dispatch: tuple[str, ...] = tuple(MEMBERS), **gh_state) -> Path:
    """T1 <- T2 <- T3 accepted and their lane review APPROVED."""
    bare = github(env, monkeypatch, **gh_state)
    env.trust()
    env.script(executor=[{"write": {"calc.py": add}, "submit": True}, {"write": {"mul.py": GOOD_MUL}, "submit": True},
                         {"write": {"sub.py": GOOD_SUB}, "submit": True},
                         {"write": {"neg.py": GOOD_NEG}, "submit": True}],
               convergence_reviewer=[APPROVED])
    start_inline(env, plan=plan or _plan(), extra=("--set", f"review.repair_mode={mode}"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *dispatch, check=0)
    tasks = env.ojson("status")[1]["data"]["tasks"]
    assert [tasks[t] for t in dispatch] == ["accepted"] * len(dispatch), tasks
    return bare


def _run(env) -> dict:
    con = env.con()
    try:
        return state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    finally:
        con.close()


def _task(env, tid: str) -> dict:
    con = env.con()
    try:
        return state.get_task(con, _run(env)["id"], tid)
    finally:
        con.close()


def _commit_of(env, tid: str) -> str:
    con = env.con()
    try:
        return con.execute("SELECT commit_sha FROM revisions WHERE id=?",
                           (_task(env, tid)["accepted_revision_id"],)).fetchone()[0]
    finally:
        con.close()


def _lane_repair():
    """Imported late, so this module still collects against a tree that does not have it."""
    from office import lane_repair
    return lane_repair


def _create(env, members=tuple(MEMBERS), lane: str = "L-T1") -> str:
    con, run = env.con(), _run(env)
    try:
        with db.transaction(con, run["id"]):
            rid = _lane_repair().create(con, run, lane, list(members), findings=["the sum must commute"])["id"]
        jobs.run_pending(con, run["id"])
        return rid
    finally:
        con.close()


def _repair(env, files: dict[str, str]) -> str:
    """Create the lane's repair record and have a hand-driven executor commit `files` on the composed lane commit
    the reviewer judged. Returns the repair's id once it is accepted and its lane converged again."""
    composed = _run(env)["landing"]["convergence"]["L-T1"]["commit"]
    rid = _create(env)
    env.office("dispatch", rid, env={"OFFICE_WORKER_LAUNCHER": "external"}, check=0)
    con, run = env.con(), _run(env)
    try:
        dispatch = state.get_dispatch(con, _task(env, rid)["current_dispatch_id"])
    finally:
        con.close()
    wt = Path(dispatch["worktree"])
    env.git("reset", "-q", "--hard", composed, cwd=wt)
    for name, text in files.items():
        (wt / name).write_text(text)
    env.git("add", "--", *files, cwd=wt)
    env.git("-c", "user.email=a@b", "-c", "user.name=w", "commit", "-qm", "repair", cwd=wt)
    head = env.git("rev-parse", "HEAD", cwd=wt).strip()
    lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
    (wt / briefs.LEDGER_FILE).write_text(f"COMMIT {head}\nROUND 1\n{lenses}")
    worker = {"OFFICE_RUN_ID": run["id"], "OFFICE_DISPATCH_ID": dispatch["id"], "OFFICE_TASK_ID": rid,
              "OFFICE_ROLE": "executor"}
    env.office("submit", cwd=wt, env=worker, check=0)
    tasks = env.ojson("status")[1]["data"]["tasks"]
    assert set(tasks.values()) == {"accepted"}, tasks
    assert _commit_of(env, rid) == head
    env.git("merge-base", "--is-ancestor", composed, head)
    return rid


def _prs(env) -> dict[str, dict]:
    return {p["head"].rsplit("/", 1)[-1]: p for p in gh(env)["prs"]}


def _merges(env) -> list[list[str]]:
    return [c for c in gh(env)["calls"] if c[:2] == ["pr", "merge"]]


def _set_gh(env, **fields) -> None:
    (env.tmp / "gh.json").write_text(json.dumps({**gh(env), **fields}))


def _hand_merge(env, tid: str, method: str = "--merge") -> None:
    """Somebody merges the task's PR on GitHub, outside Office."""
    subprocess.run([str(env.bin / "gh"), "pr", "merge", str(_prs(env)[tid]["number"]), method], cwd=env.repo,
                   check=True, capture_output=True)


def _push_onto(env, tid: str, path: str, text: str) -> str:
    """Someone else pushes one more commit to the task's branch."""
    branch = _prs(env)[tid]["head"]
    wt = env.tmp / f"other-{tid}"
    env.git("fetch", "-q", "origin", branch)
    env.git("worktree", "add", "-q", "--detach", str(wt), "FETCH_HEAD")
    (wt / path).write_text(text)
    env.git("add", "--", path, cwd=wt)
    env.git("-c", "user.email=x@y", "-c", "user.name=x", "commit", "-qm", "someone else", cwd=wt)
    env.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=wt)
    return env.git("rev-parse", "HEAD", cwd=wt).strip()


def _assert_covered(env, number: int) -> None:
    for tid in MEMBERS:
        pr = _task(env, tid)["pr"]
        assert pr["merged"] is True and pr["landed_by"] == "X1" and pr["base"] == "main", (tid, pr)


# ------------------------------------------------------------------ the pin

def test_only_a_convergence_run_started_with_lane_pins_it(env):
    env.office("start", "default", "--planner", "inline", check=0)
    env.office("start", "asked", "--planner", "inline", "--set", "review.repair_mode=lane", check=0)
    env.office("start", "legacy", "--planner", "inline", "--set", "review.repair_mode=lane",
               "--set", "review.contract=v3.1", check=0)
    con = env.con()
    pinned = {r["goal"]: contract.has_lane_repair(state.get_run(con, r["id"]))
              for r in con.execute("SELECT id, goal FROM runs").fetchall()}
    keys = {r["goal"]: "lane_repair" in state.get_run(con, r["id"])["gates"]
            for r in con.execute("SELECT id, goal FROM runs").fetchall()}
    assert pinned == keys == {"default": False, "asked": True, "legacy": False}


@pytest.mark.parametrize("value", ["lanes", "true", "3", "''", "[lane]"])
def test_any_other_repair_mode_is_refused_at_start(env, value):
    code, out = env.office("start", "g", "--planner", "inline", "--set", f"review.repair_mode={value}")
    assert code == 2 and "bad-config" in out and "review.repair_mode must be lane or task" in out, out
    assert not paths.runs_db().exists() or env.con().execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_applying_routing_never_adds_the_pin(env):
    start_inline(env)
    before = _run(env)["gates"]
    env.office("config", "review.repair_mode", "lane", check=0)
    env.office("config", "--run", _run(env)["id"][:8], "--apply-routing", "--quote", "use my config", check=0)
    assert _run(env)["gates"] == before and "lane_repair" not in before


def test_upgrade_never_adds_the_pin(env):
    from test_discovery_pinning import _register
    old, new = ({"OFFICE_VERSION_OVERRIDE": v} for v in ("3.9.0", "4.0.0"))
    env.office("start", "old run", "--planner", "inline", env=old, check=0)
    before = _run(env)["gates"]
    env.office("config", "review.repair_mode", "lane", check=0)
    _register(env, "3.9.0")
    _register(env, "4.0.0")
    env.office("upgrade", _run(env)["id"][:8], "--apply", env=new, check=0)
    assert _run(env)["office_version"] == "4.0"
    assert _run(env)["gates"] == before and "lane_repair" not in before


# ------------------------------------------------------------------ the record

def _schema(env) -> dict:
    con = env.con()
    try:
        names = sorted(db.table_names(con))
        return {t: sorted(db.column_names(con, t)) for t in names}
    finally:
        con.close()


def test_the_record_is_one_task_row_made_once_with_no_schema_change(env):
    start_inline(env, plan=_plan(), extra=("--set", "review.repair_mode=lane"))
    env.office("approve", "plan", "--quote", "go", check=0)
    before = _schema(env)
    rid = _create(env)
    assert rid == "X1" and _create(env) == "X1"
    repair = _task(env, rid)
    assert repair["descriptor"]["lane_repair"] == {"lane": "L-T1"} and repair["descriptor"]["task_size"] == "M"
    assert repair["depends"] == MEMBERS and repair["scope"] == ["calc.py", "mul.py", "sub.py"]
    assert repair["checks"] == [c for t in MEMBERS for c in _task(env, t)["checks"]]
    assert repair["accept"] == ["the sum must commute", "calc.py works", "mul.py works", "sub.py works"]
    con, run = env.con(), _run(env)
    assert _lane_repair().covered(con, run) == dict.fromkeys(MEMBERS, "X1")
    assert [t["id"] for t in _lane_repair().repairs(con, run)] == ["X1"]
    assert _lane_repair().covered(con, {**run, "gates": {**run["gates"], "lane_repair": None}}) == {}
    assert _schema(env) == before
    con.execute("UPDATE tasks SET status='cancelled' WHERE id='T3'")
    con.commit()
    assert _lane_repair().covered(con, run) == {"T1": "X1", "T2": "X1"}


@pytest.mark.parametrize("mode,members,why", [("task", MEMBERS, "lane-repair-off"),
                                              ("lane", ["T1"], "lane-repair-members"),
                                              ("lane", ["T1", "T9"], "lane-repair-members")])
def test_a_record_needs_the_pin_and_two_live_members(env, mode, members, why):
    start_inline(env, plan=_plan(), extra=("--set", f"review.repair_mode={mode}"))
    env.office("approve", "plan", "--quote", "go", check=0)
    with pytest.raises(state.Refused) as refused:
        _create(env, members)
    assert refused.value.category == why
    assert _task(env, "X1") is None


@pytest.fixture(scope="module")
def cluster():
    if reason := pg_cluster.unavailable_reason():
        if pg_cluster.required():
            pytest.fail(f"OFFICE_REQUIRE_POSTGRES=1: {reason}", pytrace=False)
        pytest.skip(reason)
    server = pg_cluster.Cluster()
    server.start()
    yield server
    server.destroy()


def test_the_marker_survives_a_move_to_the_other_engine_and_back(env, cluster):
    start_inline(env, plan=_plan(), extra=("--set", "review.repair_mode=lane"))
    env.office("approve", "plan", "--quote", "go", check=0)
    _create(env)
    path = paths.runs_db()
    first = helpers.backend(path)  # SQLite, or Postgres under --backend postgres
    marked = _task(env, "X1")["descriptor"]
    for to in (("postgres", "sqlite") if first == "sqlite" else ("sqlite", "postgres")):
        if to == "postgres":
            helpers.target(cluster, path)
        helpers.move_to(path, to)
        assert helpers.backend(path) == to
        assert _task(env, "X1")["descriptor"] == marked
        con = env.con()
        assert _lane_repair().covered(con, _run(env)) == dict.fromkeys(MEMBERS, "X1")
        con.close()
    assert helpers.backend(path) == first


# ------------------------------------------------------------------ landing

@pytest.mark.parametrize("method,repo", [("merge", None), ("squash", SQUASH_ONLY)])
def test_a_repaired_lane_lands_as_one_pr(env, monkeypatch, method, repo):
    bare = _stack(env, monkeypatch, **({"repo": repo} if repo else {}))
    rid = _repair(env, {"calc.py": REPAIRED_ADD})
    head = _commit_of(env, rid)
    code, out = env.office(*MERGE)
    assert code == 0, out
    lane = _prs(env)["X1"]
    assert _merges(env) == [["pr", "merge", str(lane["number"]), f"--{method}", "--match-head-commit", head]], out
    assert (lane["state"], lane["base"], lane["merged_head"]) == ("merged", "main", head)
    assert _main_tree(env, bare) == _integration_tree(env) == env.git("rev-parse", f"{head}^{{tree}}").strip()
    for tid in MEMBERS:
        member = _prs(env)[tid]
        assert member["state"] == "closed", member
        assert any(f"landed through lane PR #{lane['number']} (X1)" in c for c in member["comments"]), member
        assert not any(c.startswith("REVIEW: APPROVED") for c in member["comments"]), member
        assert f"Lands through the lane PR of X1 (#{lane['number']})" in member["body"], member["body"]
    assert "Lane PR: lands T1, T2, T3." in lane["body"], lane["body"]
    (approval,) = [c for c in lane["comments"] if c.startswith("REVIEW: APPROVED head ")]
    assert approval.splitlines()[0] == f"REVIEW: APPROVED head {head}"
    con = env.con()
    gate = con.execute("SELECT id, round FROM gates WHERE kind='convergence_review' AND scope='L-T1' "
                       "ORDER BY created_at DESC LIMIT 1").fetchone()
    assert (f"Lane PR: L-T1 convergence review APPROVED (gate {gate['id']}, round {gate['round']}). It lands T1, T2, T3"
            in approval), approval
    _assert_covered(env, lane["number"])
    env.office("close", check=0)


def test_the_ask_listing_names_the_lane_pr_once(env, monkeypatch):
    _stack(env, monkeypatch, plan=_plan("ask"))
    _repair(env, {"calc.py": REPAIRED_ADD})
    code, out = env.office("land")
    assert code == 0, out
    assert "X1 https://github.com/o/r/pull/4 (lane PR: lands T1, T2, T3)" in out, out
    assert not any(f"/pull/{n}" in out for n in (1, 2, 3)), out


def test_member_prs_are_not_marked_ready_once_a_repair_exists(env, monkeypatch):
    _stack(env, monkeypatch)
    _create(env)
    state_ = gh(env)
    for pr in state_["prs"]:
        pr["draft"] = True
    (env.tmp / "gh.json").write_text(json.dumps(state_))
    con, run = env.con(), _run(env)
    with db.transaction(con, run["id"]):
        prs.queue(con, run, "T1", "accepted", "again")
    ready = [c for c in gh(env)["calls"] if c[:2] == ["pr", "ready"]]
    jobs.run_pending(con, run["id"])
    assert [c for c in gh(env)["calls"] if c[:2] == ["pr", "ready"]] == ready
    assert _prs(env)["T1"]["draft"] is True


def _break_member(env) -> str:
    con = env.con()
    rev = _task(env, "T2")["accepted_revision_id"]
    commit = _commit_of(env, "T2")
    other = env.git("-c", "user.email=a@b", "-c", "user.name=w", "commit-tree", f"{commit}^{{tree}}", "-p", commit,
                    "-m", "not in the repair").strip()
    con.execute("UPDATE revisions SET commit_sha=? WHERE id=?", (other, rev))
    con.commit()
    return "repair-misses-member: T2's accepted commit"


def _recheck_review(env) -> str:
    con = env.con()
    con.execute("UPDATE gates SET verdict='RECHECK' WHERE kind='convergence_review' AND scope='L-T1'")
    con.commit()
    return "lane-review-missing: lane L-T1 has no approving review"


def _review_of_an_older_composition(env) -> str:
    con, run = env.con(), _run(env)
    old = con.execute("SELECT input_key FROM gates WHERE kind='convergence_review' AND scope='L-T1' "
                      "ORDER BY created_at LIMIT 1").fetchone()[0].rsplit(":", 1)[-1]
    landing = run["landing"]
    landing["convergence"]["L-T1"]["commit"] = old
    con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
    con.commit()
    return "lane-review-missing: lane L-T1 has no approving review"


@pytest.mark.parametrize("spoil", [_break_member, _recheck_review, _review_of_an_older_composition])
def test_land_refuses_before_any_merge_without_the_proof(env, monkeypatch, spoil):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    before = remote_head(bare, "main")
    expected = spoil(env)
    code, out = env.office(*MERGE)
    assert code == 4 and expected in out, out
    assert _merges(env) == [] and remote_head(bare, "main") == before
    assert not any(c.startswith("REVIEW: APPROVED") for p in gh(env)["prs"] for c in p["comments"])


def test_a_lane_converged_only_on_a_waiver_still_refuses(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _recheck_review(env)
    con, run = env.con(), _run(env)
    landing = run["landing"]
    landing["convergence"]["L-T1"].update(status="waived", basis="waived")
    con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
    con.commit()
    before = remote_head(bare, "main")
    code, out = env.office(*MERGE)
    assert code == 4 and "no-approving-review" in out and "X1" in out, out
    assert _merges(env) == [] and remote_head(bare, "main") == before


def test_a_rebase_only_repository_refuses_a_repaired_lane_before_any_merge(env, monkeypatch):
    bare = _stack(env, monkeypatch, repo=REBASE_ONLY)
    _repair(env, {"calc.py": REPAIRED_ADD})
    before = remote_head(bare, "main")
    code, out = env.office(*MERGE)
    assert code == 4 and "lane-pr-rebase" in out, out
    assert "allow merge commits or squash merging on the repository" in out, out
    assert _merges(env) == [] and remote_head(bare, "main") == before


def test_a_commit_somebody_else_pushed_to_the_lane_branch_is_never_merged(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _push_onto(env, "X1", "extra.py", "x = 1\n")
    before = remote_head(bare, "main")
    code, out = env.office(*MERGE)
    assert code == 4 and "lane-pr-head" in out, out
    assert _merges(env) == [] and remote_head(bare, "main") == before


def test_update_branch_merging_the_base_into_the_reviewed_head_still_lands(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    reviewed = _commit_of(env, "X1")
    env.git("switch", "-q", "main")
    (env.repo / "elsewhere.txt").write_text("unrelated\n")
    env.git("add", "--", "elsewhere.txt")
    env.git("-c", "user.email=x@y", "-c", "user.name=x", "commit", "-qm", "unrelated")
    env.git("push", "-q", "origin", "main")
    branch = _prs(env)["X1"]["head"]
    wt = env.tmp / "update-branch"
    env.git("worktree", "add", "-q", "--detach", str(wt), reviewed)
    env.git("-c", "user.email=x@y", "-c", "user.name=x", "merge", "-q", "--no-ff", "--no-edit", "main", cwd=wt)
    env.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=wt)
    head = env.git("rev-parse", "HEAD", cwd=wt).strip()
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert _merges(env)[0][-2:] == ["--match-head-commit", head]
    _assert_covered(env, 4)


# ------------------------------------------------------------------ members merged by hand

@pytest.mark.parametrize("method,repo,repaired", [("--merge", None, {"calc.py": REPAIRED_ADD}),
                                                  ("--squash", SQUASH_ONLY, {"sub.py": REPAIRED_SUB})])
def test_a_member_merged_by_hand_is_adopted_and_the_lane_lands_the_reviewed_tree(env, monkeypatch, method, repo,
                                                                               repaired):
    bare = _stack(env, monkeypatch, **({"repo": repo} if repo else {}))
    _repair(env, repaired)
    _hand_merge(env, "T1", method)
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert "T1 #1 landed through #4 (already merged; adopted)" in out, out
    assert _main_tree(env, bare) == _integration_tree(env)
    assert [_prs(env)[t]["state"] for t in ["T1", "T2", "T3", "X1"]] == ["merged", "closed", "closed", "merged"]
    _assert_covered(env, 4)


def test_a_squashed_member_the_repair_changed_refuses_before_merging(env, monkeypatch):
    bare = _stack(env, monkeypatch, repo=SQUASH_ONLY)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _hand_merge(env, "T1", "--squash")
    before = remote_head(bare, "main")
    code, out = env.office(*MERGE)
    assert code == 4 and "lane-pr-tree" in out and "T1 #1 was merged by hand" in out and "calc.py" in out, out
    assert len(_merges(env)) == 1 and remote_head(bare, "main") == before
    assert "landed_by" not in _task(env, "T1")["pr"]


def test_a_member_merged_at_an_unreviewed_head_refuses_before_merging(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _push_onto(env, "T1", "extra.py", "x = 1\n")
    _hand_merge(env, "T1")
    before = remote_head(bare, "main")
    code, out = env.office(*MERGE)
    assert code == 4 and "member-merged-unreviewed" in out, out
    assert len(_merges(env)) == 1 and remote_head(bare, "main") == before


# ------------------------------------------------------------------ recording members

def test_a_member_pr_that_will_not_close_is_a_notice(env, monkeypatch):
    _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _set_gh(env, close_failures=["1"])
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert "T1 #1 was not closed" in out, out
    assert _prs(env)["T1"]["state"] == "open" and _prs(env)["T2"]["state"] == "closed"
    _assert_covered(env, 4)


class _Stopped(BaseException):
    pass


def test_a_land_stopped_before_recording_members_finishes_without_a_second_merge(env, monkeypatch):
    _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    with monkeypatch.context() as patch:
        def stop(*args, **kwargs):
            raise _Stopped
        patch.setattr(land, "cover_members", stop)
        with pytest.raises(_Stopped):
            env.office(*MERGE)
    assert _prs(env)["X1"]["state"] == "merged"
    assert all("landed_by" not in _task(env, t)["pr"] and _prs(env)[t]["state"] == "open" for t in MEMBERS)
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert len(_merges(env)) == 1, _merges(env)
    _assert_covered(env, 4)


def test_a_lane_merge_whose_answer_was_lost_is_adopted(env, monkeypatch):
    _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _set_gh(env, lost_merge_answers=["4"])
    code, out = env.office(*MERGE)
    assert code == 4 and "merge-failed" in out, out
    assert all("landed_by" not in _task(env, t)["pr"] for t in MEMBERS)  # recorded only once the merge is known
    code, out = env.office(*MERGE)
    assert code == 0 and "already merged externally; adopted" in out, out
    assert len(_merges(env)) == 1
    _assert_covered(env, 4)


def test_conflict_recovery_recovers_the_lane_pr_alone(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    reviewed = _commit_of(env, "X1")
    _set_gh(env, conflicting={"4": reviewed})
    code, out = env.office(*MERGE)
    assert code == 0 and "X1 #4 was not mergeable" in out, out
    assert _main_tree(env, bare) == _integration_tree(env)
    assert [c[2] for c in _merges(env)] == ["4", "4"] and _merges(env)[-1][-1] != reviewed
    assert not any(_task(env, t)["pr"].get("recovered") for t in MEMBERS)
    _assert_covered(env, 4)


# ------------------------------------------------------------------ batch and external close

def _manifest(env) -> Path:
    path = env.tmp / "batch.json"
    path.write_text(json.dumps({"id": "lane-batch", "base": "main", "version": "3.15.0", "version_file": "calc.py",
                                "changelog_file": "calc.py", "full_suite": ["python3", "-c", "import calc, sub"],
                                "lanes": [{"id": "R", "run": _run(env)["id"], "version_bump": True}]}))
    return path


def test_a_batch_lane_counts_the_lane_pr_once(env, monkeypatch):
    bare = _stack(env, monkeypatch, add=GOOD_ADD + "## 3.15.0\n")
    _repair(env, {"calc.py": REPAIRED_ADD + "## 3.15.0\n"})
    code, out = env.office("land", "--batch", str(_manifest(env)))
    assert code == 0, out
    assert "R: #4 merged (merge)" in out and [c[2] for c in _merges(env)] == ["4"], out
    assert _main_tree(env, bare) == _integration_tree(env)
    assert [_prs(env)[t]["state"] for t in MEMBERS] == ["closed"] * 3
    _assert_covered(env, 4)


@pytest.mark.parametrize("method,repo", [("--merge", None), ("--squash", SQUASH_ONLY)])
def test_closing_on_the_externally_merged_lane_pr_lands_its_members(env, monkeypatch, method, repo):
    _stack(env, monkeypatch, **({"repo": repo} if repo else {}))
    _repair(env, {"calc.py": REPAIRED_ADD})
    _hand_merge(env, "X1", method)
    code, out = env.office("close", "--landed-externally", "https://github.com/o/r/pull/4")
    assert code == 0 and "closed | landed externally" in out, out
    assert [_prs(env)[t]["state"] for t in MEMBERS] == ["closed"] * 3
    _assert_covered(env, 4)
    if method == "--squash":
        proof = _run(env)["landing"]["squash_proof"]
        assert proof["kind"] == "office-task-prs"
        assert [proof["tasks"][t]["head_source"] for t in MEMBERS] == ["lane-pr"] * 3


# ------------------------------------------------------------------ other lanes and other runs

def test_a_run_with_a_repaired_and_an_unrepaired_lane_lands_both(env, monkeypatch):
    fourth = _task_block("T4", "neg.py", "import neg; assert neg.neg(1) == -1", "none")
    bare = _stack(env, monkeypatch, plan=_plan("merge", fourth))
    env.office("dispatch", "T4", check=0)
    _repair(env, {"calc.py": REPAIRED_ADD})
    code, out = env.office(*MERGE)
    assert code == 0, out
    numbers = {tid: pr["number"] for tid, pr in _prs(env).items()}
    assert sorted(int(c[2]) for c in _merges(env)) == sorted([numbers["T4"], numbers["X1"]])
    assert _main_tree(env, bare) == _integration_tree(env)
    assert "landed_by" not in _task(env, "T4")["pr"] and _prs(env)["T4"]["state"] == "merged"
    _assert_covered(env, numbers["X1"])


def _land_calls(env) -> list[str]:
    before = len(gh(env)["calls"])
    env.office(*MERGE, check=0)
    out = []
    for argv in gh(env)["calls"][before:]:
        fields = argv[argv.index("--json") + 1] if "--json" in argv else ""
        out.append(" ".join([*argv[:3], fields]).strip())
    return out


def _expected(number: int, retarget: bool) -> list[str]:
    return ([f"pr view {number} state,baseRefName"] + ([f"pr edit {number}"] if retarget else [])
            + [f"pr checks {number}", f"pr view {number} headRefOid", f"pr view {number} comments",
               f"pr comment {number}", "api --method POST", f"pr merge {number}"])


@pytest.mark.parametrize("mode", ["task", "lane"])
def test_a_lane_with_no_repair_makes_the_same_gh_calls_as_before(env, monkeypatch, mode):
    _stack(env, monkeypatch, mode=mode)
    assert _land_calls(env) == _expected(1, False) + _expected(2, True) + _expected(3, True)


def test_a_repair_commit_the_approving_review_did_not_read_gets_no_review_status(env, monkeypatch):
    """The commit was added on top of the approved combined version, and no review read it."""
    _stack(env, monkeypatch)
    head = _commit_of(env, _repair(env, {"calc.py": REPAIRED_ADD}))
    out = env.office(*MERGE, check=0)[1]
    assert f"independent-review status not set: no independent review approved {head[:12]}" in out, out
    assert not [c for c in gh(env)["calls"] if c[:1] == ["api"]]


# ------------------------------------------------------------------ paths the proof and the order protect

FOURTH = _task_block("T4", "neg.py", "import neg; assert neg.neg(1) == -1", "none")


def _cut_from_a_member(env, monkeypatch, **kwargs) -> Path:
    """T4 has no `depends:` but is dispatched with the stack, so it is cut from T3 and its PR rests on T3's branch."""
    bare = _stack(env, monkeypatch, plan=_plan("merge", FOURTH), dispatch=(*MEMBERS, "T4"), **kwargs)
    assert _prs(env)["T4"]["base"] == _prs(env)["T3"]["head"]
    return bare


# ------------------------------------------------------------------ cut from a member, at land and in a batch

@pytest.mark.parametrize("how,repo", [("land", None), ("land", SQUASH_ONLY), ("batch", None)],
                         ids=["merge", "squash", "batch"])
def test_a_task_cut_from_a_member_lands_after_the_lane_pr(env, monkeypatch, how, repo):
    header = "## 3.15.0\n" if how == "batch" else ""
    bare = _cut_from_a_member(env, monkeypatch, add=GOOD_ADD + header, **({"repo": repo} if repo else {}))
    _repair(env, {"calc.py": REPAIRED_ADD + header})
    code, out = env.office(*(("land", "--batch", str(_manifest(env))) if how == "batch" else MERGE))
    assert code == 0, out
    numbers = {tid: pr["number"] for tid, pr in _prs(env).items()}
    assert [int(c[2]) for c in _merges(env)] == [numbers["X1"], numbers["T4"]], out
    assert _prs(env)["T4"]["base"] == "main"
    assert _main_tree(env, bare) == _integration_tree(env)


# ------------------------------------------------------------------ refusals that merge nothing further
# Each scenario builds its run and returns the bare origin and what the refusal must say.

def _merge_into_the_lane_branch(env, monkeypatch, how: str):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    env.git("switch", "-q", "main")
    if how == "other-branch":
        env.git("switch", "-q", "-c", "elsewhere")
    (env.repo / "elsewhere.txt").write_text("unrelated\n")
    env.git("add", "--", "elsewhere.txt")
    env.git("-c", "user.email=x@y", "-c", "user.name=x", "commit", "-qm", "unrelated")
    env.git("switch", "-q", "main")
    if how == "edited-merge":
        env.git("push", "-q", "origin", "main")
    wt = env.tmp / "merge"
    env.git("worktree", "add", "-q", "--detach", str(wt), _commit_of(env, "X1"))
    other = "elsewhere" if how == "other-branch" else "main"
    env.git("-c", "user.email=x@y", "-c", "user.name=x", "merge", "-q", "--no-ff", "--no-edit", other, cwd=wt)
    if how == "edited-merge":  # a merge of main with a hand edit inside it
        (wt / "extra.py").write_text("x = 1\n")
        env.git("add", "--", "extra.py", cwd=wt)
        env.git("-c", "user.email=x@y", "-c", "user.name=x", "commit", "-q", "--amend", "--no-edit", cwd=wt)
    env.git("push", "-q", "origin", f"HEAD:refs/heads/{_prs(env)['X1']['head']}", cwd=wt)
    return bare, ("lane-pr-head",)


def _edited_merge(env, monkeypatch):
    return _merge_into_the_lane_branch(env, monkeypatch, "edited-merge")


def _merge_of_another_branch(env, monkeypatch):
    return _merge_into_the_lane_branch(env, monkeypatch, "other-branch")


def _push_while_checks_run(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    reviewed = _commit_of(env, "X1")
    moved = _push_onto(env, "X1", "extra.py", "x = 1\n")
    env.git("push", "-q", "-f", "origin", f"{reviewed}:refs/heads/{_prs(env)['X1']['head']}")
    _set_gh(env, push_on_checks={"4": moved})
    return bare, ("lane-pr-head",)


def _other_change_beside_a_hand_merge(env, monkeypatch):
    bare = _stack(env, monkeypatch, repo=SQUASH_ONLY)
    _repair(env, {"sub.py": REPAIRED_SUB})
    _hand_merge(env, "T1", "--squash")
    env.git("fetch", "-q", "origin", "main")
    env.git("switch", "-q", "--detach", "origin/main")
    (env.repo / "elsewhere.txt").write_text("unrelated\n")
    env.git("add", "--", "elsewhere.txt")
    env.git("-c", "user.email=x@y", "-c", "user.name=x", "commit", "-qm", "unrelated")
    env.git("push", "-q", "origin", "HEAD:refs/heads/main")
    env.git("switch", "-q", "main")
    return bare, ("lane-pr-tree", "not the reviewed integration tree")


def _unreadable_member(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _set_gh(env, view_failures={"1": 1})
    return bare, ("pr-head-unknown", "#1 (T1)")


def _unreviewed_hand_merge_with_the_lane_merged(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _push_onto(env, "T1", "extra.py", "x = 1\n")
    _hand_merge(env, "T1")
    _hand_merge(env, "X1")
    return bare, ("member-merged-unreviewed",)


def _another_lane_without_the_proof(env, monkeypatch):
    bare = _stack(env, monkeypatch, plan=_plan("merge", FOURTH))
    env.office("dispatch", "T4", check=0)
    _repair(env, {"calc.py": REPAIRED_ADD})
    return bare, (_break_member(env),)


@pytest.mark.parametrize("scenario", [_edited_merge, _merge_of_another_branch, _push_while_checks_run,
                                      _other_change_beside_a_hand_merge, _unreadable_member,
                                      _unreviewed_hand_merge_with_the_lane_merged, _another_lane_without_the_proof])
def test_a_land_that_cannot_hold_merges_nothing_further(env, monkeypatch, scenario):
    bare, expected = scenario(env, monkeypatch)
    before, merges = remote_head(bare, "main"), _merges(env)
    code, out = env.office(*MERGE)
    assert code == 4 and all(text in out for text in expected), out
    assert _merges(env) == merges and remote_head(bare, "main") == before
    assert all("landed_by" not in _task(env, t)["pr"] for t in MEMBERS)


# ------------------------------------------------------------------ external close across lanes and handoffs

@pytest.mark.parametrize("how", ["another-lanes-pr", "handed-off-run"])
def test_an_external_close_lands_every_merged_lane_prs_members(env, monkeypatch, how):
    two_lanes = how == "another-lanes-pr"
    _stack(env, monkeypatch, plan=_plan("merge", FOURTH) if two_lanes else None)
    if two_lanes:
        env.office("dispatch", "T4", check=0)
    _repair(env, {"calc.py": REPAIRED_ADD})
    url, run_id = _prs(env)["X1"]["url"], _run(env)["id"][:8]
    if two_lanes:
        _hand_merge(env, "X1")
        _hand_merge(env, "T4")
        url = _prs(env)["T4"]["url"]
    else:
        env.office("close", "--handoff", url, check=0)
        _hand_merge(env, "X1")
    # A closed run is no longer the repository's active one, so it is named.
    code, out = env.office("close", "--landed-externally", url, "--run", run_id)
    assert code == 0, out
    assert [_prs(env)[t]["state"] for t in MEMBERS] == ["closed"] * 3
    _assert_covered(env, _prs(env)["X1"]["number"])


# ------------------------------------------------------------------ the batch proof

@pytest.mark.parametrize("spoil", [_break_member, _review_of_an_older_composition])
def test_a_batch_refuses_a_repaired_lane_without_the_proof(env, monkeypatch, spoil):
    bare = _stack(env, monkeypatch, add=GOOD_ADD + "## 3.15.0\n")
    _repair(env, {"calc.py": REPAIRED_ADD + "## 3.15.0\n"})
    before = remote_head(bare, "main")
    expected = spoil(env)
    code, out = env.office("land", "--batch", str(_manifest(env)))
    assert code == 4 and expected in out, out
    assert _merges(env) == [] and remote_head(bare, "main") == before


def test_a_closed_lane_pr_refuses_before_any_merge(env, monkeypatch):
    bare = _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    state_ = gh(env)
    state_["prs"][3]["state"] = "closed"
    (env.tmp / "gh.json").write_text(json.dumps(state_))
    before = remote_head(bare, "main")
    code, out = env.office(*MERGE)
    assert code == 4 and "lane-pr-closed" in out, out
    assert _merges(env) == [] and remote_head(bare, "main") == before


def test_a_member_pr_already_closed_is_not_closed_again(env, monkeypatch):
    _stack(env, monkeypatch)
    _repair(env, {"calc.py": REPAIRED_ADD})
    state_ = gh(env)
    state_["prs"][1]["state"] = "closed"
    (env.tmp / "gh.json").write_text(json.dumps(state_))
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert [c[2] for c in gh(env)["calls"] if c[:2] == ["pr", "close"]] == ["1", "3"]
    _assert_covered(env, 4)


def test_a_squash_proof_does_not_vouch_for_a_member_the_lane_commit_lacks(env, monkeypatch):
    _stack(env, monkeypatch, repo=SQUASH_ONLY)
    _repair(env, {"calc.py": REPAIRED_ADD})
    _hand_merge(env, "X1", "--squash")
    _break_member(env)
    code, out = env.office("close", "--landed-externally", _prs(env)["X1"]["url"])
    assert code == 0, out
    assert _run(env)["landing"]["squash_proof"]["kind"] == "reviewed-tree"  # the tree, never the task PRs


def test_each_lane_has_its_own_repair(env):
    fourth = _task_block("T4", "neg.py", "import neg; assert neg.neg(1) == -1", "none")
    fifth = _task_block("T5", "abs.py", "import abs", "T4").replace("task_size: M", "task_size: L")
    start_inline(env, plan=_plan("merge", fourth, fifth), extra=("--set", "review.repair_mode=lane"))
    env.office("approve", "plan", "--quote", "go", check=0)
    assert _create(env) == "X1"
    assert _create(env, ["T4", "T5"], "L-T4") == "X2"
    assert _task(env, "X2")["descriptor"]["task_size"] == "L"
    con, run = env.con(), _run(env)
    assert _lane_repair().repair_of_lane(con, run, "L-T4")["id"] == "X2"
    assert _lane_repair().covered(con, run) == {**dict.fromkeys(MEMBERS, "X1"), "T4": "X2", "T5": "X2"}
