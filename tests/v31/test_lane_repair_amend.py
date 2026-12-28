"""#1719: a lane repair stays correct through amendments, removed and added members, and a moved default branch.

Every run is the three-task stack of test_lane_repair_routing (calc.py <- mul.py <- sub.py), driven through the real CLI
with scripted fake executors and reviewers. GitHub is the scripted fake `gh` over a real bare origin.
"""
from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import pytest

from conftest import GOOD_ADD, GOOD_MUL, start_inline
from office import briefs, db, dispatch as office_dispatch, gates, guide, lane_repair, paths, preflight, state, submit
from test_convergence_contract import _events, _q, _scope
from test_lane_repair_landing import (GOOD_NEG, GOOD_SUB, MEMBERS, MERGE, REPAIRED_ADD, REPAIRED_SUB,
                                      _commit_of, _hand_merge, _merges, _plan, _prs, _run, _task, _task_block)
from test_lane_repair_routing import (EXTERNAL, F1, FIX, OK, REPAIRED_MUL, _brief, _by_hand, _dispatches, _lane,
                                      _lane_reviews, _reply, _revision, _status)
from test_land import _main_tree
from test_rebase_carry import _behind_once, _landing, _move_main, _s_rebase
from test_task_prs import github

FILES = {"T1": ("calc.py", "import calc; assert calc.add(2, 3) == 5"),
         "T2": ("mul.py", "import mul; assert mul.mul(2, 3) == 6"),
         "T3": ("sub.py", "import sub; assert sub.sub(3, 2) == 1"),
         "T4": ("neg.py", "import neg; assert neg.neg(1) == -1")}
ZERO_MUL = GOOD_MUL + "# zero\n"
THEIR_MUL = "def mul(a, b):\n    return a * b * 1\n"
MERGED_MUL = "def mul(a, b):\n    return b * a * 1\n"
BOTH = {"write": {"calc.py": REPAIRED_ADD, "mul.py": REPAIRED_MUL}, "submit": True}


def _redo(path: str, text: str) -> dict:
    """An executor relaunched by the first amendment: it acks it, writes and submits."""
    return {"ack": "A1", "write": {path: text}, "submit": True}


def _chain(*ids: str, alone: tuple[str, ...] = ()) -> str:
    """The stack plan with exactly these tasks, each on the one before it; `alone` tasks depend on nothing."""
    blocks = [_task_block(t, *FILES[t], ids[i - 1] if i else "none") for i, t in enumerate(ids)]
    blocks += [_task_block(t, *FILES[t], "none") for t in alone]
    return _plan().split("## Tasks")[0] + "## Tasks\n" + "".join(blocks)


def _end(env, tid: str) -> None:
    """The hand-started session of `tid` ends, as an external executor's does when its terminal closes."""
    con = env.con()
    con.execute("UPDATE dispatches SET status='exited', ended_at='2026-01-01T00:00:00+00:00' WHERE id=?",
                (_dispatches(env, tid)[-1]["id"],))
    con.commit()
    con.close()


def _drop(env, gone: str) -> None:
    """Amend away `gone` (the last task) from the plan as it stands, keeping what earlier amendments added."""
    draft = env.repo / ".office" / "plans" / _run(env)["id"].split("-", 1)[0][:8] / "PLAN.md"
    _amend_plan(env, draft.read_text().split(f"### {gone}:")[0], f"drop {gone}")


def _amend_plan(env, text: str, why: str) -> str:
    env.write_plan(text)
    code, out = env.office("amend", "plan", "--contract", "--", why)
    assert code == 0, out
    return out


def _at(env, tid: str, path: str) -> str | None:
    """`path` in `tid`'s accepted tree, or None."""
    tree = _revision(env, tid)["tree_sha"]
    if path not in env.git("ls-tree", "--name-only", tree).split():
        return None
    return env.git("show", f"{tree}:{path}")


def _merge_lands(env) -> None:
    """The lane PR merges, and the default branch then holds exactly the reviewed repair tree."""
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert _main_tree(env, env.tmp / "origin.git") == _revision(env, "X1")["tree_sha"]


def _repaired(env, *later, reviews=(OK, OK, OK, OK), fix=FIX, github_env=None, extra=()):
    """The stack repaired and approved: X1 accepted over T1, T2, T3."""
    if github_env is not None:
        github(env, github_env)
    _lane(env, [_reply(F1), *reviews], fix, *later, extra=extra)
    env.office("dispatch", "X1", check=0)
    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted")
    assert _scope(env, "L-T1")["status"] == "approved"


def _converged(env, lane: str = "L-T1") -> None:
    scope = _scope(env, lane)
    assert scope["status"] == "approved", (scope, _status(env))
    assert scope["tree"] == _revision(env, "X1")["tree_sha"], scope


# ------------------------------------------------------------------ an amended member

def test_an_amended_member_restacks_the_repair_once_and_keeps_the_earlier_fix(env):
    _repaired(env, _redo("mul.py", ZERO_MUL))
    revisions = len(_q(env, "SELECT 1 FROM revisions WHERE task_id='X1'"))

    env.office("amend", "T2", "--add-accept", "mul handles zero", "--", "zero", check=0)

    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)
    assert len(_dispatches(env, "X1")) == 1 and len(_dispatches(env, "T3")) == 1 and len(_dispatches(env, "T2")) == 2
    assert len(_q(env, "SELECT 1 FROM revisions WHERE task_id='X1'")) == revisions + 1
    assert _at(env, "X1", "calc.py") == REPAIRED_ADD and _at(env, "X1", "mul.py") == ZERO_MUL
    assert "mul handles zero" in _task(env, "X1")["accept"]
    _converged(env)


def _check_gates(env, tid: str = "X1") -> list[dict]:
    return _q(env, "SELECT * FROM gates WHERE task_id=? AND kind='checks' ORDER BY created_at", (tid,))


def test_a_checks_only_amendment_runs_the_repairs_checks_on_its_accepted_commit(env):
    _repaired(env)
    revision, reviews = _task(env, "X1")["accepted_revision_id"], len(_lane_reviews(env))

    code, out = env.office("amend", "T2", "--add-check", "test -f mul.py", "--", "also the file")

    assert code == 0 and "checks rerun on T2,X1" in out, out
    assert "test -f mul.py" in _task(env, "X1")["checks"]
    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)
    first, again = _check_gates(env)
    assert first["revision_id"] == again["revision_id"] == revision and again["verdict"] == "APPROVED", dict(again)
    assert again["summary"].startswith("4/4"), again["summary"]  # the new check ran on the repaired commit
    assert _task(env, "X1")["accepted_revision_id"] == revision and len(_dispatches(env, "X1")) == 1
    assert not _q(env, "SELECT 1 FROM deliveries WHERE task_id='X1'")
    assert [t["id"] for t in _q(env, "SELECT id FROM tasks WHERE id LIKE 'X%'")] == ["X1"]
    assert len(_lane_reviews(env)) == reviews
    _converged(env)


def test_a_new_check_the_repaired_commit_fails_reopens_only_the_repair(env, monkeypatch):
    fixed = REPAIRED_ADD + "# T2 reads this\n"
    _repaired(env, {"write": {"calc.py": fixed}, "submit": True}, github_env=monkeypatch)
    old = "grep -q 'a + b' calc.py || grep -q 'T2 reads this' calc.py"  # true before the repair, false after

    env.office("amend", "T2", "--add-check", old, "--", "the note", check=0)

    data = _status(env)
    assert data["tasks"] == {**dict.fromkeys(MEMBERS, "accepted"), "X1": "changes_required"}, data
    assert "office rerun X1" in data["next"], data["next"]
    (found,) = _q(env, "SELECT * FROM findings WHERE task_id='X1' AND gate_kind='checks' AND state='open'")
    assert "T2 reads this" in found["summary"] + (found["location"] or ""), dict(found)
    assert env.office(*MERGE)[0] != 0 and not _merges(env)  # nothing lands while the repair is open

    env.office("rerun", "X1", "--fresh", check=0)

    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)
    assert _at(env, "X1", "calc.py") == fixed and all(len(_dispatches(env, t)) == 1 for t in MEMBERS)
    _converged(env)
    _merge_lands(env)


