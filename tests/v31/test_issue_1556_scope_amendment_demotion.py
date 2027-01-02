"""#1556: a scope-only contract amendment on a leaf task must not demote unrelated accepted tasks, and
`office revoke` restores a task that only an amendment delivery demoted.

Run ca03a333: `office amend T10 --contract` widened T10's scope. The tasks built on T10 were reopened with
"A26 ack by <ended executor>", and `office revoke` left them changes_required ("amended by A26") because every
contract-class delivery was counted as owed work, although their own plan entries had not changed.
"""
from __future__ import annotations

import pytest

from conftest import GOOD_ADD, GOOD_MUL, PLAN_TWO, approved_run, task_row

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}
GOOD_SUB = "def sub(a, b):\n    return a - b\n"
T3 = """
### T3: Implement sub
scope: sub.py
depends: T1
checks: python3 -c "import sub; assert sub.sub(3, 2) == 1"
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
accept:
- sub.sub(3, 2) == 1
visual: none
"""
PLAN = PLAN_TWO.rstrip("\n") + "\n" + T3
WIDER = PLAN.replace("scope: calc.py", "scope: calc.py, extra.py")
PROVIDER = PLAN.replace("scope: calc.py\n", "scope: calc.py\ninterfaces: provides add\n")
PROVIDER_CHANGED = PROVIDER.replace("provides add", "provides add, add3")
OVERLAPPING = PLAN.replace("scope: calc.py", "scope: calc.py, sub.py")
SHARES_MUL = PLAN.replace("scope: calc.py", "scope: calc.py, mul.py")
DOWNSTREAM = PLAN.replace("scope: sub.py", "scope: sub.py, calc.py").replace(
    "- sub.sub(3, 2) == 1\n", "- sub.sub(3, 2) == 1\n- sub.sub(2, 3) == -1\n")
CHAIN = PROVIDER + """
### T4: Implement neg
scope: neg.py
depends: T3
checks: python3 -c "import neg; assert neg.neg(3) == -3"
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
accept:
- neg.neg(3) == -3
visual: none
"""


def _accepted(env, plan, tids=("T1", "T2", "T3")):
    approved_run(env, plan=plan,
                 executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}, {"write": {"mul.py": GOOD_MUL}, "submit": True},
                           {"write": {"sub.py": GOOD_SUB}, "submit": True},
                           {"write": {"neg.py": "def neg(a):\n    return -a\n"}, "submit": True}][:len(tids)],
                 code_reviewer=[{"reply": "VERDICT: PASS"}] * len(tids))
    for tid in tids:
        env.office("dispatch", tid, check=0)
    assert {t: task_row(env, t)["status"] for t in tids} == dict.fromkeys(tids, "accepted")


def _amend(env, tid, plan, summary, number=1):
    env.write_plan(plan)
    code, out = env.office("amend", tid, "--contract", "--", summary, env=EXTERNAL)
    assert code == 0 and f"A{number} contract" in out, out


def _amend_t1(env, plan, summary):
    _amend(env, "T1", plan, summary)


def _amend_again(env, plan):
    _amend(env, "T1", plan, "widen T1 once more", number=2)


@pytest.fixture
def amended(env):
    """T1 (leaf scope widened), T2 (independent) and T3 (built on T1) accepted, then T1's scope widened."""
    _accepted(env, PLAN)
    _amend_t1(env, WIDER, "add extra.py to T1 scope")
    return env


def _deliveries(env, tid):
    return [r[0] for r in env.con().execute("SELECT status FROM deliveries WHERE task_id=?", (tid,))]


def test_a_scope_widening_leaves_the_unrelated_accepted_task_alone(amended):
    assert task_row(amended, "T2")["status"] == "accepted", task_row(amended, "T2")
    assert _deliveries(amended, "T2") == [], "an unrelated task was handed the amendment"


def test_a_dependant_of_the_widened_task_still_reopens(amended):
    row = task_row(amended, "T3")
    assert row["status"] == "changes_required" and "A1" in row["pause_reason"], row
    assert _deliveries(amended, "T3"), "the dependant keeps its delivery"


