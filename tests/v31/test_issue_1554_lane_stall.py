"""#1554, #1183 (comment 7609427203): a queued lane review round always has a job, or the next office command
re-queues it, and next: names only recovery commands that succeed.

Reviewers are scripted fake harnesses; jobs run inline unless a test sets OFFICE_JOBS=manual to hold them.
"""
from __future__ import annotations

import json
import re

import pytest

from conftest import GOOD_ADD, GOOD_MUL, PLAN_TWO, task_row
from test_convergence_contract import (APPROVED, _events, _fake_capture, _gates, _q, _run_row, _scope, _start, finding,
                                       recheck)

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


PLAN_TWO_CORE = PLAN_TWO.replace("scope: calc.py\ndepends: none", "scope: calc.py\nlane: core\ndepends: none")
PLAN_TWO_ONE_LANE = PLAN_TWO_CORE.replace("scope: mul.py\ndepends: none", "scope: mul.py\nlane: core\ndepends: none")


def test_1183_reaccepted_visual_owner_gets_a_new_round_with_a_job(env, monkeypatch, tmp_path):
    """Hold the queued review while another acceptance moves the lane and the visual task is paused.

    Only the planner's temporary pause is staged directly. The visual amendment, both submissions, the stale
    gate check and the restoration of the visual task's existing acceptance use the runtime paths.
    """
    from office import amend, jobs, state

    _fake_capture(monkeypatch, tmp_path)
    plan = PLAN_TWO_ONE_LANE.replace("visual: none", "visual:\n  url: http://localhost:3999/\n  viewports: desktop", 1)
    scope = "L-core"
    vis = ("EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | renders\n"
           + recheck(finding("U1", where="screens/missing-state.png", what="state not captured", owner="none"),
                     finding("U2", where="screens/empty-state.png", what="empty state not captured", owner="none")))
    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    _start(env, plan=plan, executor=[{"write_by_task": work, "submit": True}] * 2
           + [{"ack": aid, "submit": True} for aid in ("A1", "A2")],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"reply": vis}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    env.office("dispatch", "T2", "--as", "claude/claude-opus-5-5@medium", check=0)
    assert _scope(env, scope)["status"] == "attention"
    assert [g["verdict"] for g in _gates(env, "convergence_review")] == ["APPROVED"]
    assert [g["verdict"] for g in _gates(env, "visual")] == ["RECHECK"]
    assert len(_q(env, "SELECT id FROM findings WHERE scope=? AND state='open' AND task_id IS NULL", (scope,))) == 2

    old_rev = task_row(env, "T1")["accepted_revision_id"]
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    env.write_plan(plan.replace("viewports: desktop", "viewports: desktop\n  states: default, empty"))
    env.office("amend", "T1", "--contract", "--", "capture the empty state", check=0)
    con = env.con()
    run_id = _run_row(env)["id"]
    review_kinds = ("convergence_review", "lane_visual")
    for _ in range(30):
        if _lane_jobs(env, scope, kinds=review_kinds, status="queued"):
            break
        assert jobs.run_pending(con, run_id, limit=1) == 1, "the amended task stopped before queuing a review"
    queued = _lane_jobs(env, scope, kinds=review_kinds, status="queued")
    assert {j["kind"] for j in queued} == set(review_kinds)
    accepted = task_row(env, "T1")
    assert accepted["status"] == "accepted" and accepted["accepted_revision_id"] != old_rev

    # Model the contract planner's pause across the other member's acceptance and review completion.
    _with(env, lambda c, r: state.update_task(c, r["id"], "T1", status="paused",
                                             pause_reason="contract amendment in flight"))
    other_rev = task_row(env, "T2")["accepted_revision_id"]
    env.office("amend", "T2", "--", "rerun after checking multiplication", check=0)
    jobs.run_pending(con, run_id)
    assert task_row(env, "T2")["accepted_revision_id"] != other_rev
    for job in queued:
        gate_id = json.loads(job["payload_json"])["gate_id"]
        gate = _q(env, "SELECT status, stale_reason, verdict FROM gates WHERE id=?", (gate_id,))[0]
        assert gate == {"status": "stale", "stale_reason": "scope recomposed", "verdict": None}
    before = _scope(env, scope)
    assert before["status"] == "reviewing" and not _lane_jobs(env, scope, status="queued")
    _with(env, amend._resume_amendment_pauses)
    assert task_row(env, "T1")["accepted_revision_id"] == accepted["accepted_revision_id"]
    assert task_row(env, "T1")["status"] == task_row(env, "T2")["status"] == "accepted"

    env.office("status", check=0)
    assert _events(env, "convergence.stall")
    assert _lane_jobs(env, scope, kinds=("converge",), status="queued")
    after = _scope(env, scope)
    assert after["key"] != before["key"]
    assert (after["cycle"], after["round"]) == (before["cycle"], before["round"])