def test_a_submitted_repair_is_not_accepted_on_the_checks_it_was_submitted_with(env):
    """The amendment arrives while the repair's first checks run: their result no longer counts."""
    from office import plans

    _repaired(env)
    con, run = env.con(), _run(env)
    revision = _task(env, "X1")["accepted_revision_id"]
    with db.transaction(con, run["id"]):  # as it stood while those checks ran
        con.execute("UPDATE gates SET status='running', verdict=NULL WHERE task_id='X1' AND kind='checks'")
        state.update_task(con, run["id"], "X1", status="submitted", accepted_revision_id=None)
        assert plans.rerun_repair_checks(con, run, "X1", "A9")
    first, again = _check_gates(env)
    assert first["status"] == "cancelled" and again["status"] == "queued" and again["revision_id"] == revision
    passed = {"verdict": "PASS", "summary": "3/3 checks passed", "results": []}
    with db.transaction(con, run["id"]):
        gates.ingest_task_gate(con, run, first["id"], passed)
    assert _task(env, "X1")["status"] == "submitted"  # the late pass of the old checks accepts nothing
    with db.transaction(con, run["id"]):
        gates.ingest_task_gate(con, run, again["id"], passed)
    con.close()
    assert _task(env, "X1")["status"] == "accepted"


def test_a_running_repair_is_accepted_only_after_it_acks_the_new_checks(env):
    _lane(env, [_reply(F1), OK, OK], FIX)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    env.office("amend", "T2", "--add-check", "test -f mul.py", "--", "also the file", check=0)
    (told,) = _q(env, "SELECT * FROM deliveries WHERE task_id='X1'")
    assert "the checks of T2 changed" in told["content"], told["content"]
    (prompt,) = _q(env, "SELECT payload_json FROM outbox WHERE kind='notify_worker'")
    assert "T2" in json.loads(prompt["payload_json"])["text"], prompt

    out = _by_hand(env, "X1", {"calc.py": REPAIRED_ADD})

    assert "office ack A1" in out and _status(env)["tasks"]["X1"] != "accepted", out
    env.office("ack", "A1", cwd=Path(_dispatches(env, "X1")[0]["worktree"]), env=_x1_worker(env), check=0)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD + "# acked\n"})
    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)
    assert _check_gates(env)[-1]["summary"].startswith("4/4"), dict(_check_gates(env)[-1])
    _converged(env)


def _x1_worker(env) -> dict:
    d = _dispatches(env, "X1")[-1]
    return {"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"], "OFFICE_TASK_ID": "X1", "OFFICE_ROLE": "executor"}


MANUAL = {"OFFICE_JOBS": "manual"}
LATER = "test -f later.py"  # fails on every commit, the base included


def test_a_new_check_stays_new_through_a_second_amendment(env):
    _repaired(env)
    env.office("amend", "T1", "--add-check", LATER, "--", "one", env=MANUAL, check=0)
    env.office("amend", "T2", "--add-check", "test -f mul.py", "--", "two", env=MANUAL, check=0)

    env.office("resume", check=0)

    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)
    assert [g["status"] for g in _check_gates(env)] == ["done", "cancelled", "done"]
    assert "later.py" in str(_open_check_findings(env))


def test_a_second_new_check_reaches_the_repair_when_its_member_adds_no_commit(env):
    """T2's first re-check is still open, so the second amendment redoes T2, which has nothing to change."""
    _repaired(env, {"ack": "A2", "submit": True})
    env.office("amend", "T2", "--add-check", "test -f mul.py", "--", "one", env=MANUAL, check=0)
    # True for the member's own commit, false for the repaired one.
    env.office("amend", "T2", "--add-check", "grep -q 'a + b' calc.py", "--", "two", env=MANUAL, check=0)

    env.office("resume", check=0)
    if _status(env)["tasks"]["T2"] != "accepted":
        env.office("rerun", "T2", "--fresh", check=0)

    assert _commit_of(env, "T2") and _status(env)["tasks"]["T2"] == "accepted", _status(env)
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)
    assert "a + b" in str(_open_check_findings(env))


def test_correcting_a_bad_check_settles_the_repair_without_an_executor(env):
    _repaired(env)
    bad = "grep -q 'a + b' calc.py"
    env.office("amend", "T2", "--add-check", bad, "--", "too strict", check=0)
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)

    env.office("amend", "T2", "--drop-check", bad, "--", "wrong check", check=0)

    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)
    assert len(_dispatches(env, "X1")) == 1 and not _open_check_findings(env)
    _converged(env)


def test_a_repair_with_open_review_findings_is_not_accepted_by_a_checks_rerun(env):
    _repaired_open(env)
    ran = len(_check_gates(env))

    env.office("amend", "T2", "--add-check", "test -f mul.py", "--", "also the file", check=0)

    assert _status(env)["tasks"]["X1"] == "changes_required" and len(_check_gates(env)) == ran, _status(env)
    assert "test -f mul.py" in _task(env, "X1")["checks"]  # its next brief carries it


def test_a_submitted_repair_whose_session_is_still_open_runs_the_checks_and_is_not_told(env):
    _lane(env, [_reply(F1), OK, OK], FIX)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD})
    revision = _task(env, "X1")["accepted_revision_id"]
    con = env.con()  # a hand-started session that has not ended
    con.execute("UPDATE dispatches SET status='running', ended_at=NULL WHERE task_id='X1'")
    con.commit()
    con.close()

    env.office("amend", "T2", "--add-check", "test -f mul.py", "--", "also the file", check=0)

    assert not _q(env, "SELECT 1 FROM deliveries WHERE task_id='X1'")
    assert _status(env)["tasks"]["X1"] == "accepted" and _task(env, "X1")["accepted_revision_id"] == revision
    assert len(_check_gates(env)) == 2


def _open_check_findings(env) -> list[dict]:
    return _q(env, "SELECT * FROM findings WHERE task_id='X1' AND gate_kind='checks' AND state='open'")


def _repaired_open(env) -> None:
    """The repair was accepted, and the second lane review sent it back."""
    _lane(env, [_reply(F1), _reply(F1)], FIX)
    env.office("dispatch", "X1", check=0)
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)


def test_a_dropped_check_another_member_still_has_leaves_the_repair_alone(env):
    _repaired(env)
    for tid in ("T1", "T2"):
        env.office("amend", tid, "--add-check", "test -f calc.py", "--", "the file", check=0)
    ran = len(_check_gates(env))

    env.office("amend", "T2", "--drop-check", "test -f calc.py", "--", "once is enough", check=0)

    assert len(_check_gates(env)) == ran == 2 and "test -f calc.py" in _task(env, "X1")["checks"]
    assert _status(env)["tasks"]["X1"] == "accepted"


def test_only_a_check_that_failed_before_the_repair_keeps_its_allowance(env):
    """`test -f later.py` fails on every commit, so on the base too. Amended in, it is new and reopens the repair; one
    the repair already passed with is known, and the next amendment does not turn it into a finding."""
    known = "test -f known.py"
    _repaired_with(env, known)
    assert "pre-existing" in _check_gates(env)[0]["summary"], dict(_check_gates(env)[0])

    env.office("amend", "T1", "--add-check", "test -f calc.py", "--", "the file", check=0)
    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)

    env.office("amend", "T1", "--add-check", "test -f later.py", "--", "a new one", check=0)
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)
    (found,) = _q(env, "SELECT * FROM findings WHERE task_id='X1' AND gate_kind='checks' AND state='open' AND "
                       "severity!='low'")
    assert "later.py" in found["summary"] + (found["location"] or ""), dict(found)


def _repaired_with(env, check: str) -> None:
    """The repaired stack whose first task carries `check` from the start."""
    plan = _chain(*MEMBERS)
    block = plan.split("### T2:")[0]
    line = next(li for li in block.splitlines() if li.startswith("checks:") and "calc" in li)
    _lane(env, [_reply(F1), OK, OK], FIX, plan=plan.replace(line, f"checks:\n- {line.removeprefix('checks: ')}\n- {check}", 1))
    env.office("dispatch", "X1", check=0)
    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)


def test_a_member_redone_for_the_new_check_restacks_the_repair(env):
    _repaired(env, {"write": {"mul.py": ZERO_MUL}, "submit": True})

    # The repaired commit passes this one; the member's own commit, from before the repair, does not.
    env.office("amend", "T2", "--add-check", "! grep -q 'a + b' calc.py || grep -q zero mul.py", "--", "it", check=0)
    data = _status(env)
    assert data["tasks"]["T2"] == "changes_required" and "office rerun T2" in data["next"], data
    assert data["tasks"]["X1"] == "submitted" and _check_gates(env)[-1]["verdict"] == "APPROVED", data
    env.office("rerun", "T2", "--fresh", check=0)

    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)
    assert len(_dispatches(env, "X1")) == 1  # restacked without an executor, keeping the repair
    assert _at(env, "X1", "mul.py") == ZERO_MUL and _at(env, "X1", "calc.py") == REPAIRED_ADD
    _converged(env)


