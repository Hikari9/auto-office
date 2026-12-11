"""#426: the effective route is recorded on the task before its agent runs, followed
until deliberately changed, and every change names old/new route, reason, actor, time
and the affected task. Agents never run here: dispatches are launched external."""
import json

from conftest import PLAN_ONE

from test_adaptive_dispatch import (
    EXTERNAL, FB1, PLANNED as SHARED_PLANNED, PRIMARY as SHARED_PRIMARY, _approve as _approve_shared, _quota,
)

# These legacy route mechanics need an eligible automatic Claude primary.
PRIMARY = "claude/claude-sonnet-5-5@high"
PLANNED = SHARED_PLANNED.replace(SHARED_PRIMARY, PRIMARY, 1)
CODEX = "codex@1/gpt-6-astra@low"


def _approve(env, plan=PLANNED, gear=None):
    return _approve_shared(env, plan=plan, gear=gear)


def _events(env):
    return [json.loads(r[0]) for r in env.con().execute("SELECT payload_json FROM events WHERE kind='route.changed'")]


def _task_route(env):
    return json.loads(env.con().execute("SELECT route_json FROM tasks WHERE id='T1'").fetchone()[0])


def _triple(env):
    return env.con().execute("SELECT triple FROM dispatches WHERE task_id='T1' ORDER BY started_at DESC").fetchone()[0]


def test_an_unchanged_route_is_recorded_before_execution_with_no_change_event(env):
    _approve(env)
    code, out = env.office("status")
    assert "routes: T1 claude@1/claude-sonnet-5-5@high (planned)" in out, out
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0, out
    route = _task_route(env)
    assert route["candidate"]["model_id"] == "claude-sonnet-5-5" and route["candidate"]["effort"] == "high"
    assert _events(env) == []
    code, out = env.office("status")
    assert "routes: T1 claude@1/claude-sonnet-5-5@high" in out and "(planned)" not in out, out
    code, out = env.office("inspect", "route", "T1")
    assert "T1 effective route claude@1/claude-sonnet-5-5@high" in out and "route change" not in out, out


def test_a_deliberate_reroute_of_a_pending_task_is_recorded_and_dispatch_follows_it(env):
    _approve(env)
    code, out = env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here")
    assert code == 0 and "declared" in out, out
    (event,) = _events(env)
    assert (event["before"], event["after"]) == ("claude@1/claude-sonnet-5-5@high", CODEX)
    assert event["actor"] == "user" and event["task_id"] == "T1" and event["stage"] == "executor"
    assert event["kind"] == "reroute" and "use astra here" in event["reason"] and event["at"]
    code, out = env.office("status")
    assert f"T1 {CODEX} (declared)" in out, out
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0 and f"executor/{CODEX}" in out, out
    assert _triple(env) == CODEX and len(_events(env)) == 1
    code, out = env.office("inspect", "route", "T1")
    assert "route change" in out and "by user" in out and f"effective route {CODEX} (declared)" in out, out


def test_a_declared_route_that_cannot_run_falls_through_with_a_logged_notice(env):
    """#1454: the swap is never silent (route.changed, route.fallback) and never a route question."""
    _approve(env)
    env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here", check=0)
    code, out = env.office("dispatch", "T1", env=_quota(env, codex=1))
    assert code == 0 and "fell through to the next allowed rung" in out and "--reroute" not in out, out
    assert _triple(env) != CODEX
    swap = _events(env)[-1]
    assert swap["before"] == CODEX and swap["after"] == _triple(env) and swap["kind"] == "quota", swap
    fallback = [json.loads(r[0]) for r in env.con().execute("SELECT payload_json FROM events WHERE kind='route.fallback'")]
    assert [(f["before"], f["after"]) for f in fallback] == [(CODEX, _triple(env))]


def test_a_quota_driven_fallback_records_the_swap_and_its_reason(env):
    _approve(env)
    code, out = env.office("dispatch", "T1", env=_quota(env, claude=1))
    assert code == 0 and CODEX in out, out
    (event,) = _events(env)
    assert (event["before"], event["after"], event["kind"], event["actor"]) == (
        "claude@1/claude-sonnet-5-5@high", CODEX, "quota", "office")
    assert "quota" in event["reason"] and event["task_id"] == "T1" and event["dispatch_id"] is None
    assert _task_route(env)["candidate"]["model_id"] == "gpt-6-astra"
    code, out = env.office("inspect", "route", "T1")
    assert "[quota] by office" in out, out


