"""#1183, #1409: the visual spec is part of what a lane's visual review judged, and a visual finding that names no
file belongs to the task whose `visual:` block the visual gate captured.

Reviewers and the page capture are scripted fakes; the amendments, re-acceptances and compositions are the real commands.
"""
from __future__ import annotations

import json

import pytest

from conftest import GOOD_ADD, PLAN_ONE, task_row
from test_convergence_contract import (APPROVED, _events, _fake_capture, _gates, _q, _run_row, _scope, _start, _status,
                                       finding, recheck)

PLAN_VISUAL = PLAN_ONE.replace("visual: none", "visual:\n  url: http://localhost:3999/\n  viewports: desktop")
PLAN_STATES = PLAN_VISUAL.replace("viewports: desktop", "viewports: desktop\n  states: default, empty")
VISUAL_OK = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | renders\n" + APPROVED
AREA = "volunteer view + labels @ desktop/after check-in"  # where a visual reviewer points: no file named
CLAUDE = ("--as", "claude/claude-opus-5-5@medium")  # the capture fakes only reach the in-process claude supervisor


def _capture(monkeypatch, tmp_path, failures=()):
    """Fake the page capture; the returned list records the viewports of each task spec it captured."""
    from office import visual
    _fake_capture(monkeypatch, tmp_path)
    inner, seen = visual.capture_all, []

    def capture_all(con, run, task, rev, gate, worktree):
        seen.append((task["id"], (task.get("visual") or {}).get("states")))
        return {**inner(con, run, task, rev, gate, worktree), "product_failures": list(failures)}

    monkeypatch.setattr(visual, "capture_all", capture_all)
    return seen


def _roles(env):
    return [c["role"] for c in env.calls()]


def _amend_visual(env, plan=PLAN_STATES, *, rerun=True):
    """Amend T1's `visual:` block (beyond its capture target, so the task reopens) and let it be re-accepted
    with the tree unchanged: the executor resubmits the same files."""
    env.write_plan(plan)
    env.office("amend", "T1", "--contract", "--", "capture the empty state too", check=0)
    if rerun:
        env.office("rerun", "T1", "--fresh", check=0)


def _blocked_lane(env, monkeypatch, tmp_path, *, cause="capture", extra=()):
    _capture(monkeypatch, tmp_path, [{"cause": cause, "location": "page @ desktop", "summary": "browser did not start"}])
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}, {"submit": True}],
           convergence_reviewer=[{"reply": APPROVED}] * 3, visual_reviewer=[{"reply": VISUAL_OK}] * 3,
           probe=[{"reply": "auto"}], extra=extra)
    env.office("dispatch", "T1", *CLAUDE, check=0)


@pytest.mark.parametrize("cause,state_", [("capture", "evidence_blocked"), ("spec", "unavailable")])
def test_a_visual_spec_amendment_reruns_the_capture_and_keeps_the_code_review(env, monkeypatch, tmp_path, cause, state_):
    """#1183 Expected 1-2: the lane's visual gate is EVIDENCE_BLOCKED / UNAVAILABLE after the code review approved.
    The `visual:` block is amended and T1 re-accepted with an identical tree. The blocked visual gate does not carry
    (it judged nothing of the new spec): the capture runs again on the current composition. The code review's
    verdict carries: it judged nothing that changed."""
    _blocked_lane(env, monkeypatch, tmp_path, cause=cause)
    st = _scope(env, "L-T1")
    assert st["status"] == state_, st
    code_gate = _gates(env, "convergence_review")[0]
    assert code_gate["verdict"] == "APPROVED" and [g["review_status"] for g in _gates(env, "visual")] != ["COMPLETED"]
    calls_before = _roles(env).count("convergence_reviewer")
    captured = _capture(monkeypatch, tmp_path)
    _amend_visual(env)
    after = _scope(env, "L-T1")
    assert task_row(env)["status"] == "accepted" and after["tree"] == st["tree"], "the tree is unchanged"
    assert captured == [("T1", "default, empty")], "the capture re-ran, on the amended spec"
    assert [g["id"] for g in _gates(env, "convergence_review")] == [code_gate["id"]], "no new code review"
    assert _gates(env, "convergence_review")[0]["input_key"] == f"L-T1:{after['commit']}", "its verdict follows the commit"
    assert _roles(env).count("convergence_reviewer") == calls_before
    assert _events(env, "convergence.carried"), "the carry is recorded"
    latest = _gates(env, "visual")[-1]
    assert latest["verdict"] == "APPROVED" and latest["input_key"] == f"L-T1:{after['commit']}", latest
    assert after["status"] == "approved", after