@pytest.mark.parametrize("mode", ["task", None])
def test_a_checks_only_amendment_without_a_repair_reruns_only_its_own_task(env, mode):
    _lane(env, [OK], mode=mode)
    before = {t: len(_check_gates(env, t)) for t in MEMBERS}

    code, out = env.office("amend", "T2", "--add-check", "test -f mul.py", "--", "also the file")

    assert code == 0 and "checks rerun on T2" in out and "X1" not in out, out
    assert {t: len(_check_gates(env, t)) for t in MEMBERS} == {**before, "T2": before["T2"] + 1}
    assert not _q(env, "SELECT 1 FROM deliveries") and _status(env)["tasks"] == dict.fromkeys(MEMBERS, "accepted")


def test_a_redone_member_that_conflicts_gives_the_repair_the_conflict(env, monkeypatch):
    _repaired(env, _redo("mul.py", THEIR_MUL), github_env=monkeypatch, fix=BOTH)
    env.office("amend", "T2", "--add-accept", "mul multiplies by one", "--", "one", check=0)
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)
    assert "office rerun X1" in _status(env)["next"], _status(env)["next"]

    env.office("rerun", "X1", "--fresh", env=EXTERNAL, check=0)

    brief = _brief(env, "X1")
    assert "RESTACK FIRST" in brief and "mul.py" in brief and _commit_of(env, "T3") in brief, brief
    merged = _dispatches(env, "X1")[-1]["base_commit"]
    assert merged == _commit_of(env, "T3")  # measured against the members it has to merge
    _merge(env, _commit_of(env, "T3"))
    _by_hand(env, "X1", {"mul.py": MERGED_MUL})
    _converged(env)
    assert _at(env, "X1", "calc.py") == REPAIRED_ADD and _at(env, "X1", "mul.py") == MERGED_MUL
    env.git("merge-base", "--is-ancestor", _commit_of(env, "T2"), _commit_of(env, "X1"))
    _merge_lands(env)


# ------------------------------------------------------------------ removed members

def _merge(env, commit: str) -> None:
    """The repair's executor, by hand: merge `commit` into its worktree and resolve toward the repair's own lines."""
    wt = Path(_dispatches(env, "X1")[-1]["worktree"])
    env.git("-c", "user.email=a@b", "-c", "user.name=w", "merge", "-q", "-X", "ours", "--no-edit", commit, cwd=wt)


def _lands_without(env, gone: str, kept: dict[str, str]) -> None:
    lane = next(s for s in _landing(env)["convergence"] if _scope(env, s)["status"] == "approved"
                and "X1" in _scope(env, s)["approved"]["tasks"])
    _converged(env, lane)
    assert _at(env, "X1", gone) is None, gone
    for path, text in kept.items():
        assert _at(env, "X1", path) == text, path
    _merge_lands(env)


@pytest.mark.parametrize("carry", ["true", "false"], ids=["carry", "no-carry"])
def test_removing_the_last_member_takes_its_work_out_of_the_repair(env, monkeypatch, carry):
    redo = {"write": {"calc.py": REPAIRED_ADD + "# kept\n"}, "submit": True}
    _repaired(env, redo, github_env=monkeypatch, extra=("--set", f"review.rebase_carry={carry}"))

    _amend_plan(env, _chain("T1", "T2"), "drop sub")

    assert _task(env, "X1")["depends"] == ["T1", "T2"] and _task(env, "X1")["scope"] == ["calc.py", "mul.py"]
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)
    assert "office rerun X1" in _status(env)["next"], _status(env)["next"]
    code, out = env.office(*MERGE)
    assert code == 4 and not _merges(env), out  # nothing lands while the repair holds the removed work
    env.office("rerun", "X1", "--fresh", check=0)
    _lands_without(env, "sub.py", {"mul.py": GOOD_MUL, "calc.py": REPAIRED_ADD + "# kept\n"})


def test_removing_the_middle_member_takes_its_work_out_of_both(env, monkeypatch):
    _repaired(env, _redo("sub.py", GOOD_SUB + "# on calc\n"), github_env=monkeypatch)

    _amend_plan(env, _chain("T1", "T3"), "drop mul")

    assert _task(env, "X1")["depends"] == ["T1", "T3"]
    # T3's relaunch took the removed work out before it ran, and its redo carried that into a clean restack
    assert _status(env)["tasks"]["T3"] == "accepted" and len(_dispatches(env, "X1")) == 1, _status(env)
    _lands_without(env, "mul.py", {"calc.py": REPAIRED_ADD, "sub.py": GOOD_SUB + "# on calc\n"})


def test_removing_the_first_member_names_the_work_the_repair_has_to_take_out(env, monkeypatch):
    """The repair edited the removed task's own file, so Office cannot take it out: the brief names it."""
    github(env, monkeypatch)
    _lane(env, [_reply(F1), OK, OK, OK], FIX)
    env.office("dispatch", "X1", check=0)
    removed = _commit_of(env, "T1")
    env.script(executor=[_redo("mul.py", GOOD_MUL + "# 2\n"), _redo("sub.py", GOOD_SUB + "# 3\n")],
               convergence_reviewer=[OK, OK])
    _amend_plan(env, _chain("T2", "T3"), "drop add")
    for tid in ("T2", "T3"):
        if _status(env)["tasks"][tid] == "changes_required":
            env.office("rerun", tid, "--fresh", check=0)
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)

    env.office("rerun", "X1", "--fresh", env=EXTERNAL, check=0)

    dispatch = _dispatches(env, "X1")[-1]
    brief = (paths.run_dir(_run(env)["id"]) / "dispatches" / dispatch["id"] / "brief.md").read_text()
    assert "REMOVED WORK" in brief and removed in brief and "calc.py" in brief, brief
    stub = env.git("show", f"{_run(env)['base_sha']}:calc.py")
    _merge(env, _commit_of(env, "T3"))
    _by_hand(env, "X1", {"calc.py": stub, "mul.py": GOOD_MUL + "# 2\n# kept\n"})
    scope = _scope(env, "L-T2")
    assert scope["status"] == "approved" and scope["tree"] == _revision(env, "X1")["tree_sha"], (scope, _status(env))
    assert _at(env, "X1", "calc.py") == stub
    _merge_lands(env)


def test_removing_a_member_during_a_merge_conflict_keeps_neither_its_work_nor_the_conflict(env, monkeypatch):
    _repaired(env, _redo("mul.py", THEIR_MUL), github_env=monkeypatch, fix=BOTH)
    env.office("amend", "T2", "--add-accept", "mul multiplies by one", "--", "one", check=0)
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)

    _drop(env, "T3")  # while the repair waits on its conflict

    env.office("rerun", "X1", "--fresh", env=EXTERNAL, check=0)
    _merge(env, _commit_of(env, "T2"))
    _by_hand(env, "X1", {"mul.py": MERGED_MUL})
    _lands_without(env, "sub.py", {"calc.py": REPAIRED_ADD})


def test_removing_a_member_while_the_repair_runs_tells_it_and_refuses_the_held_work(env, monkeypatch):
    github(env, monkeypatch)
    _lane(env, [_reply(F1), OK, OK], FIX)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    did = _dispatches(env, "X1")[0]["id"]

    _amend_plan(env, _chain("T1", "T2"), "drop sub")

    (told,) = _q(env, "SELECT * FROM deliveries WHERE task_id='X1'")
    assert told["dispatch_id"] == did and "removed T3" in told["content"], dict(told)
    assert _task(env, "X1")["scope"] == ["calc.py", "mul.py"]
    worker = {"OFFICE_RUN_ID": _run(env)["id"], "OFFICE_DISPATCH_ID": did, "OFFICE_TASK_ID": "X1",
              "OFFICE_ROLE": "executor"}
    wt = Path(_dispatches(env, "X1")[0]["worktree"])
    env.office("ack", told["amendment_id"].split(":")[-1], cwd=wt, env=worker, check=0)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD})
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)  # it still holds sub.py
    env.git("rm", "-q", "sub.py", cwd=wt)  # told to take it out, the live worker does
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD + "# kept\n"})
    _lands_without(env, "sub.py", {"mul.py": GOOD_MUL, "calc.py": REPAIRED_ADD + "# kept\n"})


