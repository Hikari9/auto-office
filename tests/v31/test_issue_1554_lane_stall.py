"""#1554, #1183 (comment 7609427203): a queued lane review round always has a job, or the next office command
re-queues it, and next: names only recovery commands that succeed.

Reviewers are scripted fake harnesses; jobs run inline unless a test sets OFFICE_JOBS=manual to hold them.
"""
from __future__ import annotations

import json
import re

import pytest

from conftest import GOOD_ADD, GOOD_MUL, PLAN_ONE, PLAN_TWO, task_row
from test_convergence_contract import (APPROVED, _events, _fake_capture, _gates, _q, _run_row, _scope, _start, finding,
                                       recheck)

PLAN_VISUAL = PLAN_ONE.replace("visual: none", "visual:\n  url: http://localhost:3999/\n  viewports: desktop")
MANUAL = {"OFFICE_JOBS": "manual"}


def _lane_jobs(env, scope, kinds=("converge", "convergence_review", "lane_visual"), status=None):
    rows = _q(env, "SELECT * FROM outbox ORDER BY rowid")
    return [r for r in rows if r["kind"] in kinds and json.loads(r["payload_json"]).get("scope") == scope
            and (status is None or r["status"] == status)]


def _with(env, fn):
    """Run fn(con, run) in one transaction against the newest run."""
    from office import db, state
    con = env.con()
    with db.transaction(con):
        return fn(con, state.get_run(con, _run_row(env)["id"]))


def _next(env):
    """guide.next_action as the stuck state stands: no reconcile, no job kick."""
    from office import guide, state
    con = env.con()
    return guide.next_action(con, state.get_run(con, _run_row(env)["id"]))


def _approved_lane(env):
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    assert _scope(env, "L-T1")["status"] == "approved"


# ------------------------------------------------------------------ #1183: the 3.39.0 repro


def test_1183_reaccepted_visual_owner_gets_a_new_round_with_a_job(env, monkeypatch, tmp_path):
    """Convergence APPROVED + visual RECHECK whose blocking finding no task owns; a contract amendment fixes the
    visual-owning task's capture spec and it is re-accepted. The round it queues raced a member change that queued
    no recomposition: the convergence review job closed its gate stale (scope recomposed) and nothing re-queued it,
    so the lane sat "[reviewing] round 1 review queued" with no outbox job. The reclaim path now recomposes it.

    The amendment, re-acceptance and composition are the real commands. The race itself is simulated: the fake
    harness cannot move a member mid-round, so the test moves the lane's stored key right after the composition."""
    from office import convergence
    _fake_capture(monkeypatch, tmp_path)
    vis = ("EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | renders\n"
           + recheck(finding("U1", where="screens/missing-state.png", what="state not captured", owner="none")))
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}, {"submit": True}],
           convergence_reviewer=[{"reply": APPROVED}] * 3, visual_reviewer=[{"reply": vis}] * 3,
           probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    st = _scope(env, "L-T1")
    assert st["status"] == "attention" and "scope gap" in st["detail"], st
    assert [(g["kind"], g["verdict"]) for g in _q(env, "SELECT kind, verdict FROM gates WHERE subject='lane'")] == [
        ("convergence_review", "APPROVED"), ("visual", "RECHECK")]
    env.write_plan(PLAN_VISUAL.replace("viewports: desktop", "viewports: desktop\n  states: default, empty"))
    env.office("amend", "T1", "--contract", "--", "capture the empty state", check=0)

    real = convergence.job_converge
    raced = []

    def converge_then_member_moves(con, run, job):
        out = real(con, run, job)
        if out.get("status") == "reviewing" and not raced:
            # The race: the lane's accepted set moves on with no recomposition queued for it, before its round's
            # review jobs run (the stored key no longer names the members' accepted revisions).
            raced.append(_scope(env, "L-T1")["commit"])
            raced.append({g["id"] for g in _q(env, "SELECT id FROM gates WHERE subject='lane'")})
            _with(env, lambda c, r: convergence._set_scope(c, r, "L-T1", key="sha256:raced"))
        return out

    monkeypatch.setattr(convergence, "job_converge", converge_then_member_moves)
    env.office("rerun", "T1", "--fresh", check=0)
    assert task_row(env)["status"] == "accepted" and raced
    dropped = [g for g in _q(env, "SELECT * FROM gates WHERE subject='lane' AND input_key=?", (f"L-T1:{raced[0]}",))
               if g["id"] in raced[1]]
    conv = [g for g in dropped if g["kind"] == "convergence_review"]
    assert conv and conv[0]["status"] == "stale" and conv[0]["stale_reason"] == "scope recomposed", dropped
    visual = [g for g in dropped if g["kind"] == "visual"]
    assert visual and visual[0]["status"] == "stale" and visual[0]["verdict"] is None, \
        "the visual job applies the same moved-composition test: no verdict on a composition that moved"
    # Before: the lane stayed reviewing with this stale gate and no job. Now the next reclaim recomposed it and the
    # new round has its review jobs.
    assert _events(env, "convergence.stall"), "the stall is detected and recorded"
    st = _scope(env, "L-T1")
    assert st["key"] != "sha256:raced", st
    # (A recomposition in the same second can reproduce the same commit: the new gates are told apart by id.)
    new = [g for g in _q(env, "SELECT * FROM gates WHERE subject='lane' AND input_key=?", (f"L-T1:{st['commit']}",))
           if g["id"] not in raced[1]]
    assert {g["kind"] for g in new} == {"convergence_review", "visual"}, new
    for g in new:
        assert _q(env, "SELECT 1 FROM outbox WHERE payload_json LIKE ?", (f'%"{g["id"]}"%',)), f"{g['id']} has a job"
    assert not convergence.lane_idle(env.con(), _run_row(env), {"id": "L-T1", "tasks": ["T1"]})
    assert st["round"] == 1 and task_row(env)["status"] == "accepted", "no round spent, nothing reopened"


