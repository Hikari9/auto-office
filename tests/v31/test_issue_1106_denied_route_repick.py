"""#1106 H3: a reused executor route that a user deny now rejects is dropped and the rerun
routes from the approved plan; `amend route --auto` clears a stale reroute on the parent
dispatch; status names the route the next rerun will actually take."""
import json
import re
from datetime import datetime, timezone

from office import amend, candidates, dispatch, route_override, routecmd, routing, state
from conftest import start_inline
from test_adaptive_dispatch import (
    EXTERNAL, FB1, PRIMARY as SHARED_PRIMARY, PLANNED as SHARED_PLANNED, _approve as _approve_shared, _quota,
)

# Preserve legacy reroute mechanics with a primary that has no model-size restriction.
PRIMARY = "claude/claude-sonnet-5-5@high"
PLANNED = SHARED_PLANNED.replace(SHARED_PRIMARY, PRIMARY, 1)
CLAUDE = "claude@1/claude-sonnet-5-5@high"
FALLBACK = "codex@1/gpt-6-astra@low"  # FB1 in the planned slate, after the claude primary


def _approve(env, plan=PLANNED, gear=None):
    return _approve_shared(env, plan=plan, gear=gear)


def _denials(env):
    rows = env.con().execute("SELECT payload_json FROM events WHERE kind='route.changed' ORDER BY seq").fetchall()
    return [c for c in (json.loads(r[0]) for r in rows) if c["kind"] == "denied"]


def _triple(env):
    return env.con().execute("SELECT triple FROM dispatches WHERE task_id='T1' ORDER BY started_at DESC").fetchone()[0]


def _route(triple):
    """`harness@major/model@effort` as the `harness/model@effort` form `office route policy` takes."""
    return triple.split("@", 1)[0] + "/" + triple.split("/", 1)[1]


def _end_round(env):
    """The live dispatch ends and the task waits for a rerun, as after a review round."""
    con = env.con()
    con.execute("UPDATE dispatches SET status='ended', ended_at=? WHERE task_id='T1' AND ended_at IS NULL",
                (datetime.now(timezone.utc).isoformat(),))
    con.execute("UPDATE tasks SET status='changes_required' WHERE id='T1'")
    con.commit()


def _orchestrator_reroute(env, gear=None):
    """The plan primary dispatches, then `--reroute` moves the rerun off claude (spent) onto a codex
    route picked from current evidence. Returns that route's triple; the pick itself varies by run.
    `gear` pins a run-gear-1 run, where size-scoped policy rules apply; by default the run is legacy-pinned."""
    if gear:
        env.trust()
        start_inline(env, plan=PLANNED, gear=gear)
        env.office("approve", "plan", "--quote", "approved", check=0)
    else:
        _approve(env)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    _end_round(env)
    code, out = env.office("rerun", "T1", "--fresh", "--reroute", env=_quota(env, claude=1))
    assert code == 0 and not _triple(env).startswith("claude@"), out
    rerouted = _triple(env)
    _end_round(env)
    return rerouted


def test_a_denied_orchestrator_reroute_is_dropped_and_the_rerun_repicks_the_plan(env):
    rerouted = _orchestrator_reroute(env)
    routecmd.change("deny", role="executor", route=_route(rerouted))
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == CLAUDE, out
    (change,) = _denials(env)
    assert (change["before"], change["after"], change["actor"]) == (rerouted, CLAUDE, "office"), change
    assert "deny" in change["reason"] and change["task_id"] == "T1" and change["stage"] == "executor"


def test_a_denied_declared_pin_is_dropped_by_a_rerun_and_the_rerun_repicks_the_plan(env):
    _approve(env)
    code, out = env.office("amend", "route", "T1", "--as", FB1, "--quote", "use astra here")
    assert code == 0, out
    env.office("dispatch", "T1", env=_quota(env), check=0)
    _end_round(env)
    routecmd.change("deny", role="executor", route=FB1)
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == CLAUDE, out
    (change,) = _denials(env)
    assert (change["before"], change["after"]) == ("codex@1/gpt-6-astra@low", CLAUDE), change