def test_an_unchanged_visual_spec_does_not_carry_a_blocked_visual_gate(env, monkeypatch, tmp_path):
    """The other side: an identical tree with the visual spec untouched keeps the existing rule (a blocked scope is
    reviewed again after its repairs); nothing is carried past a gate that judged nothing."""
    _blocked_lane(env, monkeypatch, tmp_path)
    reviews = len(_gates(env, "convergence_review"))
    con = env.con()
    con.execute("UPDATE tasks SET status='changes_required' WHERE id='T1'")
    con.commit()
    env.office("rerun", "T1", "--fresh", check=0)
    assert not _events(env, "convergence.carried")
    assert len(_gates(env, "convergence_review")) == reviews + 1, "a new code review ran"


def _owner_less_recheck(env, monkeypatch, tmp_path, **kw):
    vis = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | renders\n" + recheck(
        finding("U1", where=AREA, what="the labels are not visible", owner="none"))
    _capture(monkeypatch, tmp_path)
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}, {"submit": True}],
           convergence_reviewer=[{"reply": APPROVED}] * 3, visual_reviewer=[{"reply": vis}, {"reply": VISUAL_OK}],
           probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", *CLAUDE, check=0, **kw)


def test_an_owner_less_visual_finding_belongs_to_the_visual_spec_task(env, monkeypatch, tmp_path):
    """#1409 part 1: a blocking visual finding whose location describes the page and names no valid owner is
    attributed to the task whose `visual:` block was captured, not left as a scope gap."""
    _owner_less_recheck(env, monkeypatch, tmp_path)
    row = _q(env, "SELECT * FROM findings WHERE gate_kind='visual' AND code='U1'")[0]
    assert row["task_id"] == "T1" and json.loads(row["owners"]) == ["T1"], row
    assert _scope(env, "L-T1")["status"] == "recheck" and "scope gap" not in _scope(env, "L-T1")["detail"]
    assert task_row(env)["status"] == "changes_required", "the owner is routed the repair"


def test_the_owner_less_finding_clears_through_the_same_visual_recheck(env, monkeypatch, tmp_path):
    """#1409 part 1, #1183: the visual-block amendment is re-accepted with the tree unchanged: the same visual
    reviewer rechecks on the recomposition and the finding clears, the code review carried."""
    _owner_less_recheck(env, monkeypatch, tmp_path)
    reviews = len(_gates(env, "convergence_review"))
    _amend_visual(env)
    assert len(_gates(env, "convergence_review")) == reviews, "the code review carried"
    latest = _gates(env, "visual")[-1]
    assert latest["verdict"] == "APPROVED" and latest["round"] == 2, latest
    assert _q(env, "SELECT state FROM findings WHERE gate_kind='visual' AND code='U1' ORDER BY created_at DESC")[0][
        "state"] != "open"
    assert _scope(env, "L-T1")["status"] == "approved"