def test_an_unavailable_model_fallback_records_the_swap(env, monkeypatch):
    _approve(env)
    from office import candidates, db, dispatch, routing, state
    con = env.con()
    run = state.get_run(con, con.execute("SELECT run_id FROM tasks WHERE id='T1'").fetchone()[0])
    task = state.get_task(con, run["id"], "T1")
    planned = dispatch._planned_slate(con, run, "T1")
    fb = candidates.declared_candidate("codex", "gpt-6-astra", "low")
    fresh = {"status": "selected", "qualifying_candidates": {routing.candidate_id(fb): fb}, "rejected": [],
             "request": {"policy": {}}}
    monkeypatch.setattr(candidates, "route_role", lambda *a, **k: fresh)
    decision = dispatch.planned_route(con, run, task)
    assert decision["selected"] == routing.candidate_id(fb)
    with db.transaction(con):
        dispatch.note_route(con, run, task, decision)
    (event,) = _events(env)
    assert event["before"] == planned["primary"] and event["kind"] == "unavailable" and event["actor"] == "office"
    assert "no longer a candidate" in event["reason"]


def test_a_redispatch_restores_the_recorded_route_instead_of_recomputing(env):
    _approve(env)
    env.office("dispatch", "T1", env=_quota(env, claude=1), check=0)
    assert _triple(env) == CODEX
    env.office("revoke", "T1", env=EXTERNAL, check=0)
    # Quota is healthy again: a fresh computation would pick the plan's primary on claude.
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0, out
    assert _triple(env) == CODEX, "the recorded route is restored"
    assert len(_events(env)) == 1, "restoring it is not a change"


def test_a_sticky_rerun_keeps_the_recorded_route_and_adds_no_change(env):
    _approve(env)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    before = _task_route(env)
    from office import state
    con = env.con()
    run = state.get_run(con, con.execute("SELECT run_id FROM tasks WHERE id='T1'").fetchone()[0])
    assert state.recorded_route(state.get_task(con, run["id"], "T1")) == before
    assert _events(env) == []