# ------------------------------------------------------------------ #1554: re-laning accepted tasks

PLAN_TWO_ONE_LANE = PLAN_TWO.replace("scope: calc.py\ndepends: none", "scope: calc.py\nlane: core\ndepends: none").replace(
    "scope: mul.py\ndepends: none", "scope: mul.py\nlane: core\ndepends: none")


def test_1554_relaning_accepted_tasks_queues_the_new_lane_at_once(env):
    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    _start(env, plan=PLAN_TWO, executor=[{"write_by_task": work, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}] * 3)
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    assert _scope(env, "L-T1")["status"] == _scope(env, "L-T2")["status"] == "approved"
    assert PLAN_TWO_ONE_LANE != PLAN_TWO
    env.write_plan(PLAN_TWO_ONE_LANE)
    code, out = env.office("amend", "plan", "--contract", "--", "review both tasks as one lane", env=MANUAL)
    assert code == 0, out
    assert task_row(env, "T1")["status"] == task_row(env, "T2")["status"] == "accepted", out
    queued = _lane_jobs(env, "L-core", kinds=("converge",), status="queued")
    assert queued, "the amendment itself queues the new lane's composition, with no further command"
    assert _scope(env, "L-core")["status"] == "pending"
    assert "lane convergence is running" in _next(env), "a compose job is queued: it is running"
    from office import convergence
    assert convergence.idle_lanes(env.con(), _run_row(env)) == [], "the old one-task lanes are gone, not stuck"
    env.office("resume", check=0)  # inline jobs: the composition runs and its review returns
    assert _scope(env, "L-core")["status"] == "approved"
    assert _gates(env, "convergence_review")[-1]["input_key"].startswith("L-core:")


# ------------------------------------------------------------------ stuck states, detection and recovery