# ------------------------------------------------------------------ #1554: re-laning accepted tasks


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


@pytest.mark.parametrize("status", ["approved", "waived", "stale_waiver"])
def test_relaning_existing_lane_queues_review_unless_held_by_stale_waiver(env, status):
    from office import convergence

    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    _start(env, plan=PLAN_TWO_CORE, executor=[{"write_by_task": work, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    _with(env, lambda con, run: convergence._set_scope(con, run, "L-core", status=status))

    env.write_plan(PLAN_TWO_ONE_LANE)
    env.office("amend", "plan", "--contract", "--", "review both tasks as one lane", env=MANUAL, check=0)
    if status != "approved":
        env.office("status", check=0, env=MANUAL)
        assert _scope(env, "L-core")["status"] in ("waived", "stale_waiver")
        assert "office decide L-core review" in _next(env)
        assert not _lane_jobs(env, "L-core", status="queued")
        env.office("decide", "L-core", "review", "--quote", "Authorize fresh review", env=MANUAL, check=0)

    assert _lane_jobs(env, "L-core", kinds=("converge",), status="queued")
    assert task_row(env, "T1")["status"] == task_row(env, "T2")["status"] == "accepted"


def test_inflight_compose_cannot_publish_after_relaning(env, monkeypatch):
    from office import convergence, jobs, state

    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    _start(env, plan=PLAN_TWO_CORE, executor=[{"write_by_task": work, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    monkeypatch.setenv("OFFICE_JOBS", "manual")

    def queue_original(con, run):
        previous = convergence.scope_state(run, "L-core")
        key = previous["key"]
        convergence._set_scope(con, run, "L-core", status="pending", carry_from=None)
        return state.enqueue(con, run, "converge", {"scope": "L-core", "key": key}, dedup_key="compose-old-members")

    job = _with(env, queue_original)
    original_compose = convergence._compose
    gates_before = len(_gates(env, "convergence_review"))

    def relane_before_publish(con, run, scope):
        old_composition = original_compose(con, run, scope)
        env.write_plan(PLAN_TWO_ONE_LANE)
        env.office("amend", "plan", "--contract", "--", "review both tasks together", check=0)
        assert not _lane_jobs(env, "L-core", kinds=("converge",), status="queued")
        return old_composition

    with monkeypatch.context() as patch:
        patch.setattr(convergence, "_compose", relane_before_publish)
        assert jobs.execute(env.con(), job) == 0
    assert len(_gates(env, "convergence_review")) == gates_before
    assert json.loads(_q(env, "SELECT result_json FROM outbox WHERE id=?", (job,))[0]["result_json"]) == {
        "skipped": "scope changed while composing"
    }

    env.office("status", check=0)
    assert _lane_jobs(env, "L-core", kinds=("converge",), status="queued")
    env.office("resume", env={"OFFICE_JOBS": "inline"}, check=0)
    assert json.loads(_gates(env, "convergence_review")[-1]["members_json"]) == ["T1", "T2"]


# ------------------------------------------------------------------ #1767: removing a task from an approved run


@pytest.mark.parametrize("carry", ["true", "false"])
def test_1767_removing_a_task_queues_integration_for_the_approved_rest(env, carry):
    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    _start(env, plan=PLAN_TWO, extra=("--set", f"review.rebase_carry={carry}"),
           executor=[{"write_by_task": work, "submit": True}], convergence_reviewer=[{"reply": APPROVED}] * 3)
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    assert _scope(env, "L-T1")["status"] == _scope(env, "L-T2")["status"] == "approved"
    before = len(_q(env, "SELECT 1 FROM outbox WHERE kind='integrate'"))
    head, _, rest = PLAN_TWO.partition("### T1:")
    env.write_plan(head + "### T2:" + rest.partition("### T2:")[2])

    env.office("amend", "plan", "--contract", "--", "remove the add task", check=0)

    assert (task_row(env, "T1")["status"], task_row(env, "T2")["status"]) == ("cancelled", "accepted")
    assert len(_gates(env, "convergence_review")) == 2, "the approved lane is not reviewed again"
    assert len(_q(env, "SELECT 1 FROM outbox WHERE kind='integrate'")) == before + 1
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"


def test_1767_a_check_nobody_queued_is_not_called_running_and_resume_queues_it(env):
    work = {"T1": {"calc.py": GOOD_ADD}}
    _start(env, executor=[{"write_by_task": work, "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)

    def lose(con, run):  # as a run left it that lost the job before this fix
        from office import state
        con.execute("DELETE FROM outbox WHERE kind='integrate'")
        state.update_run(con, run["id"], landing={k: v for k, v in run["landing"].items() if k != "integration"})
    _with(env, lose)
    assert "nothing is running it" in _next(env) and "office resume" in _next(env)
    env.office("resume", env=MANUAL, check=0)
    assert _next(env) == "no action; integration verification is running"
    env.office("resume", check=0)
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"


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
        elif state_ in ("stale-outside-cycle", "dropped"):
            cycle = 2 if state_ == "stale-outside-cycle" else 1
            gid, _ = convergence._new_gate(con, run, scope, convergence._rev("L-T1", st["commit"]),
                                           "convergence_review", 1, cycle)
            con.execute("UPDATE gates SET status='stale', stale_reason='scope recomposed' WHERE id=?", (gid,))
            convergence._set_scope(con, run, "L-T1", status="reviewing", detail="round 1 review queued")
        elif state_ == "reviewing-done":
            convergence._set_scope(con, run, "L-T1", status="reviewing", detail="round 1 review queued")
        elif state_ == "moved-stale":  # #1183: gate closed stale on a moved composition, nothing re-queued
            gid, _ = convergence._new_gate(con, run, scope, convergence._rev("L-T1", st["commit"]),
                                           "convergence_review", 1, 1)
            con.execute("UPDATE gates SET status='stale', stale_reason='scope recomposed' WHERE id=?", (gid,))
            convergence._set_scope(con, run, "L-T1", status="reviewing", detail="round 1 review queued",
                                   key="sha256:moved")
    return _with(env, make)


STUCK = ["never-composed", "pending-no-job", "unlaunched", "unlaunched-visual", "reviewing-no-gate", "reviewing-done",
         "stale-outside-cycle", "moved-stale"]
RELAUNCH = {"unlaunched": "convergence_review", "unlaunched-visual": "lane_visual"}


COMMANDS = {"status": ["status"], "resume": ["resume"], "wait": ["wait", "--timeout", "0.2", "--poll", "0.05"]}


def test_dropped_current_review_reports_one_stall_with_working_recovery(env):
    _approved_lane(env)
    _stuck(env, "dropped")
    before = _scope(env, "L-T1")
    env.office("status", env=MANUAL, check=0)
    env.office("status", env=MANUAL, check=0)
    events = _events(env, "convergence.stall")
    assert len(events) == 1 and "next: office review L-T1" in events[0]["summary"]
    assert "office review L-T1" in _next(env)
    env.office("review", "L-T1", env=MANUAL, check=0)
    assert _lane_jobs(env, "L-T1", kinds=("convergence_review",), status="queued")
    after = _scope(env, "L-T1")
    assert (after["commit"], after["cycle"], after["round"]) == (before["commit"], before["cycle"], before["round"])


def test_stale_waiver_refusal_waits_for_reopened_member_instead_of_offering_decide(env):
    from office import state

    _approved_lane(env)
    _with(env, lambda con, run: state.update_task(con, run["id"], "T1", status="changes_required"))
    code, out = env.office("approve", "waive", "L-T1:convergence", "--quote", "accept the review", env=MANUAL)
    assert code == 4 and "stale-composition" in out, out
    assert "next: office status" in out and "office decide L-T1 review" not in out, out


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


def test_1682_a_lane_held_for_a_defect_reports_no_requeue_until_the_defect_is_answered(env, monkeypatch):
    from office import raising, state
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    _stuck(env, "moved-stale")
    dispatch = task_row(env)["current_dispatch_id"]
    seq = _with(env, lambda con, run: state.emit(con, run, raising.RAISED, "T1 reported outside its scope: x", audience="orchestrator",
                                                 task_id="T1", dispatch_id=dispatch, payload={
                                                     "kind": raising.DEFECT, "text": "x", "files": ["README.md"], "dedup": "d"}))
    for _ in range(3):
        env.office("status", check=0)
    assert not _events(env, "convergence.stall") and not _lane_jobs(env, "L-T1", status="queued")
    env.office("answer", f"defect:{seq}", "--", "dismissed: not real", check=0)
    env.office("status", check=0)
    assert len(_lane_jobs(env, "L-T1", status="queued")) == 1, "the answer lets the lane go on"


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
    if command == "review":
        args = ["review", "L-T1:visual" if state_ == "unlaunched-visual" else "L-T1"]
    else:
        args = ["decide", "L-T1", "review", "--quote", "review it again"]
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
