"""#1643: surface expensive convergence without changing review or authority."""

import sqlite3

from office import convergence, guide


def _fixture(monkeypatch, *, status="recheck", cycle=1, gates=None):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE events (run_id, kind, task_id, dispatch_id, created_at)")
    run = {"id": "run", "plan_version": 1}
    monkeypatch.setattr(convergence, "all_scopes", lambda *_: [{"id": "L-T1", "tasks": ["T1", "T2"]}])
    monkeypatch.setattr(convergence, "scope_state", lambda *_: {"status": status, "cycle": cycle})
    monkeypatch.setattr(convergence, "scope_gates", lambda *_: gates if gates is not None else [_gate(1)])
    return con, run


def _gate(round_, *, cycle=1, finish="10:00"):
    return {"round": round_, "cycle": cycle, "status": "done", "verdict": "RECHECK", "finished_at": finish}


def _event(con, kind, task, dispatch, finish="10:01", run="run"):
    con.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)", (run, kind, task, dispatch, finish))


def test_round_activity_is_lane_local_and_counts_each_dispatch_once(monkeypatch):
    con, run = _fixture(monkeypatch)
    for kind, task, dispatch, ts in [
        ("task.rerun", "T1", "fix", "10:01"),
        ("task.restacked", "T2", "old", "09:59"),
        ("task.restacked", "T3", "another-lane", "10:01"),
        ("task.restacked", "T2", "r1", "10:01"),
        ("task.restacked", "T2", "r1", "10:01"),
        ("task.rerun", "T2", "r1", "10:01"),
        ("task.restack_needed", "T2", "no-launch", "10:01"),
    ]:
        _event(con, kind, task, dispatch, ts)
    assert convergence.takeover_advice(con, run) is None
    _event(con, "task.restacked", "T2", "r2")
    _event(con, "task.rerun", "T2", "r2")
    assert "2 restack dispatch(es) vs 1 other rerun" in convergence.takeover_advice(con, run)


def test_count_distinct_rounds_of_current_cycle_and_keep_mandatory_next_step(monkeypatch):
    gates = [_gate(5), _gate(1, cycle=2), _gate(1, cycle=2)]
    con, run = _fixture(monkeypatch, cycle=2, gates=gates)
    assert convergence.takeover_advice(con, run) is None
    gates.append(_gate(2, cycle=2, finish="10:10"))
    monkeypatch.setattr(guide.state, "get_run", lambda *_: run)
    monkeypatch.setattr(guide.state, "is_terminal", lambda *_: False)
    monkeypatch.setattr(guide.contract, "is_convergence", lambda *_: True)
    monkeypatch.setattr(guide, "_next_action", lambda *_: "ask the user before continuing")
    changes = con.total_changes
    hint = guide.next_action(con, run)
    assert hint.startswith("ask the user before continuing;")
    assert "consider /auto-takeover for L-T1 (2 RECHECK round(s) this cycle" in hint
    assert "existing review and landing gates still apply" in hint
    assert con.total_changes == changes


def test_completed_lane_does_not_need_takeover(monkeypatch):
    con, run = _fixture(monkeypatch, status="approved", gates=[_gate(1), _gate(2)])
    assert convergence.takeover_advice(con, run) is None
