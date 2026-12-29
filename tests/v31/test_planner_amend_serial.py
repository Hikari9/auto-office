"""#506: contract amendments coalesce; a planner never gets two live dispatches."""
from pathlib import Path
import json
from unittest import mock

import pytest

from conftest import PLAN_TWO
from office import db, dispatch, plans, rerun, state


MANUAL = {"OFFICE_JOBS": "manual"}


def _dedicated_existing_plan(env):
    env.trust()
    env.script(planner=[{"plan": PLAN_TWO, "submit": True}],
               plan_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("start", "fixture goal", "--gear", "L", "--planner", "dedicated", "--quote", "use a dedicated planner", check=0)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    return con, state.get_run(con, run_id)


def test_two_queued_contract_amendments_keep_one_planner_and_one_revision(env, tmp_path, monkeypatch):
    con, run = _dedicated_existing_plan(env)
    env.office("amend", "T1", "--contract", "--", "first request", env=MANUAL, check=0)
    first = con.execute("SELECT id FROM dispatches WHERE role='planner' ORDER BY started_at DESC LIMIT 1").fetchone()[0]
    env.office("amend", "T1", "--contract", "--", "second request", env=MANUAL, check=0)
    planners = con.execute("SELECT id FROM dispatches WHERE role='planner' ORDER BY started_at").fetchall()
    assert [r[0] for r in planners][-1] == first and len(planners) == 2, (
        "one initial planner, one amendment planner; never replace a live planner"
    )
    d = state.get_dispatch(con, first)
    packet = dispatch.build_packet(con, state.get_run(con, run["id"]), d, "planner", {"contract_request": "stale"})
    # Packets are constructed at launch: the second queued request cannot be missed.
    assert "first request" in str(packet) and "second request" in str(packet)
    packet_file = tmp_path / "packet.json"
    packet_file.write_text(json.dumps(packet))
    con.execute("UPDATE dispatches SET packet_path=? WHERE id=?", (str(packet_file), first))
    con.commit()
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    draft = tmp_path / "PLAN.md"
    draft.write_text(PLAN_TWO.replace("scope: calc.py", "scope: calc.py, calc_helpers.py"))
    prior_plan_count = con.execute("SELECT COUNT(*) FROM plans WHERE run_id=?", (run["id"],)).fetchone()[0]
    plans.submit_plan(con, state.get_run(con, run["id"]), draft, submitter=first, dispatch_id=first)
    versions = con.execute("SELECT to_plan_version FROM amendments WHERE class='contract' ORDER BY seq").fetchall()
    assert [r[0] for r in versions] == [2, 2], "both amendments must map to one revision"
    assert con.execute("SELECT COUNT(*) FROM plans WHERE run_id=?", (run["id"],)).fetchone()[0] == prior_plan_count + 1


def test_planner_launch_guard_rejects_second_writer_even_outside_amend(env):
    con, run = _dedicated_existing_plan(env)
    env.office("amend", "T1", "--contract", "--", "scope change", env=MANUAL, check=0)
    from office.state import Refused
    import pytest
    with pytest.raises(Refused, match="live"):
        with db.transaction(con):
            dispatch.request_launch(con, run, "P1", role="planner")
    assert con.execute("SELECT COUNT(*) FROM dispatches WHERE role='planner'").fetchone()[0] == 2


def test_late_amendment_is_not_silently_marked_included_in_earlier_packet(env, tmp_path, monkeypatch):
    con, run = _dedicated_existing_plan(env)
    env.office("amend", "T1", "--contract", "--", "early request", env=MANUAL, check=0)
    planner = state.get_task(con, run["id"], "P1")
    did = planner["current_dispatch_id"]
    d = state.get_dispatch(con, did)
    packet = dispatch.build_packet(con, run, d, "planner", {})
    assert packet["contract_request_max_seq"] == 1
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet))
    con.execute("UPDATE dispatches SET packet_path=? WHERE id=?", (str(packet_path), did))
    con.commit()

    # This happens while the first planner is already drafting from a frozen packet.
    env.office("amend", "T2", "--contract", "--", "late request", env=MANUAL, check=0)
    planners_before = con.execute("SELECT id FROM dispatches WHERE role='planner' ORDER BY started_at").fetchall()
    assert len(planners_before) == 2

    monkeypatch.setenv("OFFICE_JOBS", "manual")
    draft = tmp_path / "PLAN.md"
    draft.write_text(PLAN_TWO.replace("scope: calc.py", "scope: calc.py, calc_helpers.py"))
    plans.submit_plan(con, state.get_run(con, run["id"]), draft, submitter=did, dispatch_id=did)
    versions = con.execute("SELECT seq, to_plan_version FROM amendments WHERE class='contract' ORDER BY seq").fetchall()
    assert [(r[0], r[1]) for r in versions] == [(1, 2), (2, None)]

    # Only after first planner exited may the pending late request take the same worktree.
    dispatch._finish(did, 0, None, "success", 0)
    con2 = env.con()
    ids = [r[0] for r in con2.execute("SELECT id FROM dispatches WHERE role='planner' ORDER BY started_at")]
    assert len(ids) == 3 and ids[-1] != did
    # The follow-up packet carries the late request, so its revision may acknowledge it.
    follow = dispatch.build_packet(con2, state.get_run(con2, run["id"]), state.get_dispatch(con2, ids[-1]), "planner", {})
    assert follow["contract_request_max_seq"] == 2 and "late request" in follow["contract_request"]
    assert "early request" not in follow["contract_request"]


