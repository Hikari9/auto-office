"""#856: next must never recommend a rerun that rejects stale accepted dependents."""
from __future__ import annotations

import pytest
from concurrent.futures import ThreadPoolExecutor

from conftest import GOOD_ADD, GOOD_MUL, approved_run, task_row
from test_upstream_reaccept import (EXTERNAL, GOOD_SUB, PASS, PLAN_CHAIN, PLAN_STACK, _accepted_commit, _base,
                                    _chain, _commit_on, _is_ancestor, _restack_events, _run_id, _worker, accept_fab,
                                    reaccept)


@pytest.mark.parametrize("review_contract", [
    pytest.param("convergence", id="convergence"),
])
def test_stale_accepted_dependent_can_follow_status_restack_recommendation(env, review_contract):
    # Both tasks genuinely ran and were accepted. A legacy/external acceptance
    # path can change the accepted upstream revision without reopening downstream
    # tasks; the persisted downstream still says accepted when status reads it.
    approved_run(
        env, plan=PLAN_STACK, integration_reviewer=[PASS], code_reviewer=[PASS],
        convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}],
        executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                   "submit": True}],
    )
    env.office("dispatch", "T1", check=0)
    env.office("dispatch", "T2", check=0)
    assert [task_row(env, tid)["status"] for tid in ("T1", "T2")] == ["accepted", "accepted"]

    accepted = task_row(env, "T2")["accepted_revision_id"]
    before_count = env.con().execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T2'").fetchone()[0]
    code, out = env.office("rerun", "T2", "--fresh", env=EXTERNAL)
    assert code == 4 and "task-done" in out, out
    assert env.con().execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T2'").fetchone()[0] == before_count

    newer = _commit_on(env, _accepted_commit(env, "T1"),
                       {"calc.py": GOOD_ADD + "# revised upstream\n"}, "t1 revised")
    accept_fab(env, "T1", newer)  # reproduces persisted stale acceptance without the reopen hook
    assert task_row(env, "T2")["status"] == "accepted"
    code, status = env.ojson("status")
    assert code == 0 and "office rerun T2" in status["next"], status

    code, out = env.office("rerun", "T2", "--fresh", env=EXTERNAL)
    assert code == 0 and "restacked onto T1" in out, out
    task = task_row(env, "T2")
    assert task["accepted_revision_id"] == accepted, "old acceptance remains evidence"
    assert task["status"] != "accepted"
    _, wt = _worker(env, "T2")
    assert _is_ancestor(env, newer, "HEAD", cwd=wt), "restack merges current upstream"


def test_parallel_stale_reruns_cannot_restack_twice_or_launch_two_workers(env, tmp_path):
    approved_run(env, plan=PLAN_STACK, integration_reviewer=[PASS], code_reviewer=[PASS],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}],
                 executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                            "submit": True}])
    env.office("dispatch", "T1", check=0)
    env.office("dispatch", "T2", check=0)
    assert task_row(env, "T2")["status"] == "accepted"
    newer = _commit_on(env, _accepted_commit(env, "T1"),
                       {"calc.py": GOOD_ADD + "# revised upstream\n"}, "T1 revised concurrently")
    accept_fab(env, "T1", newer)
    con = env.con()
    try:
        before = con.execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T2'").fetchone()[0]
    finally:
        con.close()

    barrier_dir = tmp_path / "barrier"
    barrier_env = {**EXTERNAL, "OFFICE_RESTACK_BARRIER": str(barrier_dir)}

    def attempt():
        # Independent CLI processes, not threads entering Env.office's global
        # chdir/env/stdout mocks. This exercises actual cross-process flock.
        return env._office_subprocess(("rerun", "T2", "--fresh"), None, barrier_env, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: attempt(), range(2)))
    statuses = [code for code, _ in outcomes]
    assert statuses.count(0) == 1, outcomes
    assert statuses.count(4) == 1, outcomes
    assert any("worker-live" in msg or "task-done" in msg for code, msg in outcomes if code == 4), outcomes
    con = env.con()
    try:
        after = con.execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T2'").fetchone()[0]
        assert after == before + 1, (before, after, outcomes)
    finally:
        con.close()

    assert (barrier_dir / "attempt_2").exists(), "second process must have attempted admission"
    assert not (barrier_dir / "collision").exists(), "concurrent restack collision detected"
    restack_log = (barrier_dir / "restack.log").read_text().splitlines()
    restack_entries = [line for line in restack_log if line.startswith("enter:")]
    assert len(restack_entries) == 1, f"only the first process enters restack; got {restack_log}"


def _restack_only_t2(env):
    """T1 and T2 accepted, then T2 reopened for a restack onto T1, as reopen_stale_dependents leaves it."""
    approved_run(env, plan=PLAN_STACK, integration_reviewer=[PASS], code_reviewer=[PASS],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}],
                 executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                            "submit": True}])
    env.office("dispatch", "T1", check=0)
    env.office("dispatch", "T2", check=0)
    _sql(env, "UPDATE tasks SET status='changes_required', pause_reason='restack: T1 re-accepted on R9' WHERE id='T2'")


def _sql(env, statement, *args):
    con = env.con()
    con.execute(statement, args)
    con.commit()


