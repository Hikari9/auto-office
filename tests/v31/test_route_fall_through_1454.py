"""#1454 R4: planned routes out on quota, usage limit or outage fall through to the next allowed rung with no route
question; every allowed rung benched makes the task wait for the earliest expiry and resume on its own.

Unit tier. The same isolated Office home and scripted fake harness as the #845 suite: a real runs.db and the real
dispatch, routing, jobs and guide modules. No model is called.
"""
import json
from datetime import datetime, timedelta, timezone

from test_discovery_dispatch import Cold, cold, launched  # noqa: F401 (cold is a fixture)
from test_issue_845_user_allow import events, fail, plain  # noqa: F401 (plain is a fixture)

from office import adapters, db, dispatch, guide, jobs, routing, state
from office.util import now_iso

PAST = "2000-01-01T00:00:00+00:00"


def run(env):
    return state.get_run(env.con, "run-A")


def bench(env, key, *, hours=1):
    """One route_cooldowns row, as a usage-limit or quota wall writes it (#1501)."""
    now = datetime.now(timezone.utc)
    with db.transaction(env.con):
        env.con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(route) DO UPDATE SET expires_at=excluded.expires_at, updated_at=excluded.updated_at",
                        (key, (now + timedelta(hours=hours)).isoformat(), now.isoformat()))


def bench_every_harness(env, **kw):
    for harness in adapters.load_all():
        bench(env, routing.harness_demotion_key(harness), **kw)


def lapse(env):
    """Every bench and every queued wait comes due now, as the clock would have it."""
    with db.transaction(env.con):
        env.con.execute("UPDATE route_cooldowns SET expires_at=?", (PAST,))
        env.con.execute("UPDATE outbox SET not_before=? WHERE status='queued'", (PAST,))


def queued(env, kind):
    return [dict(r) for r in env.con.execute("SELECT * FROM outbox WHERE kind=? AND status='queued'", (kind,))]


def plan_with(monkeypatch, primary, fallbacks=()):
    monkeypatch.setattr(dispatch, "_planned_slate", lambda con, run_, tid: {
        "primary": primary, "fallbacks": list(fallbacks), "chooser": "router", "audit_id": None, "decision_hash": "h"})


# ------------------------------------------------------------------ planned routes out: fall through

def test_planned_routes_that_are_out_fall_through_to_the_next_rung_and_log_route_fallback(plain, monkeypatch):
    top = plain.decide(role="executor")["selected"]
    key = routing.demotion_key(*routing.CANDIDATE_ID_RE.match(top).group("harness", "model", "effort"))
    bench(plain, key)
    plan_with(monkeypatch, top)

    result = plain.dispatch("T1")

    (d,) = plain.dispatches()
    assert d["triple"] != top and d["status"] == "launching"
    assert "fell through to the next allowed rung" in "\n".join(result.lines)
    [fell] = events(plain, "route.fallback")
    payload = json.loads(fell["payload_json"])
    assert payload["before"] == top and payload["after"] == d["triple"] and payload["kind"] in ("quota", "unavailable")
    assert not events(plain, "task.blocked") and not queued(plain, "route_wait")
    assert state.get_task(plain.con, "run-A", "T1")["status"] == "launching"


def test_a_slate_that_is_out_for_a_reason_no_bench_explains_still_refuses_without_a_route_menu(plain, monkeypatch):
    monkeypatch.setattr(dispatch, "planned_route", lambda *a, **k: {
        "status": "slate_exhausted", "selected": None, "rejected": [{"candidate": "x", "category": "role-deny"}],
        "fallbacks_taken": [{"route": "x", "reason": "denied"}]})
    try:
        plain.dispatch("T1")
    except state.Refused as refused:
        assert refused.category == "no-route"
        assert "--reroute" not in (refused.next_step or "") and "office inspect route T1" in refused.next_step
    else:
        raise AssertionError("a deny is not a wait: dispatch must refuse")
    assert not queued(plain, "route_wait")


# ------------------------------------------------------------------ every allowed rung benched: wait and resume

