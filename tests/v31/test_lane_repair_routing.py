"""#1719: a lane RECHECK goes to one repair task on the composed lane branch (review.repair_mode: lane).

Every run here is a three-task stack (calc.py <- mul.py <- sub.py) unless it says otherwise, driven through the real
CLI with scripted fake executors and reviewers. The record's own creation and the lane PR's landing are covered in
test_lane_repair_landing.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from conftest import GOOD_ADD, GOOD_MUL, PLAN_ONE, start_inline
from office import db, paths, planpath, route_learning, state
from test_convergence_contract import APPROVED, _events, _gates, _q, _scope, finding, recheck
from test_land import _main_tree
from test_lane_repair_landing import (GOOD_NEG, GOOD_SUB, MEMBERS, MERGE, REBASE_ONLY, REPAIRED_ADD, _commit_of,
                                      _merges, _plan, _prs, _run, _task, _task_block)
from test_task_prs import github

REPAIRED_MUL = "def mul(a, b):\n    return b * a\n"
STACK = [{"write": {"calc.py": GOOD_ADD}, "submit": True}, {"write": {"mul.py": GOOD_MUL}, "submit": True},
         {"write": {"sub.py": GOOD_SUB}, "submit": True}]
FIX = {"write": {"calc.py": REPAIRED_ADD}, "submit": True}
REASON = "F1 is a wording gap in calc.add; the risk is cosmetic and tracked as a follow-up"
ORCH = {"OFFICE_HARNESS": "claude", "OFFICE_SESSION": "orchestrator-session"}
EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}


def _reply(*findings, nxt="fix the blocking findings"):
    return {"reply": recheck(*findings, nxt=nxt)}


F1 = finding("F1", owner="T1", where="calc.py:1", what="the sum must commute")
F2 = finding("F2", owner="T2", where="mul.py:1", what="the product must commute")
OK = {"reply": APPROVED}


def _lane(env, reviews, *repairs, mode: str | None = "lane", plan: str | None = None, dispatch=MEMBERS,
          executors=STACK, extra=()):
    env.trust()
    env.script(executor=[*executors, *repairs], convergence_reviewer=list(reviews))
    pin = ("--set", f"review.repair_mode={mode}") if mode else ()
    start_inline(env, plan=plan or _plan(), extra=(*pin, *extra))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *dispatch, check=0)


def _newest(env) -> str:
    """The latest run's id, for the tests that start two."""
    return _q(env, "SELECT id FROM runs ORDER BY created_at DESC LIMIT 1")[0]["id"]


def _status(env) -> dict:
    return env.ojson("status")[1]["data"]


def _launches(env) -> int:
    return [c["role"] for c in env.calls()].count("executor")


def _dispatches(env, tid: str) -> list[dict]:
    return _q(env, "SELECT * FROM dispatches WHERE task_id=? AND role='executor' ORDER BY started_at", (tid,))


def _brief(env, tid: str) -> str:
    did = _task(env, tid)["current_dispatch_id"]
    return (paths.run_dir(_run(env)["id"]) / "dispatches" / did / "brief.md").read_text()


def _revision(env, tid: str) -> dict:
    return _q(env, "SELECT * FROM revisions WHERE id=?", (_task(env, tid)["accepted_revision_id"],))[0]


def _lane_reviews(env, scope: str = "L-T1") -> list[dict]:
    return [g for g in _gates(env, "convergence_review") if g["scope"] == scope]


def _by_hand(env, tid: str, files: dict[str, str], *, extra_env=None, inline: bool = False, check: int = 0) -> str:
    """Submit `files` from the worktree of `tid`'s external dispatch, as an executor started by hand does."""
    from office import briefs
    d = _dispatches(env, tid)[-1]
    if inline:
        con = env.con()
        con.execute("UPDATE dispatches SET override_json=? WHERE id=?", (json.dumps({"inline": True}), d["id"]))
        con.commit()
        con.close()
    wt = Path(d["worktree"])
    for name, text in files.items():
        (wt / name).write_text(text)
    env.git("add", "--", *files, cwd=wt)
    env.git("-c", "user.email=a@b", "-c", "user.name=w", "commit", "-qm", "repair", cwd=wt)
    head = env.git("rev-parse", "HEAD", cwd=wt).strip()
    lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
    (wt / briefs.LEDGER_FILE).write_text(f"COMMIT {head}\nROUND 1\n{lenses}")
    worker = {"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"], "OFFICE_TASK_ID": tid,
              "OFFICE_ROLE": "executor", **(extra_env or {})}
    code, out = env.office("submit", cwd=wt, env=worker)
    assert code == check, out
    return out


# ------------------------------------------------------------------ one repair, one launch

@pytest.mark.parametrize("findings,codes", [((F1,), ["the sum must commute"]),
                                            ((F1, F2), ["the sum must commute", "the product must commute"])])