def test_revoke_restores_the_dependant_only_the_amendment_demoted(amended):
    code, out = amended.office("revoke", "T3", env=EXTERNAL)
    assert code == 0, out
    row = task_row(amended, "T3")
    assert row["status"] == "accepted" and not row["pause_reason"], row
    assert task_row(amended, "T2")["status"] == "accepted"


def test_revoke_does_not_restore_the_task_whose_own_scope_changed(amended):
    code, out = amended.office("revoke", "T1", env=EXTERNAL)
    assert code == 0, out
    row = task_row(amended, "T1")
    assert row["status"] == "changes_required" and "A1" in row["pause_reason"], row


def test_revoke_keeps_a_requirements_delta_owed_after_a_ripple_reopen(amended):
    """A requirements amendment does not bump the plan, so the own-entry check cannot clear it: the dependant the
    contract amendment reopened and the user then handed a requirements change still owes the executor work."""
    code, out = amended.office("amend", "requirements", "--quote", "also handle zero", "--", "non-goal: no float support",
                               env=EXTERNAL)
    assert code == 0, out
    classes = [r[0] for r in amended.con().execute("SELECT a.class FROM deliveries d JOIN amendments a "
                                                    "ON a.id=substr(d.run_id, 1, 8) || ':' || d.amendment_id "
                                                    "WHERE d.task_id='T3' ORDER BY d.target_version")]
    assert "requirements" in classes, (classes, out)
    code, out = amended.office("revoke", "T3", env=EXTERNAL)
    assert code == 0, out
    row = task_row(amended, "T3")
    assert row["status"] == "changes_required" and "A2" in row["pause_reason"], (row, out)
    assert "stays accepted" not in out and "office rerun T3 --resume to apply" in out, out


def _revoked_t3_owes_a1(env):
    code, out = env.office("revoke", "T3", env=EXTERNAL)
    assert code == 0, out
    row = task_row(env, "T3")
    assert row["status"] == "changes_required" and "A1" in row["pause_reason"], (row, out)
    assert "stays accepted" not in out and "no relaunch is needed" not in out, out


def test_revoke_keeps_a_consumer_owed_after_the_provider_interface_changed(env):
    """T3 builds on what T1 provides: the interface edit is work T3 may owe even though its own entry is unchanged."""
    _accepted(env, PROVIDER)
    _amend_t1(env, PROVIDER_CHANGED, "T1 also provides add3")
    assert task_row(env, "T3")["status"] == "changes_required"
    _revoked_t3_owes_a1(env)
    assert task_row(env, "T2")["status"] == "accepted"


def test_revoke_keeps_a_dependant_owed_when_the_added_scope_overlaps_its_scope(env):
    _accepted(env, PLAN)
    _amend_t1(env, OVERLAPPING, "T1 also takes sub.py")
    _revoked_t3_owes_a1(env)


def _stays_accepted(env, tid):
    row = task_row(env, tid)
    assert row["status"] == "accepted" and not row["pause_reason"], row
    assert _deliveries(env, tid) == [], f"{tid} was handed an amendment that owes it nothing"


def test_an_accepted_task_stays_accepted_when_a_task_built_on_it_gains_one_of_its_files(env):
    """Seen on 3.66.0: T3 builds on T1 and gains a file T1 owns, plus an acceptance line. T1 has nothing to do."""
    _accepted(env, PLAN)
    _amend(env, "T3", DOWNSTREAM, "T3 also edits calc.py")
    _stays_accepted(env, "T1")
    _stays_accepted(env, "T2")
    assert task_row(env, "T3")["status"] != "accepted", "the amended task itself owes the new line"


def test_an_accepted_task_with_no_edge_stays_accepted_when_the_added_paths_meet_its_scope(env):
    _accepted(env, PLAN)
    _amend_t1(env, SHARES_MUL, "T1 also takes mul.py")
    _stays_accepted(env, "T2")
    assert task_row(env, "T3")["status"] == "changes_required", "T3 builds on T1 and reopens as before"