def test_an_owner_less_visual_finding_can_be_dispositioned_fixed(env, monkeypatch, tmp_path):
    """#1409: `office disposition <lane>:<code> fixed` is refused until the visual-spec task has an accepted revision
    newer than the finding, then accepted: it is not refused for want of a second owner."""
    _owner_less_recheck(env, monkeypatch, tmp_path)
    code, out = env.office("disposition", "L-T1:U1", "fixed", "--", "visual block amended")
    assert code == 4 and "fix-unverified" in out, out
    # The re-run capture is blocked, so the finding is still open when the amended task is re-accepted.
    _capture(monkeypatch, tmp_path, [{"cause": "capture", "location": "page @ desktop", "summary": "browser died"}])
    _amend_visual(env)
    assert task_row(env)["status"] == "accepted"
    assert _q(env, "SELECT state FROM findings WHERE gate_kind='visual' AND code='U1'")[0]["state"] == "open"
    code, out = env.office("disposition", "L-T1:U1", "fixed", "--", "visual block amended")
    assert code == 0, out
    assert _q(env, "SELECT disposition FROM findings WHERE gate_kind='visual' AND code='U1'")[0]["disposition"] == "fixed"


def test_a_visual_amendment_reattributes_an_existing_visual_gap(env, monkeypatch, tmp_path):
    """#1409: a finding recorded before the fix (task_id NULL, no owners) is owned by the visual-spec task once an
    amendment touches the lane."""
    _owner_less_recheck(env, monkeypatch, tmp_path)
    con = env.con()
    con.execute("UPDATE findings SET task_id=NULL, owners='[]', dispatch_id=NULL WHERE gate_kind='visual'")
    con.commit()
    env.write_plan(PLAN_STATES)
    env.office("amend", "T1", "--contract", "--", "capture the empty state too", check=0)
    row = _q(env, "SELECT task_id, owners FROM findings WHERE gate_kind='visual' AND code='U1' AND state='open'")
    assert row and row[0]["task_id"] == "T1" and json.loads(row[0]["owners"]) == ["T1"], row


@pytest.mark.parametrize("where", ["screens/missing-state.png", "Header.tsx @ desktop", "src/styles/app.css @ mobile",
                                   "src/ui @ desktop"])
def test_a_code_file_visual_finding_outside_the_lane_is_still_a_scope_gap(env, monkeypatch, tmp_path, where):
    """#720 holds: a visual finding that names a file or directory no lane task owns is an orchestrator scope gap,
    also when the location carries a description after it. (A bare 'Header.tsx @ desktop' read as no file before
    #1409 and went to every lane task; it names a concrete file, so it is a gap like the others.)"""
    vis = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | renders\n" + recheck(
        finding("U1", where=where, what="state not captured", owner="none"))
    _capture(monkeypatch, tmp_path)
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"reply": vis}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", *CLAUDE, check=0)
    assert _q(env, "SELECT task_id FROM findings WHERE gate_kind='visual' AND code='U1'")[0]["task_id"] is None
    assert "scope gap" in _scope(env, "L-T1")["detail"]


def test_next_after_a_visual_block_amendment_does_not_repeat_the_amend_instruction(env, monkeypatch, tmp_path):
    """#1183 Expected 3: a spec defect names amending the `visual:` block. Once that block was amended after the
    capture that found the defect, amending again cannot clear it: only a new capture can."""
    from office import convergence, state
    _blocked_lane(env, monkeypatch, tmp_path, cause="spec")
    con = env.con()
    run = state.get_run(con, _run_row(env)["id"])
    assert "amend the plan visual: block" in convergence.next_action(con, run)
    _amend_visual(env, rerun=False)
    con = env.con()
    run = state.get_run(con, _run_row(env)["id"])
    nxt = convergence.next_action(con, run)
    assert "amend the plan visual: block" not in nxt and "amending it again changes nothing" in nxt, nxt