def test_status_names_the_planned_route_a_denied_declared_pin_gives_way_to(env):
    _approve(env)
    code, out = env.office("amend", "route", "T1", "--as", FB1, "--quote", "use astra here")
    assert code == 0, out
    env.office("dispatch", "T1", env=_quota(env), check=0)
    _end_round(env)
    routecmd.change("deny", role="executor", route=FB1)
    code, out = env.office("status")
    assert f"routes: T1 {CLAUDE} (planned)" in out, out
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == CLAUDE, out


def test_status_names_the_eligible_fallback_a_denied_slate_primary_gives_way_to(env):
    """F6 (#1106): the reused route is the approved slate primary, a user deny now rejects it, and a planned
    fallback stays eligible. Status names the fallback the rerun launches and never the denied primary."""
    _approve(env)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    assert _triple(env) == CLAUDE, _triple(env)
    _end_round(env)
    routecmd.change("deny", role="executor", route=PRIMARY)
    code, out = env.office("status")
    assert f"routes: T1 {FALLBACK} (planned) [{CLAUDE} skipped:" in out, out
    assert f"routes: T1 {CLAUDE} (planned" not in out, out
    code, out = env.office("rerun", "T1", "--fresh", env=_quota(env))
    assert code == 0 and _triple(env) == FALLBACK, out
    (change,) = _denials(env)
    assert (change["before"], change["after"]) == (CLAUDE, FALLBACK), change


def test_auto_clears_a_stale_reroute_on_the_parent_and_the_rerun_routes_from_the_plan(env):
    rerouted = _orchestrator_reroute(env)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "back to automatic")
    assert code == 0 and f"T1 route {rerouted} -> automatic ({CLAUDE} planned)" in out, out
    code, out = env.office("status")
    assert f"routes: T1 {CLAUDE} (planned)" in out, out
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == CLAUDE, out


def test_auto_still_refuses_a_task_that_routes_automatically_with_no_stale_reroute(env):
    _approve(env)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    _end_round(env)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "auto please")
    assert code != 0 and "already routes automatically" in out, out


def test_status_and_the_rerun_name_the_same_route_when_every_planned_route_is_denied(env):
    """#1454: with every planned route denied, status shows the next allowed rung and the rerun launches that route."""
    import re
    rerouted = _orchestrator_reroute(env)
    # The router may fill an ineligible declared fallback; deny the persisted approved slate.
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    planned = dispatch._planned_slate(con, run, "T1")
    assert planned and planned["primary"] == CLAUDE and planned["fallbacks"], planned
    approved_routes = {planned["primary"], *planned["fallbacks"]}
    for route in sorted({PRIMARY, _route(rerouted), *(_route(r) for r in approved_routes)}):
        routecmd.change("deny", role="executor", route=route)
    code, out = env.office("status")
    shown = re.search(r"routes: T1 (\S+) \(planned", out).group(1)
    assert shown not in approved_routes | {rerouted} and "will not run" not in out, out
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == shown, out
    assert "fell through to the next allowed rung" in out and "--reroute" not in out, out
    assert len(env.con().execute("SELECT id FROM dispatches WHERE task_id='T1'").fetchall()) == 3


def test_an_amendment_relaunch_after_auto_takes_the_plan_slate_not_the_stale_reroute(env):
    _orchestrator_reroute(env)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "back to automatic")
    assert code == 0, out
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    task = state.get_task(con, run["id"], "T1")
    decision = amend._relaunch_decision(con, run, task)
    assert decision and decision.get("selected") == CLAUDE, decision


def test_a_second_auto_on_a_task_already_returned_to_automatic_is_refused(env):
    _orchestrator_reroute(env)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "back to automatic")
    assert code == 0, out
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "back again")
    assert code != 0 and "already routes automatically" in out, out
    autos = [c for c in (json.loads(r[0]) for r in env.con().execute(
        "SELECT payload_json FROM events WHERE kind='route.changed' ORDER BY seq").fetchall()) if c.get("auto")]
    assert len(autos) == 1, autos


