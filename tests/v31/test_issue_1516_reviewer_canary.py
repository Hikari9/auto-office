"""#1516: every reviewer brief carries a per-dispatch nonce the reviewer writes to ack.txt first. An interactive pane
reviewer that never acknowledges its brief in the canary window, or whose session ends first, is a failed launch: its
pane closes, its route is recorded as failed for the gate and the next route runs, with no re-prompt. Keyed on the
launch form, never the harness.

Unit tier on a scratch database plus one scripted end-to-end lane review; no real agent runs.
"""
from __future__ import annotations

import json

import pytest

from office import dispatch, gates
from test_reviewer_async_launch import scratch  # noqa: F401  (scratch is a fixture)


def _dispatch(con, did, *, harness, launcher="herdr", status="running", ended=False, gate="G1"):
    con.execute("INSERT INTO dispatches(id, run_id, gate_id, kind, role, triple, harness, launcher, pane_id, status, "
                "ended_at, route_json, started_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (did, "R1", gate, "reviewer", "code_reviewer", f"{harness}@1/m@high", harness, launcher, "w1:p1", status,
                 "2026-01-01T00:00:01+00:00" if ended else None, "{}", "2026-01-01T00:00:00+00:00"))


@pytest.fixture
def canary(scratch, monkeypatch):  # noqa: F811
    con, run, tmp = scratch
    ddir = tmp / "D1"
    ddir.mkdir()
    brief = gates.canary_brief(ddir, "ROLE independent code reviewer\nthe rest of the brief")
    nonce = json.loads((ddir / gates.CANARY_RECORD).read_text())["nonce"]
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0.3")
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_POLL", "0.05")
    closed, stopped = [], []
    monkeypatch.setattr(dispatch, "reclaim_pane", lambda run_, did, **kw: closed.append(did) or "closed")
    monkeypatch.setattr(dispatch, "stop_dispatch", lambda run_, d, **kw: stopped.append(d["id"]) or True)
    return con, run, ddir, brief, nonce, closed, stopped


def test_the_brief_keeps_its_role_line_first_and_asks_for_the_nonce_next(canary):
    con, run, ddir, brief, nonce, *_ = canary
    first, second = brief.splitlines()[:2]
    assert first == "ROLE independent code reviewer"
    assert nonce in second and str(ddir / gates.CANARY_ACK) in second and "before anything else" in second
    assert brief.rstrip().endswith("the rest of the brief")
    other = gates.canary_brief(ddir.parent, "ROLE x")
    assert json.loads((ddir.parent / gates.CANARY_RECORD).read_text())["nonce"] not in brief, "one nonce per dispatch"
    assert other.startswith("ROLE x\n")


@pytest.mark.parametrize("harness", ["claude", "codex", "agy", "opencode"])
def test_an_ack_with_the_nonce_passes_on_every_harness(canary, harness):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _dispatch(con, "D1", harness=harness)
    (ddir / gates.CANARY_ACK).write_text(nonce + "\n")
    assert gates.await_canary(con, run, "D1", ddir) is None
    assert not closed and not stopped and not (ddir / gates.CANARY_FAILED).exists()


def test_a_reply_file_already_there_passes(canary):
    con, run, ddir, *_ = canary
    _dispatch(con, "D1", harness="claude")
    (ddir / "reply.txt").write_text("VERDICT: APPROVED\n")
    assert gates.await_canary(con, run, "D1", ddir) is None


@pytest.mark.parametrize("harness", ["claude", "codex", "agy", "pi"])
def test_no_ack_in_the_window_fails_the_launch_stops_it_and_closes_its_pane_on_every_harness(canary, harness):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _dispatch(con, "D1", harness=harness)
    (ddir / gates.CANARY_ACK).write_text("not the nonce")
    reason = gates.await_canary(con, run, "D1", ddir)
    assert reason and "canary: reviewer never acknowledged its brief" in reason and "within 0.3s" in reason
    assert stopped == ["D1"] and closed == ["D1"]
    row = con.execute("SELECT status, terminal_classification, ended_at FROM dispatches WHERE id='D1'").fetchone()
    assert row["ended_at"] and row["terminal_classification"] == "canary"
    assert (ddir / gates.CANARY_FAILED).read_text() == reason
    (event,) = con.execute("SELECT summary FROM events WHERE kind='review.canary_failed'").fetchall()
    assert "next reviewer route runs" in event["summary"]
    assert gates.await_canary(con, run, "D1", ddir) == reason, "a retried settle reads the first verdict"


