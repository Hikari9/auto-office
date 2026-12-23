"""A lease whose task has no live session holds no scope (#398, #307).

Office 3.5.0, convergence RECHECK: a task that had submitted (checks APPROVED) but could not be accepted yet kept
its lease with no worker running, so every overlapping repair was refused `scope-held` and `office dispatch Ty Tx`
only queued Tx behind Ty's acceptance. An accepted task whose ack-only session had ended likewise blocked a plan
submit. Overlapping tasks still never run at the same time: a live session keeps its lease.
"""
from __future__ import annotations

from pathlib import Path


from conftest import PLAN_TWO, task_row

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}
# T2 builds on T1; T3 shares T2's file and is ordered against neither.
PLAN_HELD = PLAN_TWO.replace("scope: mul.py\ndepends: none", "scope: mul.py\ndepends: T1") + """
### T3: Document mul
scope: mul.py
depends: none
checks: python3 -c "import mul"
accept:
- mul.py has a docstring
visual: none
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
"""


def _worker(env, tid):
    con = env.con()
    t = task_row(env, tid)
    d = dict(con.execute("SELECT * FROM dispatches WHERE id=?", (t["current_dispatch_id"],)).fetchone())
    return {"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"], "OFFICE_TASK_ID": tid,
            "OFFICE_ROLE": "executor", **EXTERNAL}, Path(d["worktree"])


def _end(env, dispatch_id):
    con = env.con()
    con.execute("UPDATE dispatches SET ended_at='2026-01-01T00:00:00+00:00', status='exited', "
                "terminal_classification='success' WHERE id=?", (dispatch_id,))
    con.commit()


def test_issue_540_disjoint_file_suffix_globs_do_not_lease_each_other():
    from office import planfile
    assert not planfile.scopes_overlap(["tests/*.test.ts"], ["tests/*.test.tsx"])
    assert not planfile.scopes_overlap(["tests/**/*.test.ts"], ["tests/**/*.test.tsx"])
    assert planfile.scopes_overlap(["tests/*.test.ts"], ["tests/*.ts"])
    assert planfile.scopes_overlap(["tests/**/*.test.tsx"], ["tests/*.tsx"])
    assert planfile.scopes_overlap(["src/**"], ["src/handlers/*.ts"])

def test_issue_539_rechecks_older_stack_after_unrelated_lease_released(monkeypatch):
    from office import dispatch, state
    tasks = [
        {"id": "T4", "status": "accepted", "depends": []},
        {"id": "T2", "status": "accepted", "depends": []},
        {"id": "T3", "status": "queued", "stack_after": "T4", "depends": []},
    ]
    monkeypatch.setattr(state, "tasks", lambda con, run_id: tasks)
    monkeypatch.setattr(dispatch, "stack_released", lambda con, run, tid, **_: "accepted" if tid in ("T4", "T2") else None)
    monkeypatch.setattr(dispatch, "scope_holder", lambda con, run, t, **_: None)
    monkeypatch.setattr(dispatch, "_base_for", lambda con, run, t, graph, after, parents, **_: "base:" + after)
    launches = []
    monkeypatch.setattr(dispatch, "_launch_or_block", lambda con, run, tid, **kw: launches.append((tid, kw["base"])) or "D1")
    assert dispatch.start_stacked(None, {"id": "run"}, "T2") == ["T3"]
    assert launches == [("T3", "base:T4")]