def test_an_amendment_after_auto_relaunches_on_the_plan_slate_route(env):
    rerouted = _orchestrator_reroute(env)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "back to automatic")
    assert code == 0, out
    code, out = env.office("amend", "T1", "--", "also reject non-numeric arguments", env=EXTERNAL)
    assert code == 0, out
    # The relaunch is a fresh automatic pick, not the stale reroute. Its pick is no longer the claude plan primary:
    # the amendment relaunches before plan p2's slate is recorded, and the router's current pick is codex/sol (T2),
    # the same route the earlier --reroute picked. So it is a new dispatch that has left the returned_to_automatic marker.
    con = env.con()
    assert con.execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T1' AND role='executor'").fetchone()[0] == 3, out
    task = state.get_task(con, con.execute("SELECT id FROM runs").fetchone()[0], "T1")
    assert not state.returned_to_automatic(task), task["route_json"]
    assert routing.candidate_id(state.recorded_route(task)["candidate"]) == _triple(env), out


def test_an_amendment_relaunch_after_auto_records_the_plan_route_and_a_rerun_reuses_it(env):
    _orchestrator_reroute(env)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "back to automatic")
    assert code == 0, out
    code, out = env.office("amend", "T1", "--", "also reject non-numeric arguments", env=EXTERNAL)
    assert code == 0, out
    relaunched = _triple(env)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    task = state.get_task(con, run["id"], "T1")
    # The relaunch replaces the returned_to_automatic marker with the route it dispatched.
    assert not state.returned_to_automatic(task), task["route_json"]
    assert routing.candidate_id(state.recorded_route(task)["candidate"]) == relaunched
    _end_round(env)
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == relaunched, out


def test_a_size_scoped_deny_of_the_reused_route_is_seen_by_status_and_the_rerun(env):
    rerouted = _orchestrator_reroute(env, gear="M")
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    # Sized rules apply to the size routing gives the task on this run-gear-1 run.
    size = candidates._effective_task_descriptor(run, state.get_task(con, run["id"], "T1")).get("task_size")
    assert size, size
    routecmd.change("deny", role="executor", route=_route(rerouted), sizes=[size])
    code, out = env.office("status")
    planned = re.search(r"routes: T1 (\S+) \(planned\)", out)
    assert planned and planned.group(1) != rerouted, out
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == planned.group(1), out
    (change,) = _denials(env)
    assert change["before"] == rerouted, change


def test_a_receipt_that_lifts_the_deny_keeps_the_reused_route_in_status_and_the_rerun(env):
    rerouted = _orchestrator_reroute(env)
    routecmd.change("deny", role="executor", route=_route(rerouted))
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    route_override.issue(con, run_id=run_id, role="executor", route=_route(rerouted), reason="Rico asked for it",
                         ttl_s=600, confirm=lambda _s: True, terminal_check=lambda: None)
    code, out = env.office("status")
    assert f"routes: T1 {rerouted}" in out, out
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == rerouted and _denials(env) == [], out


def test_a_reused_route_refused_for_quota_falls_through_on_a_fresh_rerun_and_not_a_resume(env):
    """A user deny re-picks from the plan (#1106). Quota exhaustion falls through to the next allowed rung on a fresh
    session (#1454), but a resume cannot leave its session's route, so it keeps the refusal, with no re-pick."""
    rerouted = _orchestrator_reroute(env)
    quota = _quota(env, **{rerouted.split("@")[0]: 0})
    code, out = env.office("rerun", "T1", "--resume", env=quota)
    assert code != 0 and "route-unavailable" in out and rerouted in out and "--reroute" not in out, out
    assert len(env.con().execute("SELECT id FROM dispatches WHERE task_id='T1'").fetchall()) == 2
    code, out = env.office("rerun", "T1", "--fresh", env=quota)
    assert code == 0 and _triple(env) != rerouted and "fell through to the next allowed rung" in out, out
    assert _denials(env) == [], out
    assert len(env.con().execute("SELECT id FROM dispatches WHERE task_id='T1'").fetchall()) == 3