def test_running_planner_nudge_does_not_claim_late_request_is_in_this_revision(env, monkeypatch):
    con, run = _dedicated_existing_plan(env)
    env.office("amend", "T1", "--contract", "--", "early request", env=MANUAL, check=0)
    did = state.get_task(con, run["id"], "P1")["current_dispatch_id"]
    con.execute("UPDATE dispatches SET status='running' WHERE id=?", (did,))
    con.commit()
    from office import gates
    monkeypatch.setattr(gates, "live_task_session", lambda *a, **k: did)
    with db.transaction(con):
        assert dispatch.create_planner_task(con, run, contract_request="A2: late request") == did
    row = con.execute("SELECT payload_json FROM outbox WHERE kind='notify_worker' ORDER BY rowid DESC LIMIT 1").fetchone()
    text = json.loads(row[0])["text"]
    assert "follow-up revision" in text and "same PLAN.md revision" not in text


def test_no_follow_up_planner_on_a_terminal_run(env, tmp_path, monkeypatch):
    con, run = _dedicated_existing_plan(env)
    env.office("amend", "T1", "--contract", "--", "early request", env=MANUAL, check=0)
    did = state.get_task(con, run["id"], "P1")["current_dispatch_id"]
    packet = dispatch.build_packet(con, run, state.get_dispatch(con, did), "planner", {})
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet))
    con.execute("UPDATE dispatches SET packet_path=? WHERE id=?", (str(packet_path), did))
    con.commit()
    env.office("amend", "T2", "--contract", "--", "late request", env=MANUAL, check=0)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    draft = tmp_path / "PLAN.md"
    draft.write_text(PLAN_TWO.replace("scope: calc.py", "scope: calc.py, calc_helpers.py"))
    plans.submit_plan(con, state.get_run(con, run["id"]), draft, submitter=did, dispatch_id=did)
    con.execute("UPDATE runs SET phase='abandoned' WHERE id=?", (run["id"],))
    con.commit()
    dispatch._finish(did, 0, None, "success", 0)
    con2 = env.con()
    assert con2.execute("SELECT COUNT(*) FROM dispatches WHERE role='planner'").fetchone()[0] == 2
    assert con2.execute("SELECT ended_at FROM dispatches WHERE id=?", (did,)).fetchone()[0]


