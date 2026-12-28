"""`amend requirements` after `office revoke T1` (#1085).

Office 3.15.59, convergence RECHECK: `office revoke T1` recorded `lease.revoked` for T1, yet
`office amend requirements` still refused `scope-held: T2 scope overlaps T1, which holds a live lease`.
The amendment relaunched the revoked T1, which took a fresh lease on its scope and blocked T2 in the same
amendment. A revoked lease holds no scope. A live, unrevoked lease still blocks.
"""
from __future__ import annotations
from conftest import PLAN_TWO, approved_run, self_reviewed, task_row
from test_dormant_lease import _end, _worker

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}

AMEND = ["amend", "requirements", "--quote", "also log each call", "--", "R9: log each call"]


PLAN_NODEP = PLAN_TWO.replace("scope: mul.py\ndepends: none", "scope: mul.py, calc.py\ndepends: none")
BAD_ADD = "def add(a, b):\n    return 0\n"
BAD_MUL = "def mul(a, b):\n    return 0\n"


def _convergence_both_unaccepted(env):
    """Convergence contract: T1 and T2 both submit with failing checks (changes_required, workers ended), so
    both keep dormant leases on overlapping scopes. This is the RECHECK shape the issue reports."""
    approved_run(env, plan=PLAN_NODEP, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    w1, wt1 = _worker(env, "T1")
    (wt1 / "calc.py").write_text(BAD_ADD)
    self_reviewed(wt1, "calc.py")
    env.office("submit", cwd=wt1, env=w1, check=0)
    assert task_row(env, "T1")["status"] == "changes_required", task_row(env, "T1")
    _end(env, w1["OFFICE_DISPATCH_ID"])
    env.office("dispatch", "T2", env=EXTERNAL, check=0)
    w2, wt2 = _worker(env, "T2")
    (wt2 / "mul.py").write_text(BAD_MUL)
    self_reviewed(wt2, "mul.py")
    env.office("submit", cwd=wt2, env=w2, check=0)
    assert task_row(env, "T2")["status"] == "changes_required", task_row(env, "T2")
    _end(env, w2["OFFICE_DISPATCH_ID"])


def test_convergence_amend_requirements_is_not_scope_held_by_a_revoked_lease(env):
    _convergence_both_unaccepted(env)
    code, out = env.office("revoke", "T1", env=EXTERNAL)
    assert code == 0, out
    code, out = env.office(*AMEND, env=EXTERNAL)
    assert code == 0 and "scope-held" not in out, out
    assert _live_t1_leases(env) == 0, "the amendment relaunched the revoked T1 and gave it a live lease"


def _live_t1_leases(env) -> int:
    return env.con().execute("SELECT COUNT(*) FROM leases WHERE task_id='T1' AND revoked_at IS NULL AND released_at IS NULL"
                             ).fetchone()[0]


def _queued_t1_dispatches(env) -> list[str]:
    return [r[0] for r in env.con().execute("SELECT dispatch_id FROM deliveries WHERE task_id='T1' AND status='queued'")]


def test_revoked_without_live_lease_runs_on_the_default_tier(tmp_path):
    """Unit tier (no `env` fixture, so it is collected without --all): the check resolves gates at call time."""
    from office import db, dispatch
    con = db.connect(tmp_path / "runs.db")
    db.migrate(con)
    con.execute("INSERT INTO leases(id, run_id, role, scope, holder_id, acquired_at, expires_at, task_id, fencing, "
                "dispatch_id, renewed_at, revoked_at, revoke_reason) VALUES('L1', 'R', 'executor', '[\"calc.py\"]', 'D1', "
                "'2026-01-01', '2026-01-02', 'T1', 1, 'D1', '2026-01-01', '2026-01-01', 'orchestrator revoke')")
    assert dispatch.revoked_without_live_lease(con, "R", "T1") is True


def test_delivery_text_names_a_revoked_task_as_waiting_on_the_default_tier():
    from office import amend
    assert amend._delivery_text(["T1", "T2"], ["T1"]) == "delivered to T2; T1 waits for office rerun (lease revoked)"
    assert amend._delivery_text(["T1"], ["T1"]) == "not delivered to live tasks; T1 waits for office rerun (lease revoked)"
    assert amend._delivery_text(["T2"], []) == "delivered to T2"


def test_revoked_lease_with_a_live_session_is_not_held_back_on_the_default_tier(tmp_path, monkeypatch):
    from office import db, dispatch, gates
    con = db.connect(tmp_path / "runs.db")
    db.migrate(con)
    con.execute("INSERT INTO leases(id, run_id, role, scope, holder_id, acquired_at, expires_at, task_id, fencing, "
                "dispatch_id, renewed_at, revoked_at, revoke_reason) VALUES('L1', 'R', 'executor', '[\"calc.py\"]', 'D1', "
                "'2026-01-01', '2026-01-02', 'T1', 1, 'D1', '2026-01-01', '2026-01-01', 'orchestrator revoke')")
    monkeypatch.setattr(gates, "live_task_session", lambda *a, **k: "Dlive")
    assert not dispatch.revoked_without_live_lease(con, "R", "T1"), "a live session of T1 keeps its lease"


def test_rerun_carries_the_requirements_delivery_under_convergence(env):
    """The default convergence contract relaunches a revoked task the same way: the requirements delta reaches its brief."""
    from office import paths
    _convergence_both_unaccepted(env)
    env.office("revoke", "T1", env=EXTERNAL, check=0)
    code, out = env.office(*AMEND, env=EXTERNAL)
    assert code == 0 and "T1 waits for office rerun (lease revoked)" in out, out
    waiting = env.con().execute("SELECT amendment_id FROM deliveries WHERE task_id='T1' AND status='queued'").fetchone()[0]
    env.office("revoke", "T2", env=EXTERNAL, check=0)
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0, out
    fresh = task_row(env, "T1")["current_dispatch_id"]
    assert _queued_t1_dispatches(env) == [fresh], "the delivery must be queued on the fresh session"
    run_id = env.con().execute("SELECT id FROM runs").fetchone()[0]
    brief = (paths.run_dir(run_id) / "dispatches" / fresh / "brief.md").read_text()
    assert f"AMENDMENT {waiting} (plan -> p" in brief and "R9: log each call" in brief, brief




def test_1755_an_amendment_opens_no_executor_for_a_task_the_operator_paused(env):
    _convergence_both_unaccepted(env)
    run_id = env.con().execute("SELECT id FROM runs").fetchone()[0]
    pause = ("--run", run_id[:8], "--task", "T1")
    env.office("queue", "pause", *pause, check=0)
    before = task_row(env, "T1")["current_dispatch_id"]
    code, out = env.office(*AMEND, env=EXTERNAL)
    assert code == 0 and "T1 waits for office queue resume, then office rerun" in out, out
    row = task_row(env, "T1")
    assert row["current_dispatch_id"] == before and row["status"] == "changes_required", row
    assert f"office queue resume --run {run_id[:8]} --task T1" in row["pause_reason"], row
    env.office("approve", "plan", "--quote", "approved", check=0)
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 4 and "scheduler-paused" in out and "office queue resume" in out, out
    # The amendment is kept, not lost: the first session after the resume gets it.
    env.office("queue", "resume", *pause, check=0)
    env.office("revoke", "T2", env=EXTERNAL, check=0)
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0, out
    fresh = task_row(env, "T1")["current_dispatch_id"]
    assert fresh != before and _queued_t1_dispatches(env) == [fresh]
