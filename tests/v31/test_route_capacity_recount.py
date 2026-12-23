"""Route selection counts a route's live dispatches outside any lock, so the launch counts again before it records one."""
from __future__ import annotations

import pytest

from conftest import approved_run
from office import dispatch
from office.web.synthetic import insert_dispatch, insert_run

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}


def _fill_route(env, cand: dict) -> None:
    """Another run takes the route's only room."""
    route = "/".join((cand["harness"], cand.get("invocation_model_id") or cand["model_id"], cand["effort"]))
    con = env.con()
    try:
        insert_run(con, "other-run", git_common_dir="/elsewhere/.git")
        insert_dispatch(con, "Dother", "other-run", task_id="T1", route=route)
        con.commit()
    finally:
        con.close()


def _cap_selection(env, monkeypatch, *, fill_before: bool) -> None:
    real = dispatch.planned_route

    def planned(con, run, task, **kwargs):
        decision = real(con, run, task, **kwargs)
        cand = decision["candidate"]
        cand["max_concurrent"] = 1
        if not fill_before:
            _fill_route(env, cand)
        return decision

    if fill_before:
        con = env.con()
        try:
            run = dict(con.execute("SELECT * FROM runs").fetchone())
            from office import state
            run = state.get_run(con, run["id"])
            _fill_route(env, real(con, run, state.get_task(con, run["id"], "T1"))["candidate"])
        finally:
            con.close()
    monkeypatch.setattr(dispatch, "planned_route", planned)


def _dispatched(env) -> int:
    con = env.con()
    try:
        return con.execute("SELECT COUNT(*) FROM dispatches WHERE run_id<>'other-run' AND role='executor'").fetchone()[0]
    finally:
        con.close()


@pytest.mark.approved
def test_a_route_another_run_filled_after_selection_is_not_launched_on(env, monkeypatch):
    approved_run(env)
    _cap_selection(env, monkeypatch, fill_before=False)
    code, out = env.office("dispatch", "T1", env=EXTERNAL)
    assert code != 0 and "reached its limit of 1 live dispatches" in out, out
    assert _dispatched(env) == 0


@pytest.mark.approved
def test_a_route_already_full_at_selection_launches_as_before(env, monkeypatch):
    approved_run(env)
    _cap_selection(env, monkeypatch, fill_before=True)
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    assert _dispatched(env) == 1