def test_every_rung_benched_makes_dispatch_wait_and_it_resumes_on_its_own_when_a_bench_expires(plain):
    bench_every_harness(plain)

    result = plain.dispatch("T1")

    assert plain.dispatches() == []
    assert state.get_task(plain.con, "run-A", "T1")["status"] == "planned"
    assert "waits for a route" in "\n".join(result.lines) and "No action needed" in "\n".join(result.lines)
    [wait] = queued(plain, "route_wait")
    now = datetime.now(timezone.utc)
    assert now < datetime.fromisoformat(wait["not_before"]) <= now + dispatch.BENCH_RECHECK + timedelta(seconds=5)
    [waiting] = events(plain, "route.waiting")
    assert "benched" in waiting["summary"] and not events(plain, "task.blocked")

    assert jobs.run_pending(plain.con, "run-A") == 0  # not due: the wait does not spin
    assert plain.dispatches() == []

    plain.dispatch("T1")  # asking again queues nothing new
    assert len(queued(plain, "route_wait")) == 1 and len(events(plain, "route.waiting")) == 1

    lapse(plain)
    assert jobs.run_pending(plain.con, "run-A") >= 1  # the wait, then the launch it queued
    (d,) = plain.dispatches()
    assert d["task_id"] == "T1"
    assert state.get_task(plain.con, "run-A", "T1")["current_dispatch_id"] == d["id"]
    assert not queued(plain, "route_wait")


def test_a_wait_that_finds_the_rungs_still_benched_waits_again(plain):
    bench_every_harness(plain, hours=3)
    plain.dispatch("T1")
    with db.transaction(plain.con):
        plain.con.execute("UPDATE outbox SET not_before=? WHERE status='queued'", (PAST,))
    assert jobs.run_pending(plain.con, "run-A") == 1  # the job ran, routed again and found every rung still benched
    assert plain.dispatches() == []
    [again] = queued(plain, "route_wait")
    assert again["not_before"] > now_iso()
    assert state.get_task(plain.con, "run-A", "T1")["status"] == "planned"


def test_a_wait_ending_in_a_refusal_returns_the_task_to_ready_with_a_notice(plain):
    bench_every_harness(plain)
    plain.dispatch("T1")
    [wait] = queued(plain, "route_wait")
    job = state.get_job(plain.con, wait["id"])
    with db.transaction(plain.con):
        jobs.on_permanent_failure(plain.con, run(plain), job, "scheduler-paused: T1 is paused")
    assert state.get_task(plain.con, "run-A", "T1")["status"] == "planned"
    [ended] = events(plain, "route.wait_ended")
    assert "office dispatch T1" in ended["summary"]


def test_a_runtime_failure_with_every_rung_benched_waits_then_falls_back(plain):
    plain.dispatch("T1")
    (d,) = plain.dispatches()
    fail(plain, d, "error: unknown model 'x' for this account")
    bench_every_harness(plain)
    [job] = queued(plain, "route_fallback")

    assert jobs.execute(plain.con, job["id"]) == 0

    assert len(plain.dispatches()) == 1 and not events(plain, "task.blocked")
    assert state.get_task(plain.con, "run-A", "T1")["status"] in ("running", "launching")
    [wait] = queued(plain, "route_fallback")
    assert wait["id"] != job["id"] and wait["not_before"] > now_iso()
    assert len(events(plain, "route.waiting")) == 1

    lapse(plain)
    assert jobs.run_pending(plain.con, "run-A") >= 1
    first, second = plain.dispatches()
    assert state.get_task(plain.con, "run-A", "T1")["current_dispatch_id"] == second["id"]
    assert events(plain, "route.fallback") and not events(plain, "task.blocked")


def test_bench_wait_is_only_for_benches(plain):
    assert dispatch.bench_wait(plain.con, {"status": "selected"}) is None
    assert dispatch.bench_wait(plain.con, None) is None
    assert dispatch.bench_wait(plain.con, {"status": "no_qualifying_candidate",
                                           "rejected": [{"candidate": "x", "category": "role-deny"}]}) is None
    bench(plain, "codex/gpt-6-luna", hours=2)
    wake = dispatch.bench_wait(plain.con, {"status": "no_qualifying_candidate",
                                           "rejected": [{"candidate": "x", "category": "rate-limited"}]})
    assert datetime.now(timezone.utc) < wake <= datetime.now(timezone.utc) + dispatch.BENCH_RECHECK


def test_bench_wait_ignores_benches_of_other_routes(plain):
    bench(plain, "claude/opus", hours=0.05)  # unrelated, expires in 3 minutes
    bench(plain, "codex/gpt-6-luna", hours=2)
    own = {"status": "no_qualifying_candidate",
           "rejected": [{"candidate": "codex@1/gpt-6-luna@high", "category": "rate-limited"}]}
    wake = dispatch.bench_wait(plain.con, own)
    assert wake >= datetime.now(timezone.utc) + timedelta(minutes=9)  # the recheck cap, not the 3-minute bench
    other = {"status": "no_qualifying_candidate",
             "rejected": [{"candidate": "claude@2/opus@high", "category": "rate-limited"}]}
    assert dispatch.bench_wait(plain.con, other) < datetime.now(timezone.utc) + timedelta(minutes=4)