def test_removing_members_until_one_is_left_still_lands_the_lane(env, monkeypatch):
    redo = {"write": {"calc.py": REPAIRED_ADD + "# kept\n"}, "submit": True}
    _repaired(env, redo, github_env=monkeypatch)
    _amend_plan(env, _chain("T1"), "only add is left")
    assert _task(env, "X1")["depends"] == ["T1"] and _task(env, "X1")["status"] == "changes_required"
    assert "office rerun X1" in _status(env)["next"], _status(env)["next"]
    env.office("rerun", "X1", "--fresh", check=0)
    _lands_without(env, "sub.py", {"calc.py": REPAIRED_ADD + "# kept\n"})
    assert _at(env, "X1", "mul.py") is None


def test_removing_every_member_cancels_the_repair_and_the_rest_of_the_run_lands(env, monkeypatch):
    github(env, monkeypatch)
    stack = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}, "T3": {"sub.py": GOOD_SUB},
             "T4": {"neg.py": GOOD_NEG}}
    _lane(env, [_reply(F1), OK, OK, OK], FIX, plan=_chain(*MEMBERS, alone=("T4",)),
          executors=[{"write_by_task": stack, "submit": True}] * 3)
    env.script(executor=[{"write_by_task": stack, "submit": True}, {"write": {"calc.py": REPAIRED_ADD}, "submit": True}],
               convergence_reviewer=[OK, OK, OK])
    env.office("dispatch", "T4", check=0)

    _amend_plan(env, _chain(alone=("T4",)), "drop the arithmetic stack")

    assert _task(env, "X1")["status"] == "cancelled"
    assert _status(env)["tasks"]["T4"] == "accepted" and _status(env)["next"], _status(env)
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert [p for p in _prs(env) if _prs(env)[p]["state"] == "merged"] == ["T4"]


def test_a_member_added_to_a_repaired_lane_joins_the_repair_and_lands_with_it(env, monkeypatch):
    _repaired(env, {"write": {"neg.py": GOOD_NEG}, "submit": True}, github_env=monkeypatch)

    _amend_plan(env, _chain(*MEMBERS, "T4"), "add neg on top")

    assert _task(env, "X1")["depends"] == [*MEMBERS, "T4"] and "neg.py" in _task(env, "X1")["scope"]
    assert "office dispatch T4" in _status(env)["next"], _status(env)["next"]
    env.office("dispatch", "T4", check=0)
    assert _status(env)["tasks"]["X1"] == "accepted" and len(_dispatches(env, "X1")) == 1, _status(env)
    _converged(env)
    assert _at(env, "X1", "calc.py") == REPAIRED_ADD and _at(env, "X1", "neg.py") == GOOD_NEG
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert _main_tree(env, env.tmp / "origin.git") == _revision(env, "X1")["tree_sha"]
    assert _task(env, "T4")["pr"]["landed_by"] == "X1"


def test_removing_a_middle_member_while_the_repair_runs_lets_the_live_worker_take_it_out(env, monkeypatch):
    from office import amend, db

    github(env, monkeypatch)
    _lane(env, [_reply(F1), OK, OK], _redo("sub.py", GOOD_SUB + "# without mul\n"))
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    wt = Path(_dispatches(env, "X1")[0]["worktree"])

    _amend_plan(env, _chain("T1", "T3"), "drop mul")

    deliveries = "SELECT * FROM deliveries WHERE task_id='X1' AND status='queued'"
    (first,) = _q(env, deliveries)
    env.office("amend", "T1", "--add-check", "test -f calc.py", "--", "a check only", check=0)
    (both,) = _q(env, deliveries)  # one delivery, which now names the changed checks too (#1784)
    assert "drop mul" in both["content"] and "the checks of T1 changed" in both["content"], dict(both)
    con, run = env.con(), _run(env)
    with db.transaction(con, run["id"]):  # a dedicated planner's revision reaches it the same way
        amend.contract_from_planner(con, run, None, {"contract": [], "acceptance": [], "cancelled": [],
                                                     "repairs": {"X1": ["T3"]}}, run["plan_version"])
    con.close()
    (told,) = _q(env, deliveries)
    assert told["id"] not in (first["id"], both["id"]) and "T3 changed its contract" in told["content"], dict(told)
    worker = {"OFFICE_RUN_ID": _run(env)["id"], "OFFICE_DISPATCH_ID": told["dispatch_id"], "OFFICE_TASK_ID": "X1",
              "OFFICE_ROLE": "executor"}
    env.office("ack", told["amendment_id"].split(":")[-1], cwd=wt, env=worker, check=0)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD})
    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)  # it still holds mul.py
    env.git("rm", "-q", "mul.py", cwd=wt)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD + "# kept\n"})  # refused as outside scope before
    (held,) = _q(env, "SELECT r.tree_sha FROM tasks t JOIN revisions r ON r.id=t.current_revision_id WHERE t.id='X1'")
    assert "mul.py" not in env.git("ls-tree", "--name-only", held["tree_sha"]).split()
    _end(env, "X1")

    assert "office rerun T3" in _status(env)["next"], _status(env)["next"]
    env.office("rerun", "T3", "--fresh", check=0)
    if _status(env)["tasks"]["X1"] != "accepted":  # its submitted revision predates the redone member
        assert "office rerun X1" in _status(env)["next"], _status(env)["next"]
        env.office("rerun", "X1", "--fresh", env=EXTERNAL, check=0)
        _merge(env, _commit_of(env, "T3"))
        _by_hand(env, "X1", {"calc.py": REPAIRED_ADD + "# done\n"})
    assert _status(env)["tasks"]["X1"] == "accepted", _status(env)
    _lands_without(env, "mul.py", {"sub.py": GOOD_SUB + "# without mul\n"})


def test_a_relaunched_repair_takes_removed_work_out_before_its_executor_starts(env):
    """With the carry off: a lane repair judges removed work by itself."""
    _lane(env, [_reply(F1), OK, OK], FIX, extra=("--set", "review.rebase_carry=false"))
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    wt = Path(_dispatches(env, "X1")[0]["worktree"])
    _amend_plan(env, _chain("T1", "T2"), "drop sub")
    env.office("revoke", "X1", check=0)
    assert (wt / "sub.py").exists()

    env.office("dispatch", "X1", env=EXTERNAL, check=0)

    assert len(_dispatches(env, "X1")) == 2 and not (wt / "sub.py").exists(), _brief(env, "X1")
    assert "REMOVED WORK" in _brief(env, "X1")


def test_removing_a_member_after_the_repair_resolved_a_moved_base_still_finishes(env, monkeypatch):
    bare, new_base = _conflicting_move(env, monkeypatch, "true")
    env.script(executor=[{"write": {"calc.py": "def add(a, b):\n    return sum((b, a))\n# kept\n"}, "submit": True}],
               convergence_reviewer=[OK, OK, OK, OK])
    env.office("land", "--rebase", check=0)
    _resolve(env, new_base)
    _end(env, "X1")

    _drop(env, "T3")

    assert _status(env)["tasks"]["X1"] == "changes_required", _status(env)
    assert not _events(env, "task.removal_unchecked")
    env.office("rerun", "X1", "--fresh", check=0)
    assert _status(env)["tasks"]["X1"] == "accepted", _status(env)
    assert "sum((b, a))" in _at(env, "X1", "calc.py")
    _lands_without(env, "sub.py", {})


def test_a_finding_in_two_merged_lanes_goes_to_the_repair_that_covers_its_owner(env):
    from office import db, lane_repair, state

    _lane(env, [_reply(F1)], FIX, plan=_chain(*MEMBERS, alone=("T4",)))
    env.script(executor=[{"write": {"neg.py": GOOD_NEG}, "submit": True}], convergence_reviewer=[OK])
    env.office("dispatch", "T4", check=0)
    con, run = env.con(), _run(env)
    with db.transaction(con, run["id"]):
        # A second repaired lane, merged into the first by giving T4 a dependency on it.
        state.update_task(con, run["id"], "T4", depends=["T3"])
        state.update_task(con, run["id"], "X1", depends=["T1", "T2"])
        con.execute("INSERT INTO tasks(run_id, id, title, role, scope_json, depends_json, interfaces_json, "
                    "accept_json, checks_json, status, introduced_plan_version, contract_version, acceptance_version, "
                    "created_at, updated_at) SELECT run_id, 'X2', title, role, scope_json, depends_json, "
                    "interfaces_json, accept_json, checks_json, 'planned', introduced_plan_version, contract_version, "
                    "acceptance_version, created_at, updated_at FROM tasks WHERE id='X1'")
        state.update_task(con, run["id"], "X2", depends=["T3", "T4"],
                          descriptor={**state.get_task(con, run["id"], "X1")["descriptor"],
                                      lane_repair.MARKER: {"lane": "L-T3"}})
    from office import convergence
    with db.transaction(con, run["id"]):
        routed = convergence.route_repairs(con, run, {"id": "L-T1", "shared": False},
                                           [{"task_id": "T4", "code": "F9", "location": "neg.py:1", "summary": "x"}])
    con.close()
    assert routed == ["X2"], routed