def test_a_lane_recheck_keeps_the_members_accepted_and_launches_one_repair(env, findings, codes):
    repair_files = {"calc.py": REPAIRED_ADD, "mul.py": REPAIRED_MUL}
    _lane(env, [_reply(*findings), OK], {"write": repair_files, "submit": True})
    judged = _scope(env, "L-T1")["commit"]
    members = {t: _task(env, t)["accepted_revision_id"] for t in MEMBERS}
    data = _status(env)
    assert data["tasks"] == {**dict.fromkeys(MEMBERS, "accepted"), "X1": "planned"}, data
    assert "office dispatch X1" in data["next"] and "X1 repairs lane L-T1 (T1, T2, T3)" in data["next"], data["next"]
    assert _launches(env) == 3 and not _events(env, "task.restacked")
    repair = _task(env, "X1")
    assert repair["scope"] == ["calc.py", "mul.py", "sub.py"] and repair["depends"] == MEMBERS
    assert repair["checks"] == [c for t in MEMBERS for c in _task(env, t)["checks"]]
    assert repair["descriptor"]["task_size"] == "M"
    assert repair["accept"][len(codes):] == ["calc.py works", "mul.py works", "sub.py works"]
    assert all(code in line for code, line in zip(codes, repair["accept"]))

    env.office("dispatch", "X1", check=0)

    assert _launches(env) == 4 and not _events(env, "task.restacked")
    (only,) = _dispatches(env, "X1")
    assert only["base_commit"] == judged and only["route_json"] and only["predecessor_dispatch_id"] is None
    brief = _brief(env, "X1")
    assert all(code in brief for code in codes) and "BUILDS ON T1, T2, T3" in brief and "FIX ROUND" not in brief
    assert {t: _task(env, t)["accepted_revision_id"] for t in MEMBERS} == members
    scope = _scope(env, "L-T1")
    assert scope["status"] == "approved" and scope["round"] == 2
    assert scope["tree"] == _revision(env, "X1")["tree_sha"]
    composed = [j for j in _q(env, "SELECT payload_json FROM outbox WHERE kind='converge'")
                if json.loads(j["payload_json"])["scope"] == "L-T1"]
    assert len(composed) == 2 and len(_lane_reviews(env)) == 2  # one composition for the members, one for the repair
    assert [g["round"] for g in _lane_reviews(env)] == [1, 2]


def test_later_rechecks_rerun_the_same_repair_within_the_lanes_round_cap(env):
    again = [{"write": {"calc.py": REPAIRED_ADD + f"# round {n}\n"}, "submit": True} for n in (1, 2)]
    unowned = "FINDING F3 | medium | blocking | calc.py:2 | no owner named | fix it"
    _lane(env, [_reply(F1), _reply(F1, unowned)], *again)
    env.office("dispatch", "X1", check=0)
    assert _scope(env, "L-T1")["status"] == "recheck" and _scope(env, "L-T1")["round"] == 3
    assert _status(env)["tasks"]["X1"] == "changes_required"
    assert "office rerun X1" in _status(env)["next"]
    judged = _scope(env, "L-T1")["commit"]

    env.office("rerun", "X1", "--fresh", check=0)

    first, second = _dispatches(env, "X1")
    assert second["predecessor_dispatch_id"] == first["id"] and not _events(env, "task.restacked")
    assert second["base_commit"] == judged  # not a combination of the members' commits
    assert env.git("rev-parse", f"{_commit_of(env, 'X1')}^").strip() == judged  # round 2 built on what was judged
    scope = _scope(env, "L-T1")
    assert scope["status"] == "escalated" and len(_lane_reviews(env)) == 3
    assert sorted(t["id"] for t in _q(env, "SELECT id FROM tasks")) == ["T1", "T2", "T3", "X1"]
    assert all(len(_dispatches(env, t)) == 1 for t in MEMBERS)
    # Findings keep their owner; the ones found on the repaired composition are not charged to the member's session.
    rows = _q(env, "SELECT task_id, attributed_task, dispatch_id FROM findings WHERE code='F1' ORDER BY created_at")
    assert {(r["task_id"], r["attributed_task"]) for r in rows} == {("T1", "T1")}
    assert rows[0]["dispatch_id"] == _dispatches(env, "T1")[0]["id"] and rows[-1]["dispatch_id"] == second["id"]

    assert not _q(env, "SELECT 1 FROM findings WHERE task_id='X1' AND gate_kind='convergence_review'")
    env.office("decide", "L-T1", "continue", "--quote", "one more", check=0)
    assert _status(env)["tasks"] == {**dict.fromkeys(MEMBERS, "accepted"), "X1": "changes_required"}


def test_the_production_build_runs_once_for_the_repaired_tree(env):
    (env.repo / "package.json").write_text(
        '{"dependencies":{"next":"^15.0.0"},"scripts":{"build":"next build"},"packageManager":"pnpm@10"}\n')
    env.git("add", "package.json")
    env.git("commit", "-qm", "Declare Next.js package")
    built = env.bin / "built-trees"
    tool = env.bin / "pnpm"
    tool.write_text("#!/usr/bin/env python3\nimport subprocess, sys\nfrom pathlib import Path\n"
                    "if not Path.cwd().name.startswith('lane-build-'): sys.exit(0)\n"
                    f"open({str(built)!r}, 'a').write(subprocess.check_output(['git', 'rev-parse', 'HEAD^{{tree}}'], "
                    "text=True))\n")
    tool.chmod(0o755)
    _lane(env, [_reply(F1), OK], FIX, plan=_plan().replace("## Tasks", "checks: pnpm run build\n\n## Tasks"))
    env.office("dispatch", "X1", check=0)
    trees = built.read_text().split()
    assert len(trees) == 2 and trees.count(_revision(env, "X1")["tree_sha"]) == 1, trees


# ------------------------------------------------------------------ the start commit

def test_a_missing_judged_commit_refuses_and_never_starts_from_the_run_base(env):
    _lane(env, [_reply(F1)], FIX)
    con = env.con()
    row = con.execute("SELECT id, landing_json FROM runs").fetchone()
    landing = json.loads(row["landing_json"])
    landing["convergence"]["L-T1"]["commit"] = "0" * 40
    con.execute("UPDATE runs SET landing_json=? WHERE id=?", (json.dumps(landing), row["id"]))
    con.commit()
    con.close()
    code, out = env.office("dispatch", "X1")
    assert code == 4 and "repair-start-missing" in out and "office dispatch X1" in out, out
    assert not _dispatches(env, "X1") and _launches(env) == 3 and _task(env, "X1")["status"] == "planned"


