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


def _status(env):
    return {t: task_row(env, t)["status"] for t in ("T1", "T2", "T3")}


def _accepted(env, plan):
    approved_run(env, plan=plan,
                 executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}, {"write": {"mul.py": GOOD_MUL}, "submit": True},
                           {"write": {"sub.py": GOOD_SUB}, "submit": True}],
                 code_reviewer=[{"reply": "VERDICT: PASS"}] * 3)
    for tid in ("T1", "T2", "T3"):
        env.office("dispatch", tid, check=0)
    assert _status(env) == {"T1": "accepted", "T2": "accepted", "T3": "accepted"}


def _amend_t1(env, plan, summary):
    env.write_plan(plan)
    code, out = env.office("amend", "T1", "--contract", "--", summary, env=EXTERNAL)
    assert code == 0 and "A1 contract" in out, out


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


def test_a_scope_widening_reaches_an_unrelated_task_whose_scope_meets_the_added_paths(env):
    """T2 has no edge to T1, but T1 now also owns mul.py (T2's file): T2 shares ownership of that code, so it reopens
    with the amendment, and revoke leaves it owed. T3 builds on T1 and reopens as before."""
    _accepted(env, PLAN)
    _amend_t1(env, SHARES_MUL, "T1 also takes mul.py")
    row = task_row(env, "T2")
    assert row["status"] == "changes_required" and "A1" in row["pause_reason"], row
    assert _deliveries(env, "T2"), "the overlapping task was handed no delivery"
    code, out = env.office("revoke", "T2", env=EXTERNAL)
    assert code == 0, out
    row = task_row(env, "T2")
    assert row["status"] == "changes_required" and "A1" in row["pause_reason"], (row, out)


def test_revoke_keeps_a_delivery_with_no_amendment_row_owed(amended):
    """A planner revision is delivered under P<version> and has no amendments row: it is never restored on a guess."""
    con = amended.con()
    con.execute("UPDATE deliveries SET amendment_id='P2' WHERE task_id='T3'")
    con.commit()
    code, out = amended.office("revoke", "T3", env=EXTERNAL)
    assert code == 0, out
    row = task_row(amended, "T3")
    assert row["status"] == "changes_required" and "P2" in row["pause_reason"], (row, out)