# ------------------------------------------------------------------ an amendment while the repair runs

def test_amending_a_member_while_the_repair_runs_tells_it_and_holds_the_member(env):
    # X1 is driven by hand: it takes no script step. The second amendment is A2.
    _lane(env, [_reply(F1), OK, OK], {"ack": "A2", "write": {"mul.py": ZERO_MUL}, "submit": True})
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    did = _dispatches(env, "X1")[0]["id"]

    env.office("amend", "T2", "--add-check", "test -f mul.py", "--", "a check only", check=0)
    (checks,) = _q(env, "SELECT * FROM deliveries WHERE task_id='X1'")  # its checks changed with the member's (#1784)
    assert checks["dispatch_id"] == did and checks["status"] == "queued", dict(checks)
    assert "the checks of T2 changed" in checks["content"], checks["content"]
    assert _task(env, "X1")["status"] == "running" and "test -f mul.py" in _task(env, "X1")["checks"]

    env.office("amend", "T2", "--add-accept", "mul handles zero", "--", "zero", check=0)

    assert len(_dispatches(env, "T2")) == 1 and _task(env, "T2")["status"] == "changes_required"
    assert "X1" in _task(env, "T2")["pause_reason"]
    (told,) = _q(env, "SELECT * FROM deliveries WHERE task_id='X1' AND status='queued'")
    assert told["dispatch_id"] == did and "T2" in told["content"] and "mul handles zero" in _task(env, "X1")["accept"]
    assert _status(env)["next"] and "office rerun T2" not in _status(env)["next"], _status(env)["next"]
    worker = {"OFFICE_RUN_ID": _run(env)["id"], "OFFICE_DISPATCH_ID": did, "OFFICE_TASK_ID": "X1",
              "OFFICE_ROLE": "executor"}
    env.office("ack", told["amendment_id"].split(":")[-1], cwd=Path(_dispatches(env, "X1")[0]["worktree"]),
               env=worker, check=0)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD})
    _end(env, "X1")
    assert "office rerun T2" in _status(env)["next"], _status(env)["next"]
    env.office("rerun", "T2", "--fresh", check=0)
    # The repair submitted before the member was redone: one rerun merges the redone member into its own commits.
    assert "office rerun X1" in _status(env)["next"], _status(env)["next"]
    env.office("rerun", "X1", "--fresh", env=EXTERNAL, check=0)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD + "# kept\n"})
    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)
    assert _at(env, "X1", "calc.py") == REPAIRED_ADD + "# kept\n" and _at(env, "X1", "mul.py") == ZERO_MUL
    _converged(env)


# ------------------------------------------------------------------ a moved default branch

def test_a_moved_base_carries_a_repaired_lanes_approval_and_the_comment_says_so(env, monkeypatch):
    bare = _landable(env, monkeypatch)
    approved = _scope(env, "L-T1")["commit"]
    new_base = _move_main(env, bare, {"NOTES.md": "unrelated\n"})

    code, out = env.office("land", "--rebase")

    assert code == 0, out
    record = _s_rebase(env)["carry"]
    assert record["new_base"] == new_base and _s_rebase(env)["status"] == "approved", _s_rebase(env)
    code, out = env.office(*MERGE)
    assert code == 0, out
    (comment,) = [c for c in _prs(env)["X1"]["comments"] if c.startswith("REVIEW: APPROVED head ")]
    for part in (f"approved commit {approved}", f"new base {new_base}", f"patch identity {record['identity']}"):
        assert part in comment, comment


def _landable(env, monkeypatch, **kw) -> Path:
    """The repaired, approved stack with its PRs on a bare origin."""
    _repaired(env, github_env=monkeypatch, **kw)
    return env.tmp / "origin.git"


def _conflicting_move(env, monkeypatch, carry: str) -> tuple[Path, str]:
    bare = _landable(env, monkeypatch, extra=("--set", f"review.rebase_carry={carry}"))
    return bare, _move_main(env, bare, {"calc.py": "def add(a, b):\n    return sum((a, b))\n"})


def _resolve(env, new_base: str) -> None:
    """The repair's executor, by hand: merge the moved base and resolve calc.py."""
    env.office("rerun", "X1", "--fresh", env=EXTERNAL, check=0)
    env.git("fetch", "-q", "origin", "main", cwd=Path(_dispatches(env, "X1")[-1]["worktree"]))
    _merge(env, new_base)
    _by_hand(env, "X1", {"calc.py": "def add(a, b):\n    return sum((b, a))\n"})


@pytest.mark.parametrize("carry", ["true", "false"], ids=["carry", "no-carry"])
def test_a_conflicting_move_reopens_only_the_repair(env, monkeypatch, carry):
    bare, new_base = _conflicting_move(env, monkeypatch, carry)
    members = {t: _task(env, t)["accepted_revision_id"] for t in MEMBERS}
    env.script(convergence_reviewer=[OK, OK, OK])

    code, out = env.office("land", "--rebase")

    assert code == 0 and "X1 is reopened" in out, out
    assert _status(env)["tasks"] == {**dict.fromkeys(MEMBERS, "accepted"), "X1": "changes_required"}
    assert "office rerun X1" in _status(env)["next"]
    _resolve(env, new_base)
    assert {t: _task(env, t)["accepted_revision_id"] for t in MEMBERS} == members
    s_rebase = _s_rebase(env)
    assert s_rebase["status"] == "approved", (s_rebase, _status(env))
    assert bool(s_rebase.get("difference")) == (carry == "true"), s_rebase
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert "sum((b, a))" in env.git("--git-dir", str(bare), "show", "main:calc.py")


def test_without_the_carry_a_members_conflict_still_refuses_and_the_repairs_reopens_it(env, monkeypatch):
    github(env, monkeypatch)
    _lane(env, [_reply(F1), OK, OK, OK], FIX, plan=_chain(*MEMBERS, alone=("T4",)),
          extra=("--set", "review.rebase_carry=false"))
    env.script(executor=[{"write": {"neg.py": GOOD_NEG}, "submit": True},
                         {"write": {"calc.py": REPAIRED_ADD}, "submit": True}], convergence_reviewer=[OK, OK, OK, OK])
    env.office("dispatch", "T4", check=0)
    env.office("dispatch", "X1", check=0)
    bare = env.tmp / "origin.git"
    _move_main(env, bare, {"neg.py": "def neg(a):\n    return 0 - a\n"})  # only T4 conflicts: it has no repair

    code, out = env.office("land", "--rebase")

    assert code == 4 and "rebase-conflict" in out and "compose by hand" in out, out
    assert set(_status(env)["tasks"].values()) == {"accepted"}, _status(env)
    _move_main(env, bare, {"neg.py": GOOD_NEG, "calc.py": "def add(a, b):\n    return sum((a, b))\n"})
    env.office("land", "--rebase", check=0)
    assert _status(env)["tasks"] == {**dict.fromkeys([*MEMBERS, "T4"], "accepted"), "X1": "changes_required"}


def test_a_full_s_rebase_finding_on_a_moved_base_goes_to_the_repair(env, monkeypatch):
    bare = _landable(env, monkeypatch, extra=("--set", "review.rebase_carry=false"))
    new_base = _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    env.script(executor=[{"write": {"calc.py": REPAIRED_ADD + "# moved\n"}, "submit": True}],
               convergence_reviewer=[_reply(F1), OK, OK])

    env.office("land", "--rebase", check=0)

    assert _status(env)["tasks"] == {**dict.fromkeys(MEMBERS, "accepted"), "X1": "changes_required"}, _status(env)
    env.office("rerun", "X1", "--fresh", check=0)
    assert _s_rebase(env)["status"] == "approved", (_s_rebase(env), _status(env))
    env.git("merge-base", "--is-ancestor", new_base, _commit_of(env, "X1"))
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert env.git("--git-dir", str(bare), "show", "main:calc.py").endswith("# moved\n")


def test_a_lane_pr_head_from_update_branch_merges_after_the_proof(env, monkeypatch):
    bare = _landable(env, monkeypatch)
    calls = _behind_once(env, bare, monkeypatch, lambda: _move_main(env, bare, {"NOTES.md": "unrelated\n"}))
    code, out = env.office(*MERGE)
    assert code == 0, out
    lane = _prs(env)["X1"]
    assert lane["merged_head"] == calls[1]
    assert any(c.startswith(f"REVIEW: APPROVED head {calls[1]}") and "identical patch" in c for c in lane["comments"])