def _stuck(env, state_):
    """Put the approved single lane L-T1 into one stuck state, as left by a lost or never-queued job."""
    from office import convergence

    def make(con, run):
        st = convergence.scope_state(run, "L-T1")
        scope = convergence.find_scope(con, run, "L-T1")
        if state_ == "never-composed":  # #1554: re-laned accepted tasks, no scope state at all
            landing = dict(run["landing"])
            landing["convergence"] = {k: v for k, v in landing["convergence"].items() if k != "L-T1"}
            from office import state as st_mod
            st_mod.update_run(con, run["id"], landing=landing)
        elif state_ == "pending-no-job":  # composition queued, its job lost or deduplicated
            convergence._set_scope(con, run, "L-T1", status="pending", detail="composition queued")
        elif state_ in ("unlaunched", "unlaunched-visual"):  # "round 1 review queued", the gate's job never created
            convergence._set_scope(con, run, "L-T1", status="reviewing", detail="round 1 review queued")
            kind = "visual" if state_ == "unlaunched-visual" else "convergence_review"
            return convergence._new_gate(con, run, scope, convergence._rev("L-T1", st["commit"]), kind, 1, 1)[0]
        elif state_ == "reviewing-no-gate":  # reviewing a composition that has no gate
            convergence._set_scope(con, run, "L-T1", status="reviewing", commit="0" * 40)
        elif state_ == "stale-outside-cycle":  # its gate closed stale, recorded under another cycle
            gid, _ = convergence._new_gate(con, run, scope, convergence._rev("L-T1", st["commit"]),
                                           "convergence_review", 1, 2)
            con.execute("UPDATE gates SET status='stale', stale_reason='scope recomposed' WHERE id=?", (gid,))
            convergence._set_scope(con, run, "L-T1", status="reviewing", detail="round 1 review queued")
        elif state_ == "moved-stale":  # #1183: gate closed stale on a moved composition, nothing re-queued
            gid, _ = convergence._new_gate(con, run, scope, convergence._rev("L-T1", st["commit"]),
                                           "convergence_review", 1, 1)
            con.execute("UPDATE gates SET status='stale', stale_reason='scope recomposed' WHERE id=?", (gid,))
            convergence._set_scope(con, run, "L-T1", status="reviewing", detail="round 1 review queued",
                                   key="sha256:moved")
    return _with(env, make)


STUCK = ["never-composed", "pending-no-job", "unlaunched", "unlaunched-visual", "reviewing-no-gate",
         "stale-outside-cycle", "moved-stale"]
RELAUNCH = {"unlaunched": "convergence_review", "unlaunched-visual": "lane_visual"}


COMMANDS = {"status": ["status"], "resume": ["resume"], "wait": ["wait", "--timeout", "0.2", "--poll", "0.05"]}


@pytest.mark.parametrize("state_", STUCK)
@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_a_stalled_lane_is_requeued_by_the_next_status_resume_or_wait(env, monkeypatch, state_, command):
    """The reclaim path that status, resume and wait run re-queues what the lane is missing: the gate's own job when
    it was never launched, else a composition of the current accepted set."""
    from office import convergence
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    gate = _stuck(env, state_)
    assert not _lane_jobs(env, "L-T1", status="queued")
    env.office(*COMMANDS[command])
    queued = _lane_jobs(env, "L-T1", status="queued")
    assert queued, f"{state_}: {command} re-queued nothing"
    if state_ in RELAUNCH:
        assert [(j["kind"], json.loads(j["payload_json"])["gate_id"]) for j in queued] == [(RELAUNCH[state_], gate)]
    else:
        key = convergence._key(env.con(), _run_row(env), {"id": "L-T1", "tasks": ["T1"]})
        assert [(j["kind"], json.loads(j["payload_json"])["key"]) for j in queued] == [("converge", key)], queued
        if state_ == "moved-stale":
            assert ":again:" in queued[0]["dedup_key"], "the composition already ran in this cycle: not deduplicated"
    assert len(_events(env, "convergence.stall")) == 1
    env.office("status", check=0)
    assert len(_lane_jobs(env, "L-T1", status="queued")) == len(queued), "a queued job is not queued again"
    assert len(_events(env, "convergence.stall")) == 1, "one stall event per stall"
    assert task_row(env)["status"] == "accepted" and _scope(env, "L-T1").get("round", 1) == 1