def test_a_contract_amendment_relaunch_drops_a_reroute_a_user_deny_now_rejects(env):
    rerouted = _orchestrator_reroute(env)
    routecmd.change("deny", role="executor", route=_route(rerouted))
    env.write_plan(PLANNED.replace("- calc.add(2, 3) == 5", "- calc.add(2, 3) == 5\n- calc.add(1, 1) == 2"))
    code, out = env.office("amend", "T1", "--contract", "--", "also check add(1, 1)", env=_quota(env))
    assert code == 0, out
    # The denied reroute is dropped. The relaunch precedes plan p2's slate, so the pick is the router's current one
    # (T2), no longer the claude plan primary; what matters is that the denied route is not reused.
    assert _triple(env) != rerouted, out
    con = env.con()
    did = con.execute("SELECT id FROM dispatches WHERE task_id='T1' ORDER BY started_at DESC").fetchone()[0]
    assert con.execute("SELECT COUNT(*) FROM outbox WHERE kind='launch_agent' AND payload_json LIKE ?",
                       (f'%"dispatch_id": "{did}"%',)).fetchone()[0] == 1
    (change,) = _denials(env)
    assert change["before"] == rerouted and change["actor"] == "office", change
    assert change["after"] != rerouted and change["after"] == _triple(env), change
    assert "deny" in change["reason"] and change["task_id"] == "T1" and change["stage"] == "executor", change


def test_a_denied_quoted_route_reused_by_a_rerun_is_dropped_and_the_rerun_repicks_the_plan(env):
    _approve(env)
    code, out = env.office("dispatch", "T1", "--as", FB1, "--quote", "use astra here", env=_quota(env))
    assert code == 0, out
    _end_round(env)
    routecmd.change("deny", role="executor", route=FB1)
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == CLAUDE, out
    (change,) = _denials(env)
    assert (change["before"], change["after"]) == ("codex@1/gpt-6-astra@low", CLAUDE), change


def test_an_amendment_after_a_declared_route_returns_to_automatic_takes_the_plan_slate(env):
    _approve(env)
    code, out = env.office("amend", "route", "T1", "--as", FB1, "--quote", "use astra here")
    assert code == 0, out
    env.office("dispatch", "T1", env=_quota(env), check=0)
    _end_round(env)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "back to automatic")
    assert code == 0, out
    code, out = env.office("amend", "T1", "--", "also reject non-numeric arguments", env=EXTERNAL)
    assert code == 0, out
    # Back to automatic: the declared astra pin is gone. The relaunch precedes plan p2's slate, so the pick is the
    # router's current one (T2) and no longer the claude plan primary.
    assert _triple(env) != FALLBACK, out
    con = env.con()
    task = state.get_task(con, con.execute("SELECT id FROM runs").fetchone()[0], "T1")
    assert not state.returned_to_automatic(task) and not task["route_json"].count('"declared": true'), task["route_json"]


def test_a_status_deny_check_of_a_quoted_route_probes_no_quota(env, monkeypatch):
    _approve(env)
    code, out = env.office("dispatch", "T1", "--as", FB1, "--quote", "use astra here", env=_quota(env))
    assert code == 0, out
    _end_round(env)
    probes = []
    monkeypatch.setattr(candidates, "probe_quota", lambda adapter: probes.append(adapter) or {"status": "unknown"})
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    task = state.get_task(con, run["id"], "T1")
    assert not dispatch.user_denies(con, run, task, state.recorded_route(task))
    assert probes == [], probes


def test_a_size_scoped_deny_of_a_quoted_route_with_no_recorded_change_is_dropped_by_a_rerun(env):
    """F4 (#1106): a quoted route with no route.change record is re-qualified with the same user-deny
    check a routed route gets, so a size-scoped deny the declared pin does not see still drops it."""
    env.trust()
    start_inline(env, plan=PLANNED, gear="M")
    env.office("approve", "plan", "--quote", "approved", check=0)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    size = candidates._effective_task_descriptor(run, state.get_task(con, run["id"], "T1")).get("task_size")
    assert size, size
    code, out = env.office("dispatch", "T1", "--as", FB1, "--quote", "use astra here", env=_quota(env))
    assert code == 0, out
    _end_round(env)
    routecmd.change("deny", role="executor", route=FB1, sizes=[size])
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) != FB1, out
    (change,) = _denials(env)
    assert (change["before"], change["actor"]) == ("codex@1/gpt-6-astra@low", "office"), change