def test_a_member_merged_by_hand_counts_as_landed_in_the_update_branch_proof(env, monkeypatch):
    bare = _landable(env, monkeypatch, fix={"write": {"sub.py": REPAIRED_SUB}, "submit": True})
    _hand_merge(env, "T1")
    calls = _behind_once(env, bare, monkeypatch, lambda: _move_main(env, bare, {"NOTES.md": "unrelated\n"}))
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert _prs(env)["X1"]["merged_head"] == calls[1]
    assert env.git("--git-dir", str(bare), "diff", "--name-only", _revision(env, "X1")["tree_sha"],
                   "main^{tree}").split() == ["NOTES.md"]


def test_a_hand_merged_member_on_a_moved_base_refuses_until_the_move_is_reviewed(env, monkeypatch):
    bare = _landable(env, monkeypatch, fix={"write": {"sub.py": REPAIRED_SUB}, "submit": True})
    _hand_merge(env, "T1")
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    before = env.git("--git-dir", str(bare), "rev-parse", "main")

    code, out = env.office(*MERGE)

    assert code == 4 and "lane-pr-tree" in out and "next:" in out, out
    assert _merges(env) == [["pr", "merge", "1", "--merge"]] and env.git("--git-dir", str(bare), "rev-parse",
                                                                         "main") == before
    env.script(convergence_reviewer=[OK])
    env.office("land", "--rebase", check=0)
    code, out = env.office(*MERGE)
    assert code == 0, out
    assert env.git("--git-dir", str(bare), "diff", "--name-only", _revision(env, "X1")["tree_sha"],
                   "main^{tree}").split() == ["NOTES.md"]


# ------------------------------------------------------------------ a stopped process

def test_a_stop_after_the_plan_sync_resumes_with_the_work_queued(env):
    _repaired(env, _redo("mul.py", ZERO_MUL))
    env.office("amend", "T2", "--add-accept", "mul handles zero", "--", "zero", env={"OFFICE_JOBS": "manual"},
               check=0)
    assert _q(env, "SELECT 1 FROM outbox WHERE status='queued'")

    env.office("resume", check=0)

    assert _status(env)["tasks"] == dict.fromkeys([*MEMBERS, "X1"], "accepted"), _status(env)
    assert _at(env, "X1", "mul.py") == ZERO_MUL
    _converged(env)


def test_a_stop_after_the_repair_is_reopened_leaves_a_command_that_finishes_it(env, monkeypatch):
    manual = {"OFFICE_JOBS": "manual"}
    _repaired(env, {"write": {"calc.py": REPAIRED_ADD + "# kept\n"}, "submit": True}, github_env=monkeypatch)
    env.write_plan(_chain("T1", "T2"))
    env.office("amend", "plan", "--contract", "--", "drop sub", env=manual, check=0)
    # The plan is synced and nothing has run yet: the removed-work check is still queued.
    assert _task(env, "X1")["status"] == "accepted" and _task(env, "T3")["status"] == "cancelled"
    assert _q(env, "SELECT 1 FROM outbox WHERE status='queued'")
    env.office("resume", check=0)
    assert _status(env)["tasks"]["X1"] == "changes_required" and "office rerun X1" in _status(env)["next"]

    env.office("rerun", "X1", "--fresh", env=manual, check=0)  # reopened and its launch queued
    env.office("resume", check=0)

    _lands_without(env, "sub.py", {"calc.py": REPAIRED_ADD + "# kept\n"})


# ------------------------------------------------------------------ a freed file another task takes first

def _held_repair(env) -> None:
    """X1 accepted with its session still live. The plan then drops sub.py's task and gives the file to T4, which takes
    its lease before the removed-work check runs."""
    _lane(env, [_reply(F1), OK, OK])
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD})
    assert _status(env)["tasks"]["X1"] == "accepted", _status(env)
    env.write_plan(_chain("T1", "T2") + _task_block("T4", "sub.py", "import calc", "none"))
    env.office("amend", "plan", "--contract", "--", "sub.py moves to T4", env={"OFFICE_JOBS": "manual"}, check=0)
    env.office("dispatch", "T4", env=EXTERNAL, check=0)
    assert not _q(env, "SELECT 1 FROM outbox WHERE kind='notify_worker' AND dedup_key LIKE 'notify:removed:X1:%'")


def _leased(env, tid: str) -> list[list[str]]:
    rows = _q(env, "SELECT scope FROM leases WHERE task_id=? AND released_at IS NULL AND revoked_at IS NULL", (tid,))
    return [json.loads(row["scope"]) for row in rows]


def _told_to_take_out(env) -> list[dict]:
    return _q(env, "SELECT 1 FROM outbox WHERE kind='notify_worker' AND dedup_key LIKE 'notify:removed:X1:%'")


def test_a_repair_does_not_widen_over_a_file_another_live_task_holds(env):
    _held_repair(env)

    status = env.office("status")[1]

    assert _task(env, "X1")["scope"] == ["calc.py", "mul.py"] and not _told_to_take_out(env), status
    assert _leased(env, "X1") == [["calc.py", "mul.py"]] and _leased(env, "T4") == [["sub.py"]]
    assert "removed work waits: X1" in status and "T4's live lease on sub.py" in status, status
    assert "office revoke T4" in _status(env)["next"], _status(env)["next"]


def test_a_waiting_repair_goes_on_by_itself_when_the_other_task_is_revoked(env):
    _held_repair(env)
    wt = Path(_dispatches(env, "X1")[0]["worktree"])

    env.office("revoke", "T4", check=0)  # nothing else is run before the holder is dispatched again

    assert "sub.py" in _task(env, "X1")["scope"] and len(_told_to_take_out(env)) == 1, _status(env)
    assert ["calc.py", "mul.py", "sub.py"] in _leased(env, "X1") and not _landing(env)["removed_work"]["waiting"]
    code, out = env.office("dispatch", "T4", env=EXTERNAL)
    assert code != 0 and "X1" in out, out
    assert "removed work waits" not in env.office("status")[1]
    worker = {"OFFICE_RUN_ID": _run(env)["id"], "OFFICE_DISPATCH_ID": _dispatches(env, "X1")[0]["id"],
              "OFFICE_TASK_ID": "X1", "OFFICE_ROLE": "executor"}
    for told in _q(env, "SELECT * FROM deliveries WHERE task_id='X1' AND status IN ('queued','delivered')"):
        env.office("ack", told["amendment_id"].split(":")[-1], cwd=wt, env=worker, check=0)
    env.git("rm", "-q", "sub.py", cwd=wt)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD + "# kept\n"})
    assert _status(env)["tasks"]["X1"] == "accepted", _status(env)
    assert _at(env, "X1", "sub.py") is None and _at(env, "X1", "calc.py") == REPAIRED_ADD + "# kept\n"


@pytest.mark.parametrize("asks", [("status",), ("wait", "--timeout", "1")], ids=["status", "wait"])
def test_a_waiting_repair_goes_on_when_the_other_session_ends_on_its_own(env, monkeypatch, asks):
    from office import guide

    _held_repair(env)
    con, run = env.con(), _run(env)
    with db.transaction(con, run["id"]):  # its session ends on a blocker: no revoke and no acceptance says so
        state.update_task(con, run["id"], "T4", status="blocked", pause_reason="stopped")
    con.close()
    _end(env, "T4")
    assert not _told_to_take_out(env)
    told_before_status, render = [], guide.status
    monkeypatch.setattr(guide, "status", lambda *a, **k: (told_before_status.append(len(_told_to_take_out(env))),
                                                          render(*a, **k))[1])
    env.office(*asks)

    assert "sub.py" in _task(env, "X1")["scope"] and len(_told_to_take_out(env)) == 1, _status(env)
    assert asks[0] != "wait" or told_before_status[0] == 1  # told while waiting, not only once the wait returns


def test_the_other_tasks_acceptance_tells_the_waiting_repair(env):
    _held_repair(env)

    _by_hand(env, "T4", {"sub.py": GOOD_SUB + "# mine\n"})

    assert _task(env, "T4")["status"] == "accepted", _status(env)
    assert len(_told_to_take_out(env)) == 1 and "sub.py" in _task(env, "X1")["scope"]