def test_next_after_a_visual_block_amendment_reads_a_spec_defect_recorded_before_the_digest(env, monkeypatch, tmp_path):
    """#1183 Expected 3 for the in-flight lanes: a scope that recorded no digest compares the amended `visual:`
    block with the plan the spec-defect capture ran under, and an unamended block still says to amend it."""
    from office import convergence, db, state
    _blocked_lane(env, monkeypatch, tmp_path, cause="spec")
    con = env.con()
    with db.transaction(con):
        convergence._set_scope(con, state.get_run(con, _run_row(env)["id"]), "L-T1", reviewed_visual=None)
    assert "amend the plan visual: block" in convergence.next_action(con, state.get_run(con, _run_row(env)["id"]))
    _amend_visual(env, rerun=False)
    con = env.con()
    assert convergence.scope_state(state.get_run(con, _run_row(env)["id"]), "L-T1").get("reviewed_visual") is None
    nxt = convergence.next_action(con, state.get_run(con, _run_row(env)["id"]))
    assert "amend the plan visual: block" not in nxt and "amending it again changes nothing" in nxt, nxt


@pytest.mark.parametrize("location,named", [
    (AREA, False), ("labels on the volunteer view", False), ("desktop/after check-in", False),
    ("labels@desktop/mobile", False), ("v1.2 banner @ desktop", False), ("v1.2", False), ("desktop/mobile layout", False),
    ("Header.tsx @ desktop", True), ("src/styles/app.css @ mobile", True), ("page.tsx line 12", True),
    ("screens/missing-state.png", True), ("calc.py:3", True), ("src/ui @ desktop", True), ("Makefile:12", True)])
def test_only_a_visual_location_that_names_a_file_is_a_file(location, named):
    from office import convergence
    assert convergence._file_location(location, visual=True) is named
    assert convergence._file_location("calc.py:3") and not convergence._file_location("area desktop")


def _approved_visual_lane(env, monkeypatch, tmp_path, plan=PLAN_VISUAL, **kw):
    seen = _capture(monkeypatch, tmp_path)
    _start(env, plan=plan, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}, {"submit": True}],
           convergence_reviewer=[{"reply": APPROVED}] * 3, visual_reviewer=[{"reply": VISUAL_OK}] * 3,
           probe=[{"reply": "auto"}], **kw)
    env.office("dispatch", "T1", *CLAUDE, check=0)
    assert _scope(env, "L-T1")["status"] == "approved"
    seen.clear()
    return seen


def test_an_approved_lane_is_reviewed_visually_again_after_a_visual_spec_amendment(env, monkeypatch, tmp_path):
    """An APPROVED lane must not take the APPROVED cleanup (no review at all) when only the visual spec moved:
    the capture and visual review run again, the code review stands."""
    _approved_visual_lane(env, monkeypatch, tmp_path)
    captured = _capture(monkeypatch, tmp_path)
    _amend_visual(env)
    assert captured == [("T1", "default, empty")]
    assert len(_gates(env, "convergence_review")) == 1 and len(_gates(env, "visual")) == 2
    assert _gates(env, "visual")[-1]["verdict"] == "APPROVED" and _scope(env, "L-T1")["status"] == "approved"
    assert not _events(env, "convergence.cleanup")


def test_a_lane_that_never_had_a_visual_gate_gets_one_when_a_visual_block_is_added(env, monkeypatch, tmp_path):
    _approved_visual_lane(env, monkeypatch, tmp_path, plan=PLAN_ONE)
    assert not _gates(env, "visual")
    captured = _capture(monkeypatch, tmp_path)
    _amend_visual(env, PLAN_STATES)
    assert captured == [("T1", "default, empty")]
    assert len(_gates(env, "convergence_review")) == 1, "the code review carried"
    assert len(_gates(env, "visual")) == 1 and _gates(env, "visual")[0]["verdict"] == "APPROVED"


def test_a_scope_with_no_visual_digest_is_reviewed_again_not_carried(env, monkeypatch, tmp_path):
    """State recorded before the digest existed cannot show that its visual review judged the amended spec: the
    earlier rule (the contract versions moved, so review again) holds for it."""
    from office import convergence, db, state
    _approved_visual_lane(env, monkeypatch, tmp_path)
    con = env.con()
    with db.transaction(con):
        convergence._set_scope(con, state.get_run(con, _run_row(env)["id"]), "L-T1", reviewed_visual=None)
    _capture(monkeypatch, tmp_path)
    _amend_visual(env)
    assert len(_gates(env, "convergence_review")) == 2 and len(_gates(env, "visual")) == 2
    assert not _events(env, "convergence.carried")