def _demote(env, tid, amendment="A1", version=2, reason=None):
    """What an Office before 3.67.1 left: an overlap delivery and the demotion."""
    con = env.con()
    run_id, did = con.execute("SELECT run_id, current_dispatch_id FROM tasks WHERE id=?", (tid,)).fetchone()
    con.execute("INSERT INTO deliveries(id, run_id, amendment_id, task_id, dispatch_id, target_version, status, content, "
                "created_at) VALUES(?,?,?,?,?,?,'queued','x','2027-01-02T00:00:00+00:00')",
                (f"{run_id[:8]}:{amendment}:{tid}", run_id, amendment, tid, did, version))
    con.execute("UPDATE tasks SET status='changes_required', pause_reason=? WHERE id=?",
                (reason or f"amended by {amendment}; rerun after its dependency is accepted again", tid))
    con.commit()


@pytest.mark.parametrize("amended_task,plan,tid", [("T3", "DOWNSTREAM", "T1"), ("T1", "SHARES_MUL", "T2")])
def test_revoke_restores_a_task_an_older_office_demoted_through_an_overlap(env, amended_task, plan, tid):
    _accepted(env, PLAN)
    _amend(env, amended_task, globals()[plan], "widen")
    _demote(env, tid)
    code, out = env.office("revoke", tid, env=EXTERNAL)
    assert code == 0 and "stays accepted" in out, out
    row = task_row(env, tid)
    assert row["status"] == "accepted" and not row["pause_reason"], row


def test_an_unaccepted_task_is_still_told_that_the_added_paths_meet_its_scope(env):
    """T2 was accepted and then reopened for a finding: it is being worked on, so it learns who shares its file."""
    _accepted(env, PLAN)
    con = env.con()
    con.execute("UPDATE tasks SET status='changes_required', pause_reason='RECHECK' WHERE id='T2'")
    con.commit()
    _amend_t1(env, SHARES_MUL, "T1 also takes mul.py")
    assert _deliveries(env, "T2"), "the overlapping task was handed no delivery"
    code, out = env.office("revoke", "T2", env=EXTERNAL)
    assert code == 0, out
    assert task_row(env, "T2")["status"] == "paused", "the overlap does not clear work that was already owed"


def test_revoke_restores_a_dependant_that_two_amendments_in_a_row_demoted(amended):
    _amend_again(amended, WIDER.replace("extra.py", "extra.py, more.py"))
    assert task_row(amended, "T3")["status"] == "changes_required"
    code, out = amended.office("revoke", "T3", env=EXTERNAL)
    assert code == 0 and "stays accepted" in out, out
    assert task_row(amended, "T3")["status"] == "accepted"


def test_revoke_keeps_a_task_owed_when_a_task_it_builds_on_through_another_changed(env):
    """T4 builds on T3, which builds on T1: what T1 provides can reach T4."""
    _accepted(env, CHAIN, ("T1", "T2", "T3", "T4"))
    _amend_t1(env, CHAIN.replace("provides add", "provides add, add3"), "T1 also provides add3")
    code, out = env.office("revoke", "T4", env=EXTERNAL)
    assert code == 0 and "stays accepted" not in out, out
    row = task_row(env, "T4")
    assert row["status"] == "changes_required" and "A1" in row["pause_reason"], row


def test_revoke_keeps_a_delivery_with_no_amendment_row_owed(amended):
    """A planner revision is delivered under P<version> and has no amendments row: it is never restored on a guess."""
    con = amended.con()
    con.execute("UPDATE deliveries SET amendment_id='P2' WHERE task_id='T3'")
    con.commit()
    code, out = amended.office("revoke", "T3", env=EXTERNAL)
    assert code == 0, out
    row = task_row(amended, "T3")
    assert row["status"] == "changes_required" and "P2" in row["pause_reason"], (row, out)