def _paused_with_a_live_session(env, tmp_path, monkeypatch, *, t2_ended):
    """T1 runs and a contract request pauses it; the planner's packet is ready. T2 has worked before."""
    con, run = _dedicated_existing_plan(env)
    env.office("approve", "plan", "--quote", "approved", check=0)
    env.office("dispatch", "T1", "T2", "--parallel", env={"OFFICE_WORKER_LAUNCHER": "external"}, check=0)
    if t2_ended:
        con.execute("UPDATE dispatches SET status='success', ended_at=started_at WHERE task_id='T2'")
        con.execute("UPDATE tasks SET status='changes_required' WHERE id='T2'")
        con.commit()
    env.office("amend", "T1", "--contract", "--", "T2 also needs calc.py", env=MANUAL, check=0)
    assert state.get_task(con, run["id"], "T1")["status"] == "paused"
    did = state.get_task(con, run["id"], "P1")["current_dispatch_id"]
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(dispatch.build_packet(con, run, state.get_dispatch(con, did), "planner", {})))
    con.execute("UPDATE dispatches SET packet_path=? WHERE id=?", (str(packet_path), did))
    con.commit()
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    draft = tmp_path / "PLAN.md"
    draft.write_text(PLAN_TWO.replace("scope: mul.py", "scope: mul.py, calc.py"))
    return con, run, did, draft


def test_1543_a_revision_lands_while_the_task_it_paused_still_holds_its_lease(env, tmp_path, monkeypatch):
    con, run, did, draft = _paused_with_a_live_session(env, tmp_path, monkeypatch, t2_ended=True)
    before = state.get_task(con, run["id"], "T1")["current_dispatch_id"]
    plans.submit_plan(con, state.get_run(con, run["id"]), draft, submitter=did, dispatch_id=did)
    t1, t2 = (state.get_task(con, run["id"], t) for t in ("T1", "T2"))
    assert t1["status"] == "running" and t1["current_dispatch_id"] == before and not t1["pause_reason"], t1
    # One writer per file still holds: T2 waits for T1 instead of launching beside it.
    assert t2["status"] == "changes_required" and "calc.py" in t2["scope"], t2
    assert t2["pause_reason"].startswith("waiting for the amended files T1 holds"), t2
    assert con.execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T2'").fetchone()[0] == 1


def test_1543_two_live_sessions_on_one_file_are_refused_with_a_step_that_can_be_done(env, tmp_path, monkeypatch):
    from office.state import Refused
    con, run, did, draft = _paused_with_a_live_session(env, tmp_path, monkeypatch, t2_ended=False)
    with pytest.raises(Refused) as refused:
        plans.submit_plan(con, state.get_run(con, run["id"]), draft, submitter=did, dispatch_id=did)
    assert refused.value.category == "scope-held"
    assert "scopes that do not overlap" in refused.value.next_step and "office revoke" not in refused.value.next_step
    # The named step works, and the paused session goes on.
    draft.write_text(PLAN_TWO.replace("scope: mul.py", "scope: mul.py, mul_helpers.py"))
    plans.submit_plan(con, state.get_run(con, run["id"]), draft, submitter=did, dispatch_id=did)
    assert state.get_task(con, run["id"], "T1")["status"] == "running"


def _next(con, run):
    from office import guide
    return guide.next_action(con, state.get_run(con, run["id"]))


def _planner_stops(env, con, run, how):
    did = state.get_task(con, run["id"], "P1")["current_dispatch_id"]
    if how == "revoked":
        out = env.office("revoke", "P1", env=MANUAL, check=0)[1]
        assert "office rerun P1 --fresh" in out and "office dispatch P1" not in out, out
    else:
        for _ in range(4):  # Office relaunches a dead planner twice by itself, then stops
            did = state.get_task(con, run["id"], "P1")["current_dispatch_id"]
            con.execute("UPDATE dispatches SET status='running' WHERE id=?", (did,))
            con.commit()
            with mock.patch.dict("os.environ", MANUAL):  # the end is recorded; no queued job runs in this process
                dispatch._finish(did, 1, None, "nonzero", 0)
            if state.get_task(con, run["id"], "P1")["status"] == "blocked":
                break
    return did


