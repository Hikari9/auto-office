"""#1719: one lane RECHECK from start to land, in lane repair mode and in task mode.

The same script runs every mode: a three-task stack (calc.py <- mul.py <- sub.py) is judged, the reviewer's finding
is T1's, the command `office status` names does the repair, round 2 approves and `office land` merges. Harnesses and
GitHub are fakes, so the counts are Office's own: they are not GitHub's branch protection, merge queue or how it marks
a member PR, and not the builder time a real restack takes.
"""
from __future__ import annotations

import pytest

from conftest import start_inline
from office import config
from test_convergence_contract import _events, _gates, _q, _scope
from test_land import _integration_tree, _main_tree
from test_lane_repair_landing import MEMBERS, MERGE, REPAIRED_ADD, _merges, _plan, _prs, _run, _task
from test_lane_repair_routing import F1, FIX, OK, STACK, _reply, _status
from test_rebase_carry import _move_main, _s_rebase
from test_task_prs import github

# What each mode costs for one finding owned by the first task of the stack.
LANE = {"executor_launches": 4, "restack_events": 0, "review_gates": 2, "merged_prs": 1}
TASK = {"executor_launches": 4, "restack_events": 2, "review_gates": 2, "merged_prs": 3}
REPAIR = {"lane": ("office dispatch X1", ("dispatch", "X1")), "task": ("office rerun T1", ("rerun", "T1", "--fresh"))}


def _repaired_and_approved(env, monkeypatch, mode: str | None, extra: tuple[str, ...] = ()):
    """Start, approve and dispatch the stack; take the first round's RECHECK; run the repair status names."""
    bare = github(env, monkeypatch)
    env.trust()
    env.script(executor=[*STACK, FIX], convergence_reviewer=[_reply(F1), OK])
    pin = ("--set", f"review.repair_mode={mode}") if mode else ()
    start_inline(env, plan=_plan(), extra=(*pin, *extra))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, check=0)
    assert _scope(env, "L-T1")["status"] == "recheck"
    assert {(r["task_id"], r["code"]) for r in _q(env, "SELECT task_id, code FROM findings")} == {("T1", "F1")}

    named, command = REPAIR[mode or "task"]
    assert named in _status(env)["next"], _status(env)["next"]
    env.office(*command, check=0)

    assert set(_status(env)["tasks"].values()) == {"accepted"}, _status(env)
    assert _scope(env, "L-T1")["status"] == "approved"
    return bare


def _counts(env) -> dict:
    return {"executor_launches": [c["role"] for c in env.calls()].count("executor"),
            "restack_events": len(_events(env, "task.restacked")),
            "review_gates": len(_gates(env, "convergence_review")), "merged_prs": len(_merges(env))}


@pytest.mark.parametrize("mode,expected", [("lane", LANE), ("task", TASK), (None, TASK)],
                         ids=["lane", "task", "default"])
def test_a_first_task_finding_from_recheck_to_land(env, monkeypatch, mode, expected):
    bare = _repaired_and_approved(env, monkeypatch, mode)

    code, out = env.office(*MERGE)

    assert code == 0, out
    assert _counts(env) == expected, out
    assert [(g["round"], g["verdict"]) for g in _gates(env, "convergence_review")] == [(1, "RECHECK"), (2, "APPROVED")]
    assert _main_tree(env, bare) == _integration_tree(env)
    assert "return b + a" in env.git("--git-dir", str(bare), "show", "main:calc.py")
    assert {t: _task(env, t)["pr"]["merged"] for t in MEMBERS} == dict.fromkeys(MEMBERS, True)
    assert ("X1" in _prs(env)) == (mode == "lane")


def test_the_default_repair_mode_stays_task(env):
    assert config.resolve(None)[0]["review"]["repair_mode"] == "task"
    env.office("start", "g", "--planner", "inline", check=0)
    assert "lane_repair" not in _run(env)["gates"]


def test_a_default_branch_moved_after_approval_still_lands_one_pr(env, monkeypatch):
    bare = _repaired_and_approved(env, monkeypatch, "lane", ("--set", "review.rebase_carry=true"))
    assert {"lane_repair", "rebase_carry"} <= set(_run(env)["gates"])
    moved = _move_main(env, bare, {"NOTES.md": "unrelated\n"})

    env.office("land", "--rebase", check=0)
    code, out = env.office(*MERGE)

    assert code == 0, out
    # The approval carries: the moved base costs no executor, no restack and no third review.
    assert _counts(env) == LANE, out
    assert _s_rebase(env)["carry"]["new_base"] == moved
    assert not [g for g in _gates(env, "convergence_review") if g["scope"] == "S-rebase"]
    lane = _prs(env)["X1"]
    repair = _q(env, "SELECT commit_sha FROM revisions WHERE id=?", (_task(env, "X1")["accepted_revision_id"],))[0]
    assert [c[2] for c in _merges(env)] == [str(lane["number"])] and lane["merged_head"] == repair["commit_sha"]
    assert env.git("--git-dir", str(bare), "show", "main:NOTES.md") == "unrelated\n"
    assert "return b + a" in env.git("--git-dir", str(bare), "show", "main:calc.py")