def test_a_moved_base_starts_the_repair_from_the_lane_composed_on_it(env):
    _lane(env, [_reply(F1), OK], FIX)
    judged = _scope(env, "L-T1")["commit"]
    (env.repo / "moved.txt").write_text("main moved\n")
    env.git("add", "moved.txt")
    env.git("commit", "-qm", "main moved")
    moved = env.git("rev-parse", "HEAD").strip()
    con = env.con()
    row = con.execute("SELECT id, landing_json FROM runs").fetchone()
    landing = json.loads(row["landing_json"])
    landing["rebase"] = {"onto": moved}
    con.execute("UPDATE runs SET landing_json=? WHERE id=?", (json.dumps(landing), row["id"]))
    con.commit()
    con.close()
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    start = _dispatches(env, "X1")[0]["base_commit"]
    assert start not in (judged, moved, _run(env)["base_sha"])
    for commit in (moved, *(_commit_of(env, t) for t in MEMBERS)):
        env.git("merge-base", "--is-ancestor", commit, start)


# ------------------------------------------------------------------ scope

def test_a_finding_outside_the_lane_is_a_gap_until_an_amendment_widens_a_member(env):
    outside = finding("F2", owner="T1", where="README.md:1", what="the readme is wrong")
    _lane(env, [_reply(F1, outside), OK], FIX)
    scope = _scope(env, "L-T1")
    assert scope["status"] == "attention" and "scope gap" in scope["detail"] and "routed to X1" in scope["detail"], scope
    repair = _task(env, "X1")
    assert "README.md" not in repair["scope"] and not any("readme" in a for a in repair["accept"]), repair["accept"]
    assert _status(env)["tasks"]["X1"] == "planned"

    env.office("amend", "T1", "--contract", "--set", "scope=calc.py,README.md", "--", "T1 owns the readme", check=0)

    repair = _task(env, "X1")
    assert "README.md" in repair["scope"] and any("the readme is wrong" in a for a in repair["accept"]), repair
    (row,) = _q(env, "SELECT task_id FROM findings WHERE code='F2'")
    assert row["task_id"] == "T1" and _task(env, "X1")["status"] != "cancelled"


def test_a_repair_that_edits_outside_the_union_is_refused_at_submit(env):
    _lane(env, [_reply(F1), OK], FIX)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    out = _by_hand(env, "X1", {"calc.py": REPAIRED_ADD, "README.md": "changed\n"}, check=4)
    assert "outside-scope" in out and "README.md" in out, out
    (event,) = _events(env, "task.blocked")
    run = _run(env)  # inline planning: the step edits the members' entries in PLAN.md, then amends the plan
    plan_md = planpath.draft(Path(run["repo_root"]), run)
    step = f"edit the T1, T2, T3 task entries that change in {plan_md}, then office amend plan --contract -- ..."
    assert f"amend the scope ({step}) or tell the worker to revert" in event["summary"], event["summary"]
    assert "office amend X1" not in event["summary"], event["summary"]


# ------------------------------------------------------------------ who may review

@pytest.mark.parametrize("inline", [False, True], ids=["routed-repair", "orchestrator-inline-repair"])
def test_no_producer_of_the_lane_may_review_it_the_repair_included(env, tmp_path, inline):
    _lane(env, [_reply(F1), {"exit": 1}], FIX)
    env.office("dispatch", "X1", env=EXTERNAL if inline else None, check=0)
    if inline:
        _by_hand(env, "X1", {"calc.py": REPAIRED_ADD}, extra_env=ORCH, inline=True)
        producers = [ORCH["OFFICE_SESSION"], "member-session"]
    else:
        producers = ["repair-session", "member-session"]
    con = env.con()
    con.execute("UPDATE dispatches SET session_id='member-session' WHERE task_id LIKE 'T%' AND role='executor'")
    if not inline:
        con.execute("UPDATE dispatches SET session_id='repair-session' WHERE task_id='X1'")
    con.commit()
    con.close()
    assert _scope(env, "L-T1")["fallback_available"]
    (repair,) = _dispatches(env, "X1")
    reviewers = {g["reviewer_dispatch_id"] for g in _lane_reviews(env)}
    assert repair["resumed_from"] is None and repair["id"] not in reviewers
    report = tmp_path / "report.txt"
    report.write_text(APPROVED)
    for session in producers:
        code, out = env.office("review", "L-T1:convergence", "--report", str(report),
                               env={"OFFICE_HARNESS": "claude", "OFFICE_SESSION": session})
        assert code == 4 and "self-review-prohibited" in out, (session, out)
    env.office("review", "L-T1:convergence", "--report", str(report),
               env={"OFFICE_HARNESS": "claude", "OFFICE_SESSION": "a-different-session"}, check=0)
    assert _scope(env, "L-T1")["status"] == "approved"


# ------------------------------------------------------------------ route learning