def _held(env):
    from office import rerun, state
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    return rerun.restack_hold(con, run, "T2")


@pytest.mark.parametrize("status", ["planned", "queued", "launching", "running", "submitted", "changes_required"])
def test_restack_only_rerun_is_held_until_the_dependency_is_accepted(env, status):
    """#1718."""
    _restack_only_t2(env)
    _sql(env, "UPDATE tasks SET status=? WHERE id='T1'", status)
    before = env.con().execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T2'").fetchone()[0]
    code, out = env.office("rerun", "T2", "--fresh", env=EXTERNAL)
    assert code == 4 and "restack-held" in out and f"T1 is {status}" in out, out
    assert env.con().execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T2'").fetchone()[0] == before
    code, view = env.ojson("status")
    if status != "submitted":  # status itself settles a submitted task that already has an accepted revision
        assert task_row(env, "T1")["status"] == status
        assert "office rerun T2" not in view["next"], view
    _sql(env, "UPDATE tasks SET status='accepted' WHERE id='T1'")
    assert _held(env) is None
    env.office("rerun", "T2", "--fresh", env=EXTERNAL, check=0)


@pytest.mark.parametrize("status", ["paused", "blocked", "cancelled", "superseded"])
def test_a_dependency_that_may_never_be_accepted_holds_nothing(env, status):
    _restack_only_t2(env)
    _sql(env, "UPDATE tasks SET status=? WHERE id='T1'", status)
    assert _held(env) is None
    env.office("rerun", "T2", "--fresh", env=EXTERNAL, check=0)


def test_own_work_is_not_held_and_ignore_deps_overrides(env):
    _restack_only_t2(env)
    _sql(env, "UPDATE tasks SET status='running' WHERE id='T1'")
    assert _held(env)
    from office import rerun, state
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    for hint in (rerun.recovery_hint(con, run, "T2"), rerun.refused_route_next(con, run, "T2")):
        assert hint.startswith("office wait ") and "office rerun" not in hint, hint
    con.close()
    _sql(env, "UPDATE tasks SET contract_version=contract_version+1 WHERE id='T2'")
    assert _held(env) is None, "a changed contract reruns at once"
    _sql(env, "UPDATE tasks SET contract_version=contract_version-1 WHERE id='T2'")
    _sql(env, "INSERT INTO findings (id, run_id, task_id, code, severity, location, summary, state, created_at) "
              "SELECT 'f9', id, 'T2', 'F9', 'medium', 'mul.py:1', 'wrong', 'open', '2026-01-01' FROM runs")
    assert _held(env) is None, "a task with its own findings reruns at once"
    _sql(env, "DELETE FROM findings WHERE id='f9'")
    assert _held(env)
    env.office("rerun", "T2", "--fresh", "--ignore-deps", env=EXTERNAL, check=0)


@pytest.mark.parametrize("status", ["accepted", "submitted"])
def test_a_stale_task_with_a_second_unaccepted_dependency_is_held_not_recursed(env, status):
    """One dependency re-accepted, another still running, and no restack pause: hints must not call themselves."""
    approved_run(env, plan=PLAN_CHAIN.replace("depends: T2", "depends: T1, T2"), integration_reviewer=[PASS],
                 code_reviewer=[PASS], executor=[{}])
    c1 = _commit_on(env, _base(env), {"calc.py": GOOD_ADD}, "t1")
    for tid, commit in (("T1", c1), ("T2", _commit_on(env, c1, {"mul.py": GOOD_MUL}, "t2")),
                        ("T3", _commit_on(env, c1, {"sub.py": GOOD_SUB}, "t3"))):
        accept_fab(env, tid, commit)
    accept_fab(env, "T1", _commit_on(env, c1, {"calc.py": GOOD_ADD + "# revised\n"}, "t1 revised"))
    _sql(env, "UPDATE tasks SET status='running' WHERE id='T2'")
    _sql(env, "UPDATE tasks SET status=? WHERE id='T3'", status)
    from office import gates, rerun, state
    con = env.con()
    run = state.get_run(con, _run_id(env))
    t3 = state.get_task(con, run["id"], "T3")
    assert "T2 is running" in rerun.restack_hold(con, run, "T3")
    assert "office wait (" in gates.stale_dependency(con, run, t3)
    con.execute("UPDATE tasks SET stack_after='T3' WHERE id='T2'")
    assert rerun.restack_hold(con, run, "T3") is None, "a dependency stacked behind this task holds nothing"
    con.execute("UPDATE tasks SET stack_after=NULL, status='blocked' WHERE id='T3'")
    assert rerun.restack_hold(con, run, "T3") is None, "an interrupted session reruns its own work"
    con.close()


def test_the_reopen_event_names_the_hold_for_a_downstream_dependent(env):
    _chain(env)
    reaccept(env, "T1", _commit_on(env, _accepted_commit(env, "T1"), {"calc.py": GOOD_ADD + "# v2\n"}, "t1 v2"))
    assert "office rerun T2 --resume" in _restack_events(env, "T2")[-1]
    held = _restack_events(env, "T3")[-1]
    assert "held until" in held and "T2 is changes_required" in held and "office rerun" not in held, held