def test_a_wait_ends_without_a_word_when_the_plan_brings_the_work_back(env):
    _held_repair(env)
    env.write_plan(_chain("T1", "T2", "T3") + _task_block("T4", *FILES["T4"], "none"))  # its live executor keeps a task
    env.office("amend", "plan", "--contract", "--", "sub is back", check=0)

    status = env.office("status")[1]

    assert not _told_to_take_out(env) and "removed work waits" not in status, status


# ------------------------------------------------------------------ printed next steps

STEP = re.compile(r"edit the T1, T2, T3 task entries that change in (\S+PLAN\.md), then office "
                  r"(amend plan --contract -- (?:'[^']*'|\"[^\"]*\"))")


def _follow(env, text: str, old: str, new: str) -> None:
    """Do what the next step in `text` says under inline planning: edit PLAN.md (`old` to `new`), then run its command."""
    found = STEP.search(text)
    assert found, text
    draft = Path(found[1]) if Path(found[1]).is_absolute() else env.repo / found[1]
    plan = draft.read_text()
    assert old in plan, plan
    draft.write_text(plan.replace(old, new))
    code, out = env.office(*[re.sub(r"<\w+>", "the change", arg) for arg in shlex.split(found[2])])
    assert code == 0, out


SEPARATE = pytest.mark.parametrize("separate", [False, True], ids=["inline", "separate-planner"])


def _planner(monkeypatch, separate: bool) -> None:
    """With `separate`, a planner of its own revises the plan, so no next step asks for a PLAN.md edit."""
    if separate:
        monkeypatch.setattr(guide, "_planner_revises", lambda *a: True)


def _names_no_blocking_form(text: str) -> None:
    """Neither the repair, which Office refuses, nor its members without --contract, which only blocks them."""
    assert "office amend X1" not in text, text
    assert not re.search(r"amend T1,T2,T3(?! --contract)", text), text


def _refused_step(env, tid: str) -> str:
    """The next step recorded for a refused submit of `tid`."""
    con, run = env.con(), _run(env)
    with db.transaction(con, run["id"]):
        submit.signal_refused(con, run, _dispatches(env, tid)[-1], "merge-conflict: calc.py")
    con.close()
    return _signal_step(env, f"office rerun {tid} --resume|--fresh")


def _no_findings_step(env, tid: str) -> str:
    """The next step recorded for preflight's "findings:" stop of `tid`."""
    con, run = env.con(), _run(env)
    preflight._signal(con, run, tid, _dispatches(env, tid)[-1], "stop", ["findings: fix round with nothing to fix"])
    con.close()
    return _signal_step(env, f"office rerun {tid} --fresh")


def test_an_ordinary_amendment_of_the_members_blocks_them_and_never_reaches_the_repair(env):
    """Why no next step of a repair names that form (defect 229069)."""
    _lane(env, [_reply(F1)], FIX)
    _as_worker(env)

    env.office("amend", "T1,T2,T3", "--", "the readme too", check=0)

    tasks = _status(env)["tasks"]
    assert all(tasks[t] != "accepted" for t in MEMBERS), tasks
    assert not _q(env, "SELECT 1 FROM deliveries WHERE task_id='X1'")
    _end(env, "X1")
    code, out = env.office("rerun", "X1", "--fresh", env=EXTERNAL)
    assert code != 0 and "dependency-not-ready" in out, out