def test_a_waived_visual_gate_still_binds_after_a_visual_spec_amendment(env, monkeypatch, tmp_path):
    """A waiver of the visual gate on this tree stands: the capture does not run again."""
    _blocked_lane(env, monkeypatch, tmp_path, extra=("--end-state", "merge"))
    code, out = env.office("approve", "waive", "L-T1:visual", "--as", "orchestrator", "--reason", "user delegated landing")
    assert code == 0 and _scope(env, "L-T1")["status"] == "waived", out
    visual_gates = len(_gates(env, "visual"))
    captured = _capture(monkeypatch, tmp_path)
    _amend_visual(env)
    assert captured == [] and len(_gates(env, "visual")) == visual_gates
    assert len(_gates(env, "convergence_review")) == 1 and _scope(env, "L-T1")["status"] == "waived"


def test_a_visual_change_with_an_acceptance_change_is_reviewed_by_code_again(env, monkeypatch, tmp_path):
    """Only a visual-block-only amendment keeps the code review: a changed acceptance criterion needs a new one."""
    _blocked_lane(env, monkeypatch, tmp_path)
    _capture(monkeypatch, tmp_path)
    _amend_visual(env, PLAN_STATES.replace("- calc.add(2, 3) == 5", "- calc.add(2, 3) == 5\n- calc.add(0, 0) == 0"))
    assert len(_gates(env, "convergence_review")) == 2, "the acceptance change is judged by a new code review"


def test_a_visual_only_ordinary_amendment_carries_the_code_review_too(env, monkeypatch, tmp_path):
    """The ordinary amendment path rebases the code review as the contract path does."""
    _blocked_lane(env, monkeypatch, tmp_path)
    _capture(monkeypatch, tmp_path)
    env.write_plan(PLAN_STATES)
    code, out = env.office("amend", "T1", "--", "capture the empty state too")
    assert code == 0, out
    if task_row(env)["status"] != "accepted":
        env.office("rerun", "T1", "--fresh", check=0)
    assert len(_gates(env, "convergence_review")) == 1 and _scope(env, "L-T1")["status"] == "approved"


PLAN_VISUAL_LANE = """# Plan

## Requirements
done:
- add and mul exist
blast_radius: repo

## Tasks
### T1: Implement add
scope: calc.py
lane: core
depends: none
checks: python3 -c "import calc; assert calc.add(2, 3) == 5"
accept:
- calc.add(2, 3) == 5
visual:
  url: http://localhost:3999/
  viewports: desktop
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal

### T2: Implement mul
scope: mul.py
lane: core
depends: none
checks: python3 -c "import mul; assert mul.mul(2, 3) == 6"
accept:
- mul.mul(2, 3) == 6
visual: none
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
"""


def test_an_owner_less_visual_finding_belongs_to_the_task_with_the_visual_block_only(env, monkeypatch, tmp_path):
    """In a lane of two tasks only T1 declares a `visual:` block, so only T1 owns a finding no file locates."""
    from conftest import GOOD_MUL
    vis = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | renders\n" + recheck(
        finding("U1", where=AREA, what="the labels are not visible", owner="none"))
    _capture(monkeypatch, tmp_path)
    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    _start(env, plan=PLAN_VISUAL_LANE, executor=[{"write_by_task": work, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}] * 3, visual_reviewer=[{"reply": vis}] * 3, probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "T2", "--parallel", *CLAUDE, check=0)
    rows = _q(env, "SELECT task_id, owners FROM findings WHERE gate_kind='visual' AND code='U1' AND state='open'")
    assert [r["task_id"] for r in rows] == ["T1"] and json.loads(rows[0]["owners"]) == ["T1"], rows
    assert task_row(env, "T2")["status"] == "accepted", "the task with no visual block is not reopened"