def test_a_composition_that_keeps_failing_is_blocked_not_looped(env, monkeypatch):
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    _stuck(env, "pending-no-job")
    key = _scope(env, "L-T1")["key"]
    con = env.con()
    con.execute("UPDATE outbox SET status='failed', error='RuntimeError: worktree add failed' WHERE kind='converge'")
    con.execute("UPDATE outbox SET payload_json=? WHERE kind='converge'",
                (json.dumps({"scope": "L-T1", "key": key}),))
    con.commit()
    env.office("status", check=0)
    st = _scope(env, "L-T1")
    assert st["status"] == "blocked" and "worktree add failed" in st["detail"], st
    assert not _lane_jobs(env, "L-T1", status="queued")
    assert "office resume" in _next(env)
    env.office("status", check=0)
    assert _scope(env, "L-T1")["status"] == "blocked" and not _lane_jobs(env, "L-T1", status="queued")
    assert len(_events(env, "convergence.blocked")) == 1 and not _events(env, "convergence.stall"), "no loop"


@pytest.mark.parametrize("state_", STUCK)
def test_next_names_a_recovery_and_never_claims_convergence_is_running(env, monkeypatch, state_):
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    _stuck(env, state_)
    nxt = _next(env)
    assert "lane convergence is running" not in nxt, nxt
    assert "office resume" in nxt and "office review L-T1" in nxt and "office decide L-T1 review" in nxt, nxt


@pytest.mark.parametrize("state_", STUCK)
@pytest.mark.parametrize("command", ["review", "decide"])
def test_each_command_next_names_succeeds_in_every_stuck_state(env, monkeypatch, state_, command):
    """#1183 refusals that now succeed: office review <lane> (was nothing-to-review) and office decide <lane>
    review (was no-decision-pending). Neither reopens a task nor spends a round when no verdict was recorded."""
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    _stuck(env, state_)
    before = _scope(env, "L-T1")
    nxt = _next(env)
    named = {"review": "office review L-T1", "decide": "office decide L-T1 review"}[command]
    assert named in nxt, nxt
    args = ["review", "L-T1"] if command == "review" else ["decide", "L-T1", "review", "--quote", "review it again"]
    code, out = env.office(*args)
    assert code == 0, out
    assert _lane_jobs(env, "L-T1", kinds=("converge",), status="queued"), out
    st = _scope(env, "L-T1")
    assert st["status"] == "pending" and st.get("round", 1) == before.get("round", 1)
    assert st.get("cycle", 1) == before.get("cycle", 1), "no new cycle: no verdict was recorded"
    assert task_row(env)["status"] == "accepted"
    assert not [g for g in _q(env, "SELECT * FROM gates WHERE subject='lane' AND status='queued'")
                if not _q(env, "SELECT 1 FROM outbox WHERE payload_json LIKE ?", (f'%"{g["id"]}"%',))], \
        "no queued gate is left without a job"
    nxt = _next(env)
    assert "lane convergence is running" in nxt, nxt


def test_decide_review_still_refuses_a_lane_that_is_live_or_settled(env, monkeypatch):
    _approved_lane(env)
    code, out = env.office("decide", "L-T1", "review", "--quote", "again")
    assert code == 4 and "no-decision-pending" in out, out
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    _stuck(env, "pending-no-job")
    env.office("status", check=0)  # re-queued: a compose job is live
    code, out = env.office("decide", "L-T1", "review", "--quote", "again")
    assert code == 4 and "no-decision-pending" in out, out
    code, out = env.office("review", "L-T1")
    assert code == 4 and "nothing-to-review" in out, out