# ------------------------------------------------------------------ status says nothing to decide

def test_status_next_says_no_action_while_a_task_waits_for_a_route(env):
    from test_adaptive_dispatch import EXTERNAL, _approve
    _approve(env)
    con = env.con()
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    for harness in adapters.load_all():
        con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?)",
                    (routing.harness_demotion_key(harness), expires, now_iso()))
    con.commit()
    code, out = env.office("dispatch", "T1", env=EXTERNAL)
    assert code == 0 and "T1 waits for a route" in out and "No action needed" in out, out
    code, out = env.office("status")
    nxt = out.splitlines()[-1]
    assert "no action; T1 waits for a benched route and launches on its own" in nxt, out
    assert "choose execution strategy" not in out and "--reroute" not in out, out
    assert con.execute("SELECT COUNT(*) FROM outbox WHERE kind='route_wait'").fetchone()[0] == 1


# ------------------------------------------------------------------ declared routes are benched like any other

def test_a_declared_route_with_a_live_bench_is_refused_by_the_requalification_not_retried(plain):
    from test_route_discovery_consumer_contract import SOL
    quote = f"Use codex/{SOL}@medium for this task."
    dispatch.dispatch(plain.con, run(plain), ["T1"], as_model=f"codex/{SOL}@medium", quote=quote)
    task = state.get_task(plain.con, "run-A", "T1")
    route = state.recorded_route(task)
    assert dispatch.qualify_recorded_route(plain.con, run(plain), task, route, observe=True)["selected"]
    cand = route["candidate"]
    bench(plain, routing.demotion_key(cand["harness"], cand.get("invocation_model_id") or cand["model_id"],
                                      cand["effort"]))
    try:
        dispatch.qualify_recorded_route(plain.con, run(plain), task, route, observe=True)
    except state.Refused as refused:
        assert refused.category == "route-unavailable" and "benched until" in refused.message
    else:
        raise AssertionError("a benched declared route must not qualify")


def test_a_resume_cannot_leave_its_route_so_it_keeps_the_refusal_while_a_fresh_rerun_falls_through(plain):
    from office import rerun
    plain.dispatch("T1")
    task = state.get_task(plain.con, "run-A", "T1")
    route = state.recorded_route(task)
    cand = route["candidate"]
    bench(plain, routing.demotion_key(cand["harness"], cand.get("invocation_model_id") or cand["model_id"],
                                      cand["effort"]))
    parent = {"route": route, "triple": routing.candidate_id(cand)}
    try:
        rerun._reused_route(plain.con, run(plain), task, parent, route, fall_through=False)
    except state.Refused as refused:
        assert refused.category == "route-unavailable" and "--reroute" not in (refused.next_step or "")
    else:
        raise AssertionError("a resume keeps the refusal")
    moved = rerun._reused_route(plain.con, run(plain), task, parent, route, fall_through=True)
    assert moved["selected"] != routing.candidate_id(cand) and moved["route_source"] == "fallback"
    assert moved["fallbacks_taken"][0]["route"] == routing.candidate_id(cand)


# ------------------------------------------------------------------ what a wait must not do

def test_a_task_stacked_after_a_waiting_task_does_not_start_without_it(plain):
    bench_every_harness(plain)
    result = plain.dispatch("T1", "T2")
    assert plain.dispatches() == []
    assert [json.loads(j["payload_json"])["task_id"] for j in queued(plain, "route_wait")] == ["T1"]
    assert "T2 not started: it stacks after T1, which waits for a route" in "\n".join(result.lines)
    assert state.get_task(plain.con, "run-A", "T2")["status"] == "planned"


def test_an_explicit_route_is_refused_not_deferred_to_a_different_route(plain):
    top = plain.decide(role="executor")  # the route the orchestrator will name
    c = top["candidate"]
    bench(plain, routing.demotion_key(c["harness"], c.get("invocation_model_id") or c["model_id"], c["effort"]))
    blocked = plain.decide(role="executor", exact=top["selected"])
    assert dispatch.bench_wait(plain.con, blocked) is not None  # the same decision makes an unnamed dispatch wait
    try:
        dispatch.dispatch(plain.con, run(plain), ["T1"], as_model=f"{c['harness']}/{c['model_id']}@{c['effort']}")
    except state.Refused as refused:
        assert refused.category == "no-route"
    else:
        raise AssertionError("a named route that cannot run must refuse, not wait for some other route")
    assert not queued(plain, "route_wait") and plain.dispatches() == []