"""#1719: one lane RECHECK from start to land, in lane repair mode and in task mode.

The same script runs every mode: a three-task stack (calc.py <- mul.py <- sub.py) is judged, the reviewer's finding
is T1's, the command `office status` names does the repair, round 2 approves and `office land` merges. Harnesses and
GitHub are fakes, so the counts are Office's own: they are not GitHub's branch protection, merge queue or how it marks
a member PR, and not the builder time a real restack takes. Two tests check statements of
docs/review-convergence.md against the CLI. The last one reads the briefs of a resumed reviewer that works from a
snapshot.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from conftest import start_inline
from office import adapters, config, gates
from test_convergence_contract import _events, _gates, _q, _scope, finding
from test_land import _integration_tree, _main_tree
from test_lane_repair_landing import MEMBERS, MERGE, REPAIRED_ADD, _merges, _plan, _prs, _run, _task
from test_lane_repair_review import CHANGE, NOTICE, _brief_of, _ddir, _full_of, _repaired, _resumable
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


# ------------------------------------------------------------------ what the reference says to do

def _reference_says(*sentences: str) -> None:
    text = " ".join((Path(__file__).parents[2] / "docs" / "review-convergence.md").read_text().split())
    for sentence in sentences:
        assert sentence in text, sentence


def test_dismissing_a_cleanup_after_fix_leaves_the_repair_as_the_reference_says(env):
    cleanup = finding("F1", owner="T1", blocking=False, what="the sum should commute")
    env.trust()
    env.script(executor=[*STACK], convergence_reviewer=[{"reply": f"VERDICT: APPROVED\n{cleanup}\nNEXT proceed"}])
    start_inline(env, plan=_plan(), extra=("--set", "review.repair_mode=lane"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, check=0)
    env.office("disposition", "L-T1:F1", "fix", check=0)
    assert _task(env, "X1")["status"] == "planned" and "office dispatch X1" in _status(env)["next"]

    env.office("disposition", "L-T1:F1", "dismissed", "--", "not a problem", check=0)

    assert _task(env, "X1")["status"] == "planned"
    assert any("sum should commute" in line for line in _task(env, "X1")["accept"])
    _reference_says("dismissing that finding afterwards does not recall it, as in task mode",
                    "(`office dispatch X1` for a repair that has not run)")


def test_the_reference_command_for_a_stronger_repair_producer_is_accepted(env):
    env.trust()
    again = {"write": {"calc.py": REPAIRED_ADD + "# again\n"}, "submit": True}
    env.script(executor=[*STACK, FIX, again], convergence_reviewer=[_reply(F1), _reply(F1), OK])
    start_inline(env, plan=_plan(), extra=("--set", "review.repair_mode=lane", "--review-rounds", "2"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, check=0)
    env.office("dispatch", "X1", check=0)
    env.office("decide", "L-T1", "escalate", "--quote", "try a stronger producer", check=0)

    env.office("rerun", "X1", "--fresh", "--reroute", check=0)

    assert len(_q(env, "SELECT 1 FROM dispatches WHERE task_id='X1' AND role='executor'")) == 2
    assert _scope(env, "L-T1")["status"] == "approved", _status(env)
    _reference_says("a lane repair: `office rerun X1 --fresh --reroute`")


# ------------------------------------------------------------------ a resumed reviewer on a snapshot

def test_a_resumed_reviewer_on_a_snapshot_is_never_told_the_shared_checkout(env, monkeypatch):
    """A reviewer with no read-only sandbox reads a snapshot, so neither of its briefs may name the shared checkout."""
    resumed = _resumable(monkeypatch)
    profile, review, checkouts = adapters.profile, gates.run_reviewer, []

    def guarded(adapter, kind):
        found = profile(adapter, kind)
        return found and {**found, "verify_worktree_unchanged": True}

    def recording(con, run, gate, role, brief, **kw):
        checkouts.append(str(kw["cwd"]))
        return review(con, run, gate, role, brief, **kw)

    monkeypatch.setattr(adapters, "profile", guarded)
    monkeypatch.setattr(gates, "run_reviewer", recording)

    first, second = _repaired(env)

    assert resumed == [(second["reviewer_dispatch_id"], first["reviewer_dispatch_id"])]
    brief, full = _brief_of(env, second), _full_of(env, second).read_text()
    assert CHANGE in brief and NOTICE in brief, brief
    snapshot = str(_ddir(env, second) / "snapshot")
    for text in (brief, full):
        assert snapshot in text and checkouts[-1] not in text, text