def test_a_live_review_is_never_treated_as_stalled(env, monkeypatch):
    """A running lane gate whose reviewer's supervise job is queued is live: nothing is re-queued, next: says
    convergence is running, and both recovery commands refuse until that owner is gone."""
    from office import convergence, state
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")

    def live(con, run):
        st = convergence.scope_state(run, "L-T1")
        scope = convergence.find_scope(con, run, "L-T1")
        gid, _ = convergence._new_gate(con, run, scope, convergence._rev("L-T1", st["commit"]), "convergence_review", 1, 1)
        con.execute("UPDATE gates SET status='running' WHERE id=?", (gid,))
        state.enqueue(con, run, "review_supervise", {"gate_id": gid, "dispatch_id": "Dfake"}, dedup_key=f"sup:{gid}")
        convergence._set_scope(con, run, "L-T1", status="reviewing", detail="round 1 review queued")
    _with(env, live)
    env.office("status", check=0)
    assert not _events(env, "convergence.stall") and not _lane_jobs(env, "L-T1", status="queued")
    assert "lane convergence is running" in _next(env)
    code, out = env.office("decide", "L-T1", "review", "--quote", "again")
    assert code == 4 and "no-decision-pending" in out, out
    code, out = env.office("review", "L-T1")
    assert code == 4 and "nothing-to-review" in out, out
    # Once its owner is gone the same lane is stalled, and the recovery the next line names works.
    con = env.con()
    con.execute("UPDATE outbox SET status='done' WHERE kind='review_supervise'")
    con.commit()
    assert "lane convergence is running" not in _next(env)
    code, out = env.office("decide", "L-T1", "review", "--quote", "again")
    assert code == 0, out


def test_a_claimed_compose_is_live(env, monkeypatch):
    from office import convergence
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    _stuck(env, "pending-no-job")
    _with(env, lambda con, run: convergence.state.enqueue(
        con, run, "converge", {"scope": "L-T1", "key": convergence._key(con, run, convergence.find_scope(con, run, "L-T1"))},
        dedup_key="converge:claimed"))
    con = env.con()
    con.execute("UPDATE outbox SET status='claimed' WHERE dedup_key='converge:claimed'")
    con.commit()
    assert not convergence.lane_idle(con, _run_row(env), {"id": "L-T1", "tasks": ["T1"]})
    assert not convergence.stall(con, _run_row(env), {"id": "L-T1", "tasks": ["T1"]})


def test_recomposing_closes_a_running_gate_nothing_owns(env, monkeypatch):
    """A running lane gate whose job ended without settling it (#1022) would later be settled UNAVAILABLE on top of
    the recomposition queued by office decide <lane> review: the recomposition closes it first."""
    from office import convergence, state
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")

    def orphan(con, run):
        st = convergence.scope_state(run, "L-T1")
        scope = convergence.find_scope(con, run, "L-T1")
        gid, _ = convergence._new_gate(con, run, scope, convergence._rev("L-T1", st["commit"]), "convergence_review", 1, 1)
        con.execute("UPDATE gates SET status='running' WHERE id=?", (gid,))
        jid = state.enqueue(con, run, "convergence_review", {"gate_id": gid, "scope": "L-T1"}, dedup_key=f"x:{gid}")
        con.execute("UPDATE outbox SET status='done' WHERE id=?", (jid,))
        convergence._set_scope(con, run, "L-T1", status="reviewing", detail="round 1 review queued")
        return gid
    gid = _with(env, orphan)
    code, out = env.office("decide", "L-T1", "review", "--quote", "review it again")
    assert code == 0, out
    assert _q(env, "SELECT status FROM gates WHERE id=?", (gid,))[0]["status"] == "stale"
    env.office("status", check=0)
    assert _scope(env, "L-T1")["status"] == "pending", "not settled UNAVAILABLE on top of the queued recomposition"