def test_a_first_dispatch_with_as_records_the_deviation_and_stays_declared(env):
    _approve(env)
    code, out = env.office("dispatch", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here", env=EXTERNAL)
    assert code == 0, out
    (event,) = _events(env)
    assert (event["before"], event["after"], event["kind"], event["actor"]) == (
        "claude@1/claude-sonnet-5-5@high", CODEX, "override", "user")
    assert event["reason"] and event["at"] and event["task_id"] == "T1"
    assert _task_route(env)["declared"] is True
    env.office("revoke", "T1", env=EXTERNAL, check=0)
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0 and _triple(env) == CODEX and len(_events(env)) == 1, out


def _trust(monkeypatch, triple, trust_state="valid-unverified"):
    from office import scoring
    real = scoring.evaluate_trust_state
    monkeypatch.setattr(scoring, "evaluate_trust_state",
                        lambda con, cid: (0, trust_state) if cid == triple else real(con, cid))


def test_a_redispatch_follows_a_declared_unverified_route_on_the_users_authority(env, monkeypatch):
    _approve(env)
    _trust(monkeypatch, CODEX)
    code, out = env.office("dispatch", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here", env=EXTERNAL)
    assert code == 0, out
    env.office("revoke", "T1", env=EXTERNAL, check=0)
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0 and "every planned route is unavailable" not in out, out
    assert _triple(env) == CODEX and len(_events(env)) == 1
    assert _task_route(env)["declared"] is True


def test_a_declared_unverified_route_still_leaves_on_quota(env, monkeypatch):
    _approve(env)
    _trust(monkeypatch, CODEX)
    env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here", check=0)
    code, out = env.office("dispatch", "T1", env=_quota(env, codex=1))
    assert code == 0 and "quota" in out and _triple(env) != CODEX, out
    assert "adapter trust" not in out, out  # trust passed; the later quota stage stopped it


def test_a_declared_route_denied_for_the_executor_is_never_launched(env, monkeypatch):
    """#837: a quote cannot lift a role deny; the user's deny wins and the denied route never launches (#1454:
    the next allowed rung runs instead)."""
    from office import routecmd
    _approve(env)
    env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here", check=0)
    routecmd.change("deny", role="executor", route="codex/gpt-6-astra@low")
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0 and "deny" in out.lower(), out
    assert _triple(env) != CODEX
    assert env.con().execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T1' AND triple=?", (CODEX,)).fetchone()[0] == 0


def test_a_recorded_unverified_route_stays_eligible_under_role_policy(env, monkeypatch):
    _approve(env)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    primary = _triple(env)
    assert _task_route(env).get("declared") is not True
    env.office("revoke", "T1", env=EXTERNAL, check=0)
    _trust(monkeypatch, primary)
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0 and _triple(env) == primary, out  # #837: missing trust history never vetoes a neutral route


def test_a_task_between_rounds_can_be_rerouted_and_rerun_follows_it(env):
    _approve(env)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    con = env.con()
    con.execute("UPDATE dispatches SET status='ended', ended_at='2026-10-09T00:00:00+00:00' WHERE task_id='T1'")
    con.execute("UPDATE tasks SET status='changes_required' WHERE id='T1'")
    con.commit()
    code, out = env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "next round on astra")
    assert code == 0, out
    (event,) = _events(env)
    assert event["before"] == "claude@1/claude-sonnet-5-5@high" and event["after"] == CODEX and event["actor"] == "user"
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0, out
    assert _triple(env) == CODEX and len(_events(env)) == 1


# ------------------------------------------------------------------ B2 (D11): overkill is automatic-only

def _overkill_codex(env):
    from pathlib import Path
    import os
    Path(os.environ["OFFICE_USER_CONFIG"]).write_text(
        "routing:\n  user_policy:\n    overkill_rules:\n      - {route: codex/gpt-6-astra@low, roles: [executor]}\n")


def test_a_declared_route_under_an_overkill_rule_is_dispatched(env):
    _approve(env)
    _overkill_codex(env)
    code, out = env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here")
    assert code == 0 and "declared" in out, out
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0 and f"executor/{CODEX}" in out, out
    assert _triple(env) == CODEX and _task_route(env)["declared"] is True


def test_the_same_overkill_route_stays_skipped_for_an_undeclared_task(env):
    _approve(env)
    _overkill_codex(env)
    code, out = env.office("dispatch", "T1", env=_quota(env, claude=1))
    # With the Claude primary below the quota reserve, another eligible route must run.
    # The automatic pick still skips the Codex overkill target and names that policy as the reason.
    assert code == 0 and f"{CODEX}: overkill by user routing.user_policy.overkill_rules" in out, out
    assert _triple(env) != CODEX


def test_a_declared_route_denied_later_is_not_dispatched(env):
    _approve(env)
    env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here", check=0)
    from pathlib import Path
    import os
    Path(os.environ["OFFICE_USER_CONFIG"]).write_text(
        "routing:\n  user_policy:\n    denied_models: [codex/gpt-6-astra@low]\n")
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0 and "denied by user routing.user_policy.denied_models" in out, out
    assert _triple(env) != CODEX


def test_auto_clears_a_declared_route_and_dispatch_routes_automatically_again(env):
    """#977: `office amend route <task> --auto --quote` drops the user-declared route and records it."""
    _approve(env)
    env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here", check=0)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "back to automatic")
    assert code == 0 and f"T1 route {CODEX} -> automatic (claude@1/claude-sonnet-5-5@high planned)" in out, out
    assert "returned_to_automatic" in env.con().execute("SELECT route_json FROM tasks WHERE id='T1'").fetchone()[0]
    first, second = _events(env)
    assert (second["before"], second["after"]) == (CODEX, "claude@1/claude-sonnet-5-5@high")
    assert second["actor"] == "user" and "back to automatic" in second["reason"] and second["auto"] is True
    code, out = env.office("status")
    assert "routes: T1 claude@1/claude-sonnet-5-5@high (planned)" in out, out
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0 and _triple(env) == "claude@1/claude-sonnet-5-5@high", out


def test_auto_refuses_without_a_declared_route_a_quote_or_on_a_live_dispatch(env):
    _approve(env)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "auto please")
    assert code != 0 and "already routes automatically" in out, out
    env.office("amend", "route", "T1", "--as", "codex/gpt-6-astra@low", "--quote", "use astra here", check=0)
    code, out = env.office("amend", "route", "T1", "--auto")
    assert code != 0 and "--quote" in out, out
    code, out = env.office("amend", "route", "T1", "--auto", "--as", "codex/gpt-6-astra@low", "--quote", "x")
    assert code != 0 and "takes no --as" in out, out
    code, out = env.office("amend", "T1", "--auto", "--quote", "x", "--", "something")
    assert code != 0 and "auto-without-route" in out, out
    env.office("dispatch", "T1", env=_quota(env), check=0)
    code, out = env.office("amend", "route", "T1", "--auto", "--quote", "auto please")
    assert code != 0 and "route-live" in out and "office revoke T1" in out, out