def test_route_learning_charges_no_member_for_the_repair(env):
    def member_outcomes(run_id):
        con = env.con()
        try:
            return [(o["task_id"], o["kind"], o["success"], o["attribution"], o["learn_weight"], o["review_rounds"])
                    for o in sorted(route_learning.derive_outcomes(con), key=lambda o: o["task_id"])
                    if o["run_id"] == run_id]
        finally:
            con.close()

    _lane(env, [OK], mode="task")
    clean = member_outcomes(_newest(env))
    env.office("close", "--abandon", "compare", check=0)
    env.script(executor=[*STACK, FIX], convergence_reviewer=[_reply(F1), OK])
    start_inline(env, plan=_plan(), extra=("--set", "review.repair_mode=lane"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, check=0)
    env.office("dispatch", "X1", check=0)
    repaired = member_outcomes(_newest(env))
    assert [o[0] for o in clean] == MEMBERS
    assert repaired[:3] == clean, (clean, repaired)
    assert [(o[0], o[1], o[2]) for o in repaired[3:]] == [("X1", "fresh", True)]


# ------------------------------------------------------------------ shared scope and cleanup

PLAN_SHARED_STACK = ("# Plan\n\n## Requirements\ndone:\n- add, mul and sub exist\nblast_radius: repo\nend_state: merge\n"
                     "\n## Tasks\n"
                     + _task_block("T1", "calc.py", "import calc; assert calc.add(2, 3) == 5", "none")
                     + _task_block("T2", "mul.py", "import mul; assert mul.mul(2, 3) == 6", "T1")
                     .replace("depends: T1\n", "depends: T1\nconverge: arithmetic\n")
                     + _task_block("T3", "sub.py", "import sub; assert sub.sub(3, 2) == 1", "none")
                     .replace("depends: none\n", "depends: none\nconverge: arithmetic\n"))


def _shared(env, monkeypatch, *repairs) -> str:
    """Lanes L-T1 (T1, T2) and L-T3, each approved, then a RECHECK of the shared scope owned by T1."""
    bare = github(env, monkeypatch)
    _lane(env, [OK, OK, _reply(F1), OK], *repairs, plan=PLAN_SHARED_STACK)
    assert _scope(env, "S-T1+T3")["status"] == "recheck"
    return bare


def test_a_shared_recheck_goes_to_the_owning_lanes_repair_without_reviewing_that_lane_again(env, monkeypatch):
    bare = _shared(env, monkeypatch, FIX)
    assert _status(env)["tasks"] == {**dict.fromkeys(MEMBERS, "accepted"), "X1": "planned"}
    assert _task(env, "X1")["depends"] == ["T1", "T2"]
    env.office("dispatch", "X1", check=0)
    assert _scope(env, "L-T1")["status"] == "approved" and len(_lane_reviews(env)) == 1
    assert len(_lane_reviews(env, "S-T1+T3")) == 2 and _scope(env, "S-T1+T3")["status"] == "approved"
    assert not _events(env, "task.restacked")
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert sorted(_prs(env)) == ["T1", "T2", "T3", "X1"]
    assert {t: _prs(env)[t]["state"] for t in _prs(env)} == {"T1": "closed", "T2": "closed", "T3": "merged", "X1": "merged"}


def test_waiving_before_the_repair_starts_restores_the_lane_and_it_lands_task_by_task(env, monkeypatch):
    bare = _shared(env, monkeypatch, FIX)
    before = _scope(env, "L-T1")
    env.office("decide", "L-T1", "waive", "--quote", "waive the arithmetic lane")
    assert _task(env, "X1")["status"] == "planned"  # the shared scope's repair is not that lane's to drop
    env.office("waive", "S-T1+T3", "--reason", REASON, check=0)
    assert _task(env, "X1")["status"] == "cancelled" and _launches(env) == 3
    after = _scope(env, "L-T1")
    assert (after["status"], after["key"], after["commit"]) == ("approved", before["key"], before["commit"])
    assert _scope(env, "S-T1+T3")["status"] == "waived"
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert sorted(_prs(env)) == ["T1", "T2", "T3"] and len(_merges(env)) == 3
    assert {p["state"] for p in _prs(env).values()} == {"merged"}
    assert "calc.py" in env.git("ls-tree", "--name-only", _main_tree(env, bare))


def test_a_disposition_fix_goes_to_the_repair_and_starts_no_new_lane_review(env, monkeypatch):
    github(env, monkeypatch)
    nit = finding("F1", owner="T1", blocking=False, severity="low", what="tidy the sum")
    _lane(env, [{"reply": APPROVED.replace("NEXT", nit + "\nNEXT")}], FIX)
    code, out = env.office("disposition", "L-T1:F1", "fix", "--", "tidy it", check=0)
    assert "cleanup routed to X1" in out and "office dispatch X1" in out, out
    assert _status(env)["tasks"] == {**dict.fromkeys(MEMBERS, "accepted"), "X1": "planned"}
    env.office("dispatch", "X1", check=0)
    assert len(_lane_reviews(env)) == 1 and _scope(env, "L-T1")["status"] == "approved"
    (row,) = _q(env, "SELECT disposition, disposition_note FROM findings WHERE code='F1'")
    assert row["disposition"] == "fixed" and _task(env, "X1")["accepted_revision_id"] in row["disposition_note"], row
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert [c[2] for c in _merges(env)] == [str(_prs(env)["X1"]["number"])]


# ------------------------------------------------------------------ operator commands at every stage

@pytest.mark.parametrize("extra_findings", [(), (finding("F2", where="README.md:1", what="the readme is wrong"),)],
                         ids=["recheck", "scope-gap"])
def test_waiving_a_lane_before_its_repair_starts_keeps_its_composition_and_key(env, extra_findings):
    _lane(env, [_reply(F1, *extra_findings)], FIX)
    before = _scope(env, "L-T1")
    if extra_findings:  # a lane held on a scope gap takes the user's waiver
        env.office("approve", "waive", "L-T1:convergence", "--quote", "waive it", "--reason", REASON, check=0)
    else:
        code, out = env.office("waive", "L-T1", "--reason", REASON)
        assert code == 0 and "repairs recalled from X1" in out, out
    after = _scope(env, "L-T1")
    assert (after["status"], after["key"], after["commit"]) == ("waived", before["key"], before["commit"])
    assert _task(env, "X1")["status"] == "cancelled" and _launches(env) == 3
    assert _status(env)["tasks"] == {**dict.fromkeys(MEMBERS, "accepted"), "X1": "cancelled"}


def test_a_running_repair_refuses_a_waiver_and_a_revoked_one_restarts_from_the_judged_commit(env):
    _lane(env, [_reply(F1), OK], FIX)
    judged = _scope(env, "L-T1")["commit"]
    queued = ("--run", _run(env)["id"], "--task", "X1")
    env.office("queue", "pause", *queued, check=0)
    code, out = env.office("dispatch", "X1", env=EXTERNAL)
    assert code == 4 and "scheduler-paused" in out and not _dispatches(env, "X1"), out
    env.office("queue", "resume", *queued, check=0)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    code, out = env.office("waive", "L-T1", "--reason", REASON)
    assert code == 4 and "repair-in-progress" in out, out
    code, out = env.office("amend", "X1", "--", "do less")
    assert code == 4 and "lane-repair-amend" in out, out
    assert "edit the T1, T2, T3 task entries that change in " in out, out
    assert "PLAN.md, then office amend plan --contract -- " in out, out
    assert "office amend X1" not in out and "office amend T1,T2,T3" not in out, out
    env.office("revoke", "X1", check=0)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    assert [d["base_commit"] for d in _dispatches(env, "X1")] == [judged, judged]
    assert env.git("rev-parse", "HEAD", cwd=_dispatches(env, "X1")[-1]["worktree"]).strip() == judged


def test_dismissing_one_finding_drops_it_from_the_unstarted_repairs_acceptance(env):
    _lane(env, [_reply(F1, F2), OK], FIX)
    env.office("disposition", "L-T1:F2", "dismissed", "--quote", "not a defect", check=0)
    accept = _task(env, "X1")["accept"]
    assert any("sum must commute" in a for a in accept) and not any("product" in a for a in accept), accept


def test_dismissing_every_finding_before_the_repair_starts_cancels_it_and_reviews_the_lane_again(env):
    _lane(env, [_reply(F1), OK], FIX)
    env.office("disposition", "L-T1:F1", "dismissed", "--quote", "not a defect", check=0)
    assert _task(env, "X1")["status"] == "cancelled" and _launches(env) == 3
    assert _scope(env, "L-T1")["status"] == "approved" and len(_lane_reviews(env)) == 2


def test_stopping_and_continuing_a_capped_lane_works_on_its_repair(env):
    _lane(env, [_reply(F1)], FIX, extra=("--review-rounds", "1"))
    assert _scope(env, "L-T1")["status"] == "escalated" and _task(env, "X1") is None
    env.office("decide", "L-T1", "continue", "--quote", "again", check=0)
    assert _status(env)["tasks"]["X1"] == "planned"
    env.office("dispatch", "X1", check=0)
    assert _scope(env, "L-T1")["status"] == "escalated"
    env.office("decide", "L-T1", "stop", "--quote", "enough", check=0)
    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "paused")