@SEPARATE
def test_the_amend_refusal_of_a_repair_names_a_step_amend_accepts(env, monkeypatch, separate):
    _lane(env, [_reply(F1)], FIX)
    _planner(monkeypatch, separate)

    code, refused = env.office("amend", "X1", "--", "the readme too")

    assert code == 4 and "lane-repair-amend" in refused, refused
    _names_no_blocking_form(refused)
    if separate:
        assert 'office amend T1,T2,T3 --contract -- "<delta>"' in refused, refused
        return
    _follow(env, refused, "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]


@SEPARATE
def test_the_refused_submit_signal_of_a_repair_names_a_step_amend_accepts(env, monkeypatch, separate):
    _lane(env, [_reply(F1)], FIX)
    _as_worker(env)
    _planner(monkeypatch, separate)

    step = _refused_step(env, "X1")

    _names_no_blocking_form(step)
    if separate:
        assert step.endswith('office revoke X1, or office amend T1,T2,T3 --contract -- "<change>"'), step
        return
    _follow(env, step, "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]


@SEPARATE
def test_the_no_findings_step_of_a_repair_is_revoke_and_rerun(env, monkeypatch, separate):
    _lane(env, [_reply(F1), _reply(F1)], FIX)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    _by_hand(env, "X1", {"calc.py": REPAIRED_ADD})  # the lane is rechecked, so the next session is a fix round
    _end(env, "X1")
    env.office("rerun", "X1", "--fresh", env=EXTERNAL, check=0)
    _planner(monkeypatch, separate)

    step = _no_findings_step(env, "X1")

    assert step == "office revoke X1 then office rerun X1 --fresh once findings are recorded"
    env.office("revoke", "X1", check=0)
    env.office("rerun", "X1", "--fresh", env=EXTERNAL, check=0)
    _, stopped, again = _dispatches(env, "X1")
    assert again["predecessor_dispatch_id"] == stopped["id"], again


@pytest.mark.parametrize("mode", ["task", "lane"])
def test_an_ordinary_tasks_next_steps_keep_their_text(env, mode):
    env.trust()
    start_inline(env, plan=_plan(), extra=("--set", f"review.repair_mode={mode}"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    d = _dispatches(env, "T1")[0]

    assert _refused_step(env, "T1") == ('office status; then office rerun T1 --resume|--fresh, office revoke T1, '
                                        'or office amend T1 -- "<change>"')
    assert _no_findings_step(env, "T1") == ('office amend T1 -- "<what to fix>" (delivered to the session), or office '
                                            'revoke T1 then office rerun T1 --fresh once findings are recorded')
    _by_hand(env, "T1", {"README.md": "read me\n"}, check=4)
    con, run = env.con(), _run(env)
    with db.transaction(con, run["id"]):
        state.update_task(con, run["id"], "T1", status="running", pause_reason=None)
        office_dispatch.after_worker_exit(con, run, d["id"])
    con.close()
    (blocked,) = [e["summary"] for e in _events(env, "task.blocked") if "or the brief" in e["summary"]]
    assert blocked.endswith("amend the scope (office amend T1 -- ...) or the brief; work is preserved in its worktree")


def _as_worker(env) -> tuple[Path, dict]:
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    d = _dispatches(env, "X1")[0]
    return Path(d["worktree"]), {"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"], "OFFICE_TASK_ID": "X1",
                                 "OFFICE_ROLE": "executor"}


def test_the_scope_request_and_its_answer_name_commands_amend_accepts(env):
    _lane(env, [_reply(F1)], FIX)
    wt, worker = _as_worker(env)
    env.office("raise", "--kind", "scope-request", "--path", "README.md", "--", "the readme too", cwd=wt, env=worker,
               check=0)
    refused = env.office("amend", "X1", "--", "the readme too")[1]
    assert "office amend plan --contract" in refused and "office amend T1,T2,T3" not in refused, refused
    status = env.office("status")[1]
    assert "office amend X1" not in status, status
    code, answered = env.office("answer", "X1", "--", "wait for the amendment")
    assert code == 0 and "office amend X1" not in answered, answered

    _follow(env, status, "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]
    _follow(env, answered, "scope: mul.py\n", "scope: mul.py, NOTES.md\n")
    assert "NOTES.md" in _task(env, "X1")["scope"]


def test_an_oversized_repair_names_its_members_in_the_amend_command(env, monkeypatch):
    from office import guide, oversize

    _lane(env, [_reply(F1)], FIX)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    con = env.con()
    con.execute("UPDATE dispatches SET started_at='2000-01-01T00:00:00+00:00' WHERE task_id='X1'")
    con.commit()
    run = _run(env)
    lines, nxt = oversize.lines(con, run, [_task(env, "X1")])
    with monkeypatch.context() as dedicated:  # a separate planner revises the plan: nothing to edit by hand
        dedicated.setattr(guide, "_planner_revises", lambda *a: True)
        _, planned = oversize.lines(con, run, [_task(env, "X1")])
    con.close()
    assert lines and "office rerun X1 --fresh" in nxt, (lines, nxt)
    assert 'split (office amend T1,T2,T3 --contract -- "<summary>"), resize' in planned, planned

    _follow(env, nxt, "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]


@SEPARATE
def test_the_blocker_of_a_repair_that_ended_on_a_refused_submit_names_a_step_amend_accepts(env, monkeypatch, separate):
    _lane(env, [_reply(F1)], FIX)
    _planner(monkeypatch, separate)
    wt, worker = _as_worker(env)
    _by_hand(env, "X1", {"README.md": "read me\n"}, check=4)
    con, run = env.con(), _run(env)
    with db.transaction(con, run["id"]):
        state.update_task(con, run["id"], "X1", status="running", pause_reason=None)  # a refusal that did not block
        office_dispatch.after_worker_exit(con, run, worker["OFFICE_DISPATCH_ID"])
    con.close()
    (blocked,) = [e["summary"] for e in _events(env, "task.blocked") if "or the brief" in e["summary"]]

    _names_no_blocking_form(blocked)
    if separate:  # its planner revises the plan: nothing to edit by hand
        assert 'amend the scope (office amend T1,T2,T3 --contract -- "<delta>") or the brief' in blocked, blocked
        return
    _follow(env, blocked, "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]


@SEPARATE
def test_a_repair_whose_checks_reach_the_cap_names_a_step_amend_accepts(env, monkeypatch, separate):
    from office import contract

    _lane(env, [_reply(F1)], FIX)
    _planner(monkeypatch, separate)
    env.office("dispatch", "X1", env=EXTERNAL, check=0)
    for i in range(contract.MAX_ROUNDS):
        _by_hand(env, "X1", {"calc.py": f"def add(a, b):\n    return {i}\n"})
    reason = _task(env, "X1")["pause_reason"]
    assert "checks still failing" in reason, reason

    _names_no_blocking_form(reason)
    if separate:
        assert 'amend its contract (office amend T1,T2,T3 --contract -- "<delta>")' in reason, reason
        return
    _follow(env, reason, "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]


def _signal_step(env, needle: str) -> str:
    """The recorded next step that holds `needle`, as `office wait` would print it."""
    rows = _q(env, "SELECT payload_json FROM events WHERE payload_json LIKE ?", (f"%{needle}%",))
    assert rows, needle
    return next(v for v in json.loads(rows[-1]["payload_json"]).values() if isinstance(v, str) and needle in v)


def test_the_request_scope_step_of_a_repair_is_accepted(env):
    _lane(env, [_reply(F1)], FIX)
    wt, worker = _as_worker(env)

    out = env.office("submit", "--request-scope", "README.md", "--", "the readme too", cwd=wt, env=worker, check=0)[1]

    _follow(env, out, "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]


def test_the_outside_scope_refusal_of_a_repair_names_a_step_amend_accepts(env):
    _lane(env, [_reply(F1)], FIX)
    _as_worker(env)

    _by_hand(env, "X1", {"README.md": "read me\n"}, check=4)

    (blocked,) = [e["summary"] for e in _events(env, "task.blocked") if "submit refused" in e["summary"]]
    assert "edit the T1, T2, T3 task entries" in blocked and "office amend plan --contract -- ..." in blocked, blocked
    _follow(env, _signal_step(env, "add the file to SCOPE"), "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]


def test_the_contract_conflict_step_of_a_repair_is_accepted(env):
    from office import briefs

    _lane(env, [_reply(F1)], FIX)
    wt, worker = _as_worker(env)
    (wt / "calc.py").write_text(REPAIRED_ADD)
    env.git("add", "calc.py", cwd=wt)
    env.git("-c", "user.email=a@b", "-c", "user.name=w", "commit", "-qm", "repair", cwd=wt)
    head = env.git("rev-parse", "HEAD", cwd=wt).strip()
    lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
    (wt / briefs.LEDGER_FILE).write_text(f"COMMIT {head}\nROUND 1\n{lenses}"
                                         "FINDING high edge-cases calc.py:1 | cannot keep it | contract-conflict accept=1\n")

    code, out = env.office("preflight", cwd=wt, env=worker)

    assert code != 0 and "contract-conflict" in out, out
    _follow(env, _signal_step(env, "ACCEPT line"), "scope: calc.py\n", "scope: calc.py, README.md\n")
    assert "README.md" in _task(env, "X1")["scope"]


# ------------------------------------------------------------------ a wait and a start commit that do not go on

def test_a_waiting_repair_whose_session_is_revoked_is_told_nothing(env):
    _held_repair(env)

    env.office("revoke", "X1", check=0)
    env.office("revoke", "T4", check=0)

    assert not _told_to_take_out(env) and "sub.py" not in _task(env, "X1")["scope"], _status(env)
    assert "removed work waits" not in env.office("status")[1]


def test_a_start_commit_an_untracked_file_is_in_the_way_of_is_not_a_conflict(env):
    who = ("-c", "user.email=a@b", "-c", "user.name=w")
    base = env.git("rev-parse", "HEAD").strip()
    env.git("checkout", "-qb", "start")
    (env.repo / "extra.py").write_text("theirs\n")
    env.git("add", "extra.py")
    env.git(*who, "commit", "-qm", "start commit")
    start = env.git("rev-parse", "HEAD").strip()
    env.git("checkout", "-q", "--detach", base)
    (env.repo / "extra.py").write_text("mine\n")

    with pytest.raises(state.Refused) as refused:
        lane_repair.advance(env.repo, "X1", start)

    assert refused.value.category == "repair-start-blocked", refused.value
    assert (env.repo / "extra.py").read_text() == "mine\n" and env.git("rev-parse", "HEAD").strip() == base


def test_a_rerun_refuses_a_start_commit_that_is_blocked(env, monkeypatch):
    _lane(env, [_reply(F1), _reply(F1)], FIX)
    env.office("dispatch", "X1", check=0)

    def blocked(*args):
        raise state.Refused("repair-start-blocked", "a file is in the way")

    monkeypatch.setattr(lane_repair, "advance", blocked)
    code, out = env.office("rerun", "X1", "--fresh", env=EXTERNAL)

    assert code == 4 and "repair-start-blocked" in out and len(_dispatches(env, "X1")) == 1, out


# ------------------------------------------------------------------ an acceptance replaced after the finding (#1799)

NEW_RULE = "calc.add keeps its argument order in the source; the sum need not be written to commute"


def test_1799_a_finding_raised_before_the_acceptance_changed_is_marked_and_stays_open(env):
    from office import convergence, lane_repair, state
    _repaired_open(env)
    before = [a for a in _task(env, "X1")["accept"] if "F1" in a]
    assert before and "changed since" not in before[0], before

    env.office("amend", "T1", "--add-accept", NEW_RULE, "--", "replaces the older rule", env=EXTERNAL, check=0)

    con = env.con()
    run = state.get_run(con, _run(env)["id"])
    repair = state.get_task(con, run["id"], "X1")
    (marked,) = [a for a in repair["accept"] if "F1" in a]
    assert marked.startswith(before[0]) and "the acceptance of T1 changed since" in marked, marked
    assert "the current acceptance is the rule" in marked and NEW_RULE in repair["accept"], repair["accept"]
    # Nothing is dropped: the finding is open, still the repair's work, and the reviewer has to answer it.
    assert _q(env, "SELECT state FROM findings WHERE code='F1' AND scope='L-T1'")[-1]["state"] == "open"
    assert [f["code"] for f in lane_repair.work_findings(con, run, repair)] == ["F1"]
    (carried,) = convergence._carried(con, run, "L-T1", "convergence_review")
    assert carried["code"] == "F1" and "the acceptance of T1 changed since" in carried["note"], carried
    # The review's start decides, not when its result arrived: one that reports after the amendment read the old rule.
    (row,) = lane_repair.work_findings(con, run, repair)
    assert lane_repair.replaced_note(con, run, {**row, "created_at": "2999-01-01T00:00:00+00:00"})
    # A reviewer sees the finding as work and only the members' criteria as rules.
    tasks = [state.get_task(con, run["id"], tid) for tid in (*MEMBERS, "X1")]
    lines = lane_repair.accept_lines(repair, tasks)
    assert f"repairs an earlier finding (work to do, not an acceptance rule): {marked}" in lines
    assert f"accept: {NEW_RULE}" in lines and f"accept: {marked}" not in lines
    brief = briefs.convergence_review_brief(run, {"id": "L-T1"}, tasks, {"id": "L1", "commit_sha": "c" * 40}, "", "PASS",
                                            [carried], "/checkout", 3)
    assert f"  accept: {NEW_RULE}" in brief and "accept: L-T1 F1" not in brief, brief
    assert brief.count("the acceptance of T1 changed since") == 2, "the work item and the open finding both say so"
    # An amendment of another member leaves the finding as it was.
    env.office("amend", "T3", "--add-accept", "sub.py has a docstring", "--", "docs", env=EXTERNAL, check=0)
    assert [a for a in _task(env, "X1")["accept"] if "F1" in a] == [marked]