def test_a_session_that_ended_first_is_left_to_the_settle_at_once(canary, monkeypatch):
    """Nothing is left to stop: the settle reads what the session left (an empty reply is itself a failed launch)."""
    import time
    con, run, ddir, *_ , closed, stopped = canary
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "60")
    _dispatch(con, "D1", harness="claude", status="exited", ended=True)
    started = time.time()
    assert gates.await_canary(con, run, "D1", ddir) is None and time.time() - started < 5
    assert not closed and not stopped and not (ddir / gates.CANARY_FAILED).exists()


@pytest.mark.parametrize("launcher, spec", [
    ("process", {}),  # headless: stdout is the reply and it ends on its own
    ("sync", {}),
    ("external", {}),  # a person drives it
    ("herdr", {"supervisor": "pane"}),  # a pane-hosted headless supervisor (agy plan mode cannot write files)
])
def test_launch_forms_that_cannot_stall_on_startup_are_not_canaried(canary, launcher, spec):
    con, run, ddir, *_ , closed, stopped = canary
    _dispatch(con, "D1", harness="agy", launcher=launcher)
    (ddir / "launch.json").write_text(json.dumps(spec))
    assert gates.await_canary(con, run, "D1", ddir) is None and not closed


def test_the_canary_window_is_configurable_and_zero_turns_it_off(canary, monkeypatch):
    con, run, ddir, *_ , closed, stopped = canary
    monkeypatch.delenv("OFFICE_REVIEW_CANARY_SECONDS")
    assert gates.review_canary_seconds({}) == 180
    assert gates.review_canary_seconds({"gates": {"review_canary_seconds": 30}}) == 30
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0")
    _dispatch(con, "D1", harness="claude")
    assert gates.await_canary(con, run, "D1", ddir) is None and not closed


def test_a_revoked_reviewer_is_not_a_canary_failure(canary, monkeypatch):
    con, run, ddir, *_ , closed, stopped = canary
    _dispatch(con, "D1", harness="claude", status="cancelled", ended=True)
    monkeypatch.setattr(dispatch, "was_revoked", lambda con_, d: True)
    assert gates.await_canary(con, run, "D1", ddir) is None and not closed


# ------------------------------------------------------------------ end to end: a lane review falls back at once

def test_a_reviewer_that_never_acknowledged_falls_back_to_the_next_route_with_no_reprompt(env, monkeypatch):
    from test_convergence_contract import APPROVED, _start
    from test_review_reroute import EXECUTOR, _q
    from office import dispatch as dispatch_mod
    env.hide_agy = True  # the patches reach only review jobs that run in this process
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0.3")
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_POLL", "0.05")
    first = []
    real = gates.await_canary

    def pane_session_still_up(con, run, dispatch_id, ddir):
        # The scripted reviewer runs in this process and has ended by now. The first one stands for a pane session that
        # is still up on a startup dialog: reopen its row, so the canary waits on it.
        first.append(dispatch_id)
        if first[0] == dispatch_id:
            with con:
                con.execute("UPDATE dispatches SET status='running', ended_at=NULL, terminal_classification=NULL "
                            "WHERE id=?", (dispatch_id,))
        return real(con, run, dispatch_id, ddir)

    monkeypatch.setattr(gates, "await_canary", pane_session_still_up)
    monkeypatch.setattr(gates, "_canary_armed", lambda d, ddir: d["id"] == first[0])
    monkeypatch.setattr(dispatch_mod, "stop_dispatch", lambda run, d, **kw: True)
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": ""}, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    reviewers = _q(env, "SELECT id, triple FROM dispatches WHERE role='code_reviewer' ORDER BY started_at")
    assert len(reviewers) == 2 and reviewers[0]["triple"] != reviewers[1]["triple"], reviewers
    assert not _q(env, "SELECT 1 FROM events WHERE kind='review.reprompt'")
    (failed,) = _q(env, "SELECT * FROM events WHERE kind='review.canary_failed'")
    assert failed["dispatch_id"] == reviewers[0]["id"]
    meta = json.loads(_q(env, "SELECT route_json FROM dispatches WHERE id=?", (reviewers[0]["id"],))[0]["route_json"])
    assert meta["review_attempt"]["failure"]["class"] == "launch"
    assert "canary" in meta["review_attempt"]["failure"]["reason"]
    assert _q(env, "SELECT review_status FROM gates WHERE kind='convergence_review'")[-1]["review_status"] == "COMPLETED"