# ------------------------------------------------------------------ when task routing stays

def test_a_single_task_lane_repairs_in_its_own_task(env):
    env.trust()
    env.script(executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[_reply(F1)])
    start_inline(env, plan=PLAN_ONE, extra=("--set", "review.repair_mode=lane"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", "T1", check=0)
    assert _status(env)["tasks"] == {"T1": "changes_required"} and "lane repair" not in env.office("status")[1]


def test_a_rebase_only_repository_repairs_task_by_task_and_says_why(env, monkeypatch):
    github(env, monkeypatch, repo=REBASE_ONLY)
    _lane(env, [_reply(F1)])
    assert _status(env)["tasks"] == {"T1": "changes_required", "T2": "accepted", "T3": "accepted"}
    (event,) = _events(env, "convergence.recheck")
    assert "no lane repair: rebase is the repository's only merge method" in event["summary"], event["summary"]
    assert "lane repair off: rebase" in env.office("status")[1]


# ------------------------------------------------------------------ plan sync and what the commands say

def test_plan_sync_keeps_a_repair_until_every_member_is_dropped(env):
    other = _task_block("T4", "neg.py", "import neg; assert neg.neg(1) == -1", "none")
    _lane(env, [_reply(F1)], FIX, plan=_plan("merge", other))
    env.office("amend", "T2", "--add-accept", "mul handles zero", "--", "zero", check=0)
    repair = _task(env, "X1")
    assert repair["status"] == "planned" and "mul handles zero" in repair["accept"], repair
    env.write_plan(_plan().split("### T1:")[0] + other)
    env.office("amend", "plan", "--contract", "--", "drop the arithmetic stack", check=0)
    assert _task(env, "X1")["status"] == "cancelled" and _task(env, "T1")["status"] == "cancelled"


def test_every_view_names_the_repair_its_lane_and_members(env):
    _lane(env, [_reply(F1)], FIX)
    label = "X1 repairs lane L-T1 (T1, T2, T3)"
    for args in (("status",), ("context",), ("inspect", "task", "X1"), ("inspect", "convergence"), ("inspect", "run")):
        code, out = env.office(*args)
        assert code == 0 and label in out, (args, out)
    code, data = env.ojson("wait", "--timeout", "1")
    assert label in json.dumps(data), data
    assert "lands through the lane PR of X1" in env.office("inspect", "task", "T2")[1]
    assert "office rerun X1" not in _status(env)["next"]  # it has not run: only dispatch is legal
    env.office("amend", "T2", "--add-accept", "mul handles zero", "--", "zero", env=EXTERNAL, check=0)
    code, out = env.office("dispatch", "X1")  # a member is being redone: the repair waits for it
    assert code == 4 and "dependency-not-ready" in out and "T2" in out and not _dispatches(env, "X1"), out


# ------------------------------------------------------------------ task mode and unpinned runs

def test_task_mode_and_unpinned_runs_route_a_recheck_alike(env):
    def trace(mode):
        env.script(executor=[*STACK, FIX], convergence_reviewer=[_reply(F1), OK])
        pin = ("--set", f"review.repair_mode={mode}") if mode else ()
        start_inline(env, plan=_plan(), extra=pin)
        env.office("approve", "plan", "--quote", "go", check=0)
        env.office("dispatch", *MEMBERS, check=0)
        env.office("rerun", "T1", "--fresh", check=0)
        run_id = _newest(env)
        events = [(e["kind"], e["task_id"]) for e in _q(env, "SELECT * FROM events WHERE run_id=? ORDER BY seq", (run_id,))]
        gates = [(g["kind"], g["scope"], g["task_id"], g["verdict"], g["round"])
                 for g in _q(env, "SELECT * FROM gates WHERE run_id=? ORDER BY created_at, rowid", (run_id,))]
        tasks = _status(env)["tasks"]
        env.office("close", "--abandon", "compare", check=0)
        return events, gates, tasks

    env.trust()
    unpinned, pinned = trace(None), trace("task")
    assert unpinned == pinned
    assert not [k for k, _ in pinned[0] if k.startswith("lane_repair")] and "X1" not in pinned[2]
    assert ("gate.recheck", "T1") in pinned[0]


def test_a_repair_owns_no_finding_and_draws_no_visual_review(env):
    ui = finding("F1", owner="T1", where="calc.py:1", what="the add button shows the wrong sum on screen")
    unowned = "FINDING F2 | medium | blocking | calc.py:2 | no owner named | fix it"
    _lane(env, [_reply(ui), _reply(unowned)], FIX)
    env.office("dispatch", "X1", check=0)
    assert not _gates(env, "visual")  # the repair's ACCEPT reads as UI work; only its members declare what is seen
    assert {r["task_id"] for r in _q(env, "SELECT task_id FROM findings WHERE code='F2'")} == {"T1"}


def test_a_task_added_to_the_lane_joins_the_repair_that_takes_its_finding(env):
    fourth = _task_block("T4", "neg.py", "import neg; assert neg.neg(1) == -1", "T3")
    f4 = finding("F4", owner="T4", where="neg.py:1", what="neg of zero is wrong")
    _lane(env, [_reply(F1), OK, _reply(f4), OK], FIX, {"write": {"neg.py": GOOD_NEG}, "submit": True},
          {"write": {"neg.py": GOOD_NEG + "# fixed\n"}, "submit": True})
    env.office("dispatch", "X1", check=0)
    env.write_plan(_plan("merge", fourth))
    env.office("amend", "plan", "--contract", "--", "add neg on top of the stack", check=0)
    env.office("dispatch", "T4", check=0)
    repair = _task(env, "X1")
    assert repair["depends"] == [*MEMBERS, "T4"] and "neg.py" in repair["scope"], repair
    assert any("neg of zero is wrong" in a for a in repair["accept"]), repair["accept"]
    env.office("rerun", "X1", "--fresh", check=0)
    assert _scope(env, "L-T1")["status"] == "approved"
    assert "neg.py" in env.git("ls-tree", "--name-only", _revision(env, "X1")["tree_sha"])


@pytest.mark.parametrize("path,refused", [("other.txt", False), ("moved.txt", True)])
def test_a_restarted_repair_merges_its_start_commit_over_the_work_it_holds(env, path, refused):
    _lane(env, [_reply(F1), OK], FIX)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    wt = Path(_dispatches(env, "X1")[0]["worktree"])
    (wt / path).write_text("the repair's own work\n")
    env.git("add", path, cwd=wt)
    env.git("-c", "user.email=a@b", "-c", "user.name=w", "commit", "-qm", "unsubmitted", cwd=wt)
    held = env.git("rev-parse", "HEAD", cwd=wt).strip()
    env.office("revoke", "X1", check=0)
    (env.repo / "moved.txt").write_text("main moved\n")
    env.git("add", "moved.txt")
    env.git("commit", "-qm", "main moved")
    moved = env.git("rev-parse", "HEAD").strip()
    con = env.con()
    row = con.execute("SELECT id, landing_json FROM runs").fetchone()
    landing = json.loads(row["landing_json"])
    landing["rebase"] = {"onto": moved}
    con.execute("UPDATE runs SET landing_json=? WHERE id=?", (json.dumps(landing), row["id"]))
    con.commit()
    con.close()
    code, out = env.office("dispatch", "X1", env=EXTERNAL)
    if refused:
        said = out + json.dumps(_q(env, "SELECT error FROM outbox WHERE kind='launch_agent'")
                                + _q(env, "SELECT summary FROM events"))
        assert "repair-start-conflict" in said or "cannot take its start commit" in said, said
        assert env.git("rev-parse", "HEAD", cwd=wt).strip() == held
        return
    assert code == 0, out
    for commit in (held, moved):
        env.git("merge-base", "--is-ancestor", commit, "HEAD", cwd=wt)


def test_advancing_a_repair_worktree_keeps_an_unfinished_merge(tmp_path):
    from office import lane_repair

    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.email=a@b", "-c", "user.name=w", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    git("init", "-q", "-b", "main")
    commits = {}
    for branch, text in (("base", "base\n"), ("start", "theirs\n"), ("main", "ours\n")):
        if branch != "base":
            git("checkout", "-q", "-B", branch, commits["base"])
        (tmp_path / "a.txt").write_text(text)
        git("add", "a.txt")
        git("commit", "-qm", branch)
        commits[branch] = git("rev-parse", "HEAD")
    git("config", "merge.ff", "only")  # a common global setting: the merge must not depend on it
    subprocess.run(["git", "-C", str(tmp_path), "merge", "--no-ff", "start"], capture_output=True)
    (tmp_path / "a.txt").write_text("resolved by hand\n")
    with pytest.raises(state.Refused) as refused:
        lane_repair.advance(tmp_path, "X1", commits["start"])
    assert refused.value.category == "repair-worktree-dirty"
    assert (tmp_path / "a.txt").read_text() == "resolved by hand\n" and git("rev-parse", "MERGE_HEAD")
    git("merge", "--abort")
    git("checkout", "-q", "-B", "other", commits["base"])
    (tmp_path / "b.txt").write_text("mine\n")
    git("add", "b.txt")
    git("commit", "-qm", "diverged")
    mine = git("rev-parse", "HEAD")
    lane_repair.advance(tmp_path, "X1", commits["start"])
    for commit in (mine, commits["start"]):
        git("merge-base", "--is-ancestor", commit, "HEAD")
    head = git("checkout", "-q", "main") or git("rev-parse", "HEAD")  # its a.txt conflicts with the start commit
    with pytest.raises(state.Refused) as refused:
        lane_repair.advance(tmp_path, "X1", commits["start"])
    assert refused.value.category == "repair-start-conflict"
    assert git("rev-parse", "HEAD") == head and not git("status", "--porcelain", "--untracked-files=no")


# ------------------------------------------------------------------ the printed next step starts the repair (A13)

WAIVE_F1 = 'office disposition L-T1:F1 dismissed --quote "<user\'s words>"'
STALE = "0" * 40


def _sql(env, query: str, args: tuple = ()) -> None:
    con = env.con()
    con.execute(query, args)
    con.commit()
    con.close()


def _set_status(env, tid: str, status: str) -> None:
    _sql(env, "UPDATE tasks SET status=? WHERE run_id=? AND id=?", (status, _run(env)["id"], tid))


def _repair_at(env, stage: str) -> None:
    """X1 as Office leaves it at `stage`: never started, its only session revoked, or run once and sent back."""
    _lane(env, [_reply(F1), _reply(F1)], FIX)
    if stage == "revoked":
        env.office("dispatch", "X1", env=EXTERNAL, check=0)
        env.office("revoke", "X1", check=0)
    elif stage == "ran":
        env.office("dispatch", "X1", check=0)
        assert _task(env, "X1")["status"] == "changes_required"


def _next_line(out: str) -> str:
    return next(line for line in out.splitlines() if line.startswith("next: "))


def _starts_x1(env, out: str, command: str) -> None:
    """The refusal in `out` names `command`, and running it as printed starts X1 on a new dispatch."""
    step = _next_line(out)
    assert command in step, step
    assert ("office dispatch X1" in step) != ("office rerun X1" in step), step
    before = len(_dispatches(env, "X1"))
    env.office(*command.replace("--resume|--fresh", "--fresh").split()[1:], env=EXTERNAL, check=0)
    assert len(_dispatches(env, "X1")) == before + 1 and _task(env, "X1")["status"] == "running"


STAGES = {"never-started": "office dispatch X1", "revoked": "office dispatch X1",
          "ran": "office rerun X1 --resume|--fresh"}


@pytest.mark.parametrize("how", ["fixed", "fix"])
@pytest.mark.parametrize("stage", STAGES)
def test_a_blocking_disposition_of_a_repair_names_a_command_that_starts_it(env, stage, how):
    _repair_at(env, stage)
    code, out = env.office("disposition", "L-T1:F1", how, "--", "done")
    assert code != 0 and ("fix-unverified" if how == "fixed" else "user-quote-required") in out, out
    _starts_x1(env, out, STAGES[stage])


@pytest.mark.parametrize("mode", [None, "task"])
def test_the_blocking_disposition_steps_of_an_ordinary_task_are_unchanged(env, mode):
    _lane(env, [_reply(F1)], mode=mode)
    _, out = env.office("disposition", "L-T1:F1", "fixed", "--", "done")
    assert _next_line(out) == (f"next: office rerun T1 --resume|--fresh after its repair, or {WAIVE_F1} "
                               "only if the user chooses to waive it"), out
    _, out = env.office("disposition", "L-T1:F1", "fix", "--", "done")
    assert _next_line(out) == f"next: office rerun T1 --resume|--fresh, or {WAIVE_F1}", out


@pytest.mark.parametrize("stage", STAGES)
def test_a_missing_start_commit_names_a_command_that_starts_the_repair_once_restored(env, stage):
    _repair_at(env, stage)
    row = _run(env)
    landing = _q(env, "SELECT landing_json FROM runs WHERE id=?", (row["id"],))[0]["landing_json"]
    gone = json.loads(landing)
    gone["convergence"]["L-T1"]["commit"] = STALE
    _sql(env, "UPDATE runs SET landing_json=? WHERE id=?", (json.dumps(gone), row["id"]))
    trigger = ("rerun", "X1", "--fresh") if stage == "ran" else ("dispatch", "X1")
    code, out = env.office(*trigger, env=EXTERNAL)
    assert code == 4 and "repair-start-missing" in out, out
    again = "" if stage == "ran" else " again"
    assert f"recover it from the reflog), then {STAGES[stage]}{again}; or office waive L-T1" in out, out
    _sql(env, "UPDATE runs SET landing_json=? WHERE id=?", (landing, row["id"]))  # the commit is restored
    _starts_x1(env, out, STAGES[stage])


@pytest.mark.parametrize("stage", [*STAGES, "submitted"])
def test_an_unaccepted_member_names_a_command_that_starts_the_repair_once_accepted(env, stage):
    _repair_at(env, "ran" if stage == "submitted" else stage)
    if stage == "submitted":  # dispatch starts nothing from here either
        _set_status(env, "X1", "submitted")
        stage = "ran"
    _set_status(env, "T2", "submitted")  # a member is being redone
    trigger = ("rerun", "X1", "--fresh") if stage == "ran" else ("dispatch", "X1")
    code, out = env.office(*trigger, env=EXTERNAL)
    assert code == 4 and "dependency-not-ready" in out, out
    assert f"office wait until T2 is accepted, then {STAGES[stage]}" in out, out
    _set_status(env, "T2", "accepted")
    _starts_x1(env, out, STAGES[stage])


def _main_moves(env, path: str) -> None:
    (env.repo / path).write_text("main moved\n")
    env.git("add", path)
    env.git("commit", "-qm", "main moved")
    moved = env.git("rev-parse", "HEAD").strip()
    row = _run(env)
    landing = json.loads(_q(env, "SELECT landing_json FROM runs WHERE id=?", (row["id"],))[0]["landing_json"])
    landing["rebase"] = {"onto": moved}
    _sql(env, "UPDATE runs SET landing_json=? WHERE id=?", (json.dumps(landing), row["id"]))


def _commit_in(env, wt: Path, path: str, text: str) -> None:
    (wt / path).write_text(text)
    env.git("add", path, cwd=wt)
    env.git("-c", "user.email=a@b", "-c", "user.name=w", "commit", "-qm", "by hand", cwd=wt)


@pytest.mark.parametrize("held", ["uncommitted", "conflicting"])
def test_a_revoked_repair_whose_worktree_cannot_advance_names_a_command_that_starts_it(env, held):
    from office import lane_repair

    _lane(env, [_reply(F1), OK], FIX)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    wt = Path(_dispatches(env, "X1")[0]["worktree"])
    path = "moved.txt" if held == "conflicting" else "other.txt"
    _commit_in(env, wt, path, "the repair's own work\n")
    if held == "uncommitted":
        (wt / path).write_text("not committed\n")
    env.office("revoke", "X1", check=0)
    _main_moves(env, "moved.txt")
    env.office("dispatch", "X1", env=EXTERNAL)  # the launch job cannot bring the worktree up and records its message
    assert _task(env, "X1")["status"] == "blocked"
    shown = env.office("status")[1]
    assert "commit them there, then office dispatch X1" in shown or "merge it there, commit, then office dispatch X1" in shown, shown
    code, out = env.office("rerun", "X1", "--fresh", "--stash-wip", env=EXTERNAL)
    assert code == 4 and "no-ended-executor" in out, out
    job = _q(env, "SELECT payload_json FROM outbox WHERE kind='launch_agent' AND status='failed'")[0]
    start = json.loads(job["payload_json"])["repair_start"]
    with pytest.raises(state.Refused) as refused:  # the refusal's own next step, which the job does not record
        lane_repair.advance(wt, "X1", start)
    step = refused.value.next_step
    assert step.endswith("then office dispatch X1") and "office rerun" not in step, step
    if held == "uncommitted":
        assert step == f"commit them in {wt}, then office dispatch X1"
        _commit_in(env, wt, path, "committed by hand\n")
    else:
        assert step == f"merge {start[:12]} into it by hand and commit, then office dispatch X1"
        subprocess.run(["git", "-C", str(wt), "merge", "-q", start], capture_output=True)
        _commit_in(env, wt, path, "resolved by hand\n")
    before = len(_dispatches(env, "X1"))
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    assert len(_dispatches(env, "X1")) == before + 1 and _task(env, "X1")["status"] == "running"


@pytest.mark.parametrize("stage", ["revoked", "ran"])
def test_a_start_commit_git_will_not_merge_names_a_command_that_starts_the_repair(env, stage):
    _repair_at(env, "never-started" if stage == "revoked" else stage)
    if stage == "revoked":
        env.office("dispatch", "X1", env=EXTERNAL, check=0)
    wt = Path(_dispatches(env, "X1")[0]["worktree"])
    blocker = wt / "moved.txt"
    blocker.write_text("untracked, and in the way\n")  # not a conflict: git refuses to overwrite it
    if stage == "revoked":
        env.office("revoke", "X1", check=0)
    _main_moves(env, "moved.txt")
    if stage == "revoked":
        env.office("dispatch", "X1", env=EXTERNAL)
        out = env.office("status")[1]
        assert "merge it there, commit, then office dispatch X1" in out, out
        job = _q(env, "SELECT payload_json FROM outbox WHERE kind='launch_agent' AND status='failed'")[0]
        start, command = json.loads(job["payload_json"])["repair_start"], ("dispatch", "X1")
    else:
        code, out = env.office("rerun", "X1", "--fresh", env=EXTERNAL)
        assert code == 4 and "repair-start-blocked" in out, out
        step = _next_line(out)
        start = step.split()[2]
        assert step == f"next: merge {start} into it by hand and commit, then office rerun X1 --fresh", out
        command = ("rerun", "X1", "--fresh")
    blocker.unlink()
    env.git("-c", "user.email=a@b", "-c", "user.name=w", "merge", "-q", "--no-edit", start, cwd=wt)
    before = len(_dispatches(env, "X1"))
    env.office(*command, env=EXTERNAL, check=0)
    assert len(_dispatches(env, "X1")) == before + 1 and _task(env, "X1")["status"] == "running"


def test_a_repair_that_ran_keeps_the_rerun_step_for_a_dirty_worktree(env):
    _repair_at(env, "ran")
    wt = Path(_dispatches(env, "X1")[0]["worktree"])
    (wt / "calc.py").write_text("not committed\n")
    _main_moves(env, "moved.txt")
    code, out = env.office("rerun", "X1", "--fresh", env=EXTERNAL)
    assert code == 4 and "repair-worktree-dirty" in out, out
    assert _next_line(out) == f"next: commit them in {wt}, or office rerun X1 --fresh --stash-wip", out
    before = len(_dispatches(env, "X1"))
    env.office("rerun", "X1", "--fresh", "--stash-wip", env=EXTERNAL, check=0)
    assert len(_dispatches(env, "X1")) == before + 1 and _task(env, "X1")["status"] == "running"