def test_1540_a_stopped_planner_is_named_and_the_named_command_relaunches_it(env):
    con, run = _dedicated_existing_plan(env)
    env.office("amend", "T1", "--contract", "--", "widen T1", env=MANUAL, check=0)
    dead = []
    for how in ("dead", "revoked"):
        dead.append(_planner_stops(env, con, run, how))
        nxt = _next(con, run)
        assert "P1 planner stopped" in nxt and "A1" in nxt and "office rerun P1 --fresh" in nxt, nxt
        code, out = env.office("dispatch", "P1", env=MANUAL)
        assert code != 0 and "office rerun P1 --fresh" in out and "office status lists" not in out, out
        code, out = env.office("rerun", "P1", "--fresh", env=MANUAL)
        assert code == 0 and "plans A1" in out, out
        new = state.get_task(con, run["id"], "P1")["current_dispatch_id"]
        assert new not in dead
        packet = dispatch.build_packet(con, run, state.get_dispatch(con, new), "planner", {})
        assert "widen T1" in packet["contract_request"], "the request is not lost and not asked twice"
        code, out = env.office("rerun", "P1", "--fresh", env=MANUAL)
        assert code == 4 and "planner-live" in out, out
    assert con.execute("SELECT COUNT(*) FROM amendments WHERE run_id=?", (run["id"],)).fetchone()[0] == 1


def test_1540_a_planner_that_stops_before_the_first_plan_is_not_called_working(env):
    env.trust()
    env.script(planner=[{"plan": PLAN_TWO, "submit": True}])
    env.office("start", "fixture goal", "--gear", "L", "--planner", "dedicated", "--quote", "use a dedicated planner", env=MANUAL, check=0)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    _planner_stops(env, con, run, "dead")
    assert "P1 planner stopped" in _next(con, run) and "office rerun P1 --fresh" in _next(con, run)
    env.office("rerun", "P1", "--fresh", env=MANUAL, check=0)
    assert "the planner is working" in _next(con, run)


def test_1540_a_planner_with_nothing_to_plan_is_not_relaunched(env):
    con, run = _dedicated_existing_plan(env)
    code, out = env.office("rerun", "P1", "--fresh", env=MANUAL)
    assert code == 4 and "no contract amendment left to plan" in out, out


def test_1540_a_planner_is_not_relaunched_while_paused_or_after_the_run_ended(env):
    con, run = _dedicated_existing_plan(env)
    env.office("amend", "T1", "--contract", "--", "widen T1", env=MANUAL, check=0)
    _planner_stops(env, con, run, "revoked")
    count = "SELECT COUNT(*) FROM dispatches WHERE role='planner'"
    before = con.execute(count).fetchone()[0]
    env.office("queue", "pause", "--run", run["id"], env=MANUAL, check=0)
    code, out = env.office("rerun", "P1", "--fresh", env=MANUAL)
    assert code == 4 and "scheduler-paused" in out and "office queue resume" in out, out
    env.office("queue", "resume", "--run", run["id"], env=MANUAL, check=0)
    con.execute("UPDATE runs SET phase='abandoned' WHERE id=?", (run["id"],))
    con.commit()
    with pytest.raises(state.Refused) as refused:
        rerun.rerun(con, state.get_run(con, run["id"]), "P1", resume=False, fresh=True)
    assert refused.value.category == "run-terminal"
    assert con.execute(count).fetchone()[0] == before


def test_1540_a_request_planned_just_before_the_relaunch_is_not_planned_again(env, monkeypatch):
    con, run = _dedicated_existing_plan(env)
    env.office("amend", "T1", "--contract", "--", "widen T1", env=MANUAL, check=0)
    _planner_stops(env, con, run, "revoked")
    before = con.execute("SELECT COUNT(*) FROM dispatches WHERE role='planner'").fetchone()[0]
    real = db.transaction

    def after_another_planner(c, *args, **kwargs):
        c.execute("UPDATE amendments SET to_plan_version=1 WHERE run_id=?", (run["id"],))
        c.commit()
        return real(c, *args, **kwargs)

    monkeypatch.setattr(rerun.db, "transaction", after_another_planner)
    with pytest.raises(state.Refused) as refused:
        rerun.rerun(con, state.get_run(con, run["id"]), "P1", resume=False, fresh=True)
    assert refused.value.category == "task-done"
    assert con.execute("SELECT COUNT(*) FROM dispatches WHERE role='planner'").fetchone()[0] == before
