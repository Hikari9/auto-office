"""A Helium executor dispatch that fails at runtime falls back on a provider failure and stops on an auth failure.

Unit tier. The same isolated Office home and scripted fake harness as the #845 and #1454 suites: a real runs.db and the
real dispatch, jobs and routing modules. The launched dispatch is recorded as the Helium route it would have run
(the fake harness only runs codex), so the runtime-failure classifier and the fallback job see a Helium executor.
No model is called.
"""
import json

from test_discovery_dispatch import Cold, cold, launched  # noqa: F401 (cold is a fixture)
from test_issue_845_user_allow import events, fail, plain  # noqa: F401 (plain is a fixture)

from office import db, dispatch, jobs, paths, state

HELIUM_TRIPLE = "agy@1/gemini-helium@medium"


def helium_dispatch(env):
    env.dispatch("T1")
    (d,) = env.dispatches()
    with db.transaction(env.con):
        env.con.execute("UPDATE dispatches SET triple=?, invocation_model_id=?, harness=?, model=?, effort=?, adapter_id=? "
                        "WHERE id=?", (HELIUM_TRIPLE, "gemini-helium-medium", "agy", "gemini-helium", "medium", "agy", d["id"]))
    (d,) = env.dispatches()
    assert d["triple"] == HELIUM_TRIPLE
    return d


def queued(env, kind):
    return [dict(r) for r in env.con.execute("SELECT * FROM outbox WHERE kind=? AND status='queued'", (kind,))]


def end_on(env, d, text):
    """The dispatch's log ends on this text and the route's own failure is classified, as the end handler does for a
    route failure the harness-wide quota-wall check did not take (that one blocks the task instead)."""
    ddir = paths.run_dir("run-A") / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "output.log").write_text("\n".join(["narration"] * 8 + [text]) + "\n")
    launched(env, d)
    with db.transaction(env.con):
        env.con.execute("UPDATE dispatches SET terminal_classification='nonzero', exit_code=1 WHERE id=?", (d["id"],))
        d = state.get_dispatch(env.con, d["id"])
        assert dispatch._queue_route_fallback(env.con, state.get_run(env.con, "run-A"), state.get_task(env.con, "run-A", "T1"), d)


def test_a_helium_executor_that_hits_a_quota_failure_falls_back_to_the_next_rung(plain):
    d = helium_dispatch(plain)
    end_on(plain, d, "error: 429 quota exceeded for gemini-helium-medium")
    [failed] = events(plain, "route.failed")
    payload = json.loads(failed["payload_json"])
    assert payload["route"] == HELIUM_TRIPLE and payload["reason"] == "quota" and payload["model"] == "gemini-helium-medium"
    [job] = queued(plain, "route_fallback")

    assert jobs.execute(plain.con, job["id"]) == 0

    first, second = plain.dispatches()
    assert second["id"] != first["id"] and second["triple"] != HELIUM_TRIPLE
    [fell] = events(plain, "route.fallback")
    assert HELIUM_TRIPLE in fell["summary"] and second["triple"] in fell["summary"] and "(quota)" in fell["summary"]
    assert not events(plain, "task.blocked")
    assert state.get_task(plain.con, "run-A", "T1")["current_dispatch_id"] == second["id"]


def test_a_helium_executor_that_hits_a_provider_outage_falls_back_too(plain):
    d = helium_dispatch(plain)
    fail(plain, d, "fetch failed: ECONNRESET talking to the antigravity backend")
    assert json.loads(events(plain, "route.failed")[0]["payload_json"])["reason"] == "transport"
    [job] = queued(plain, "route_fallback")
    assert jobs.execute(plain.con, job["id"]) == 0
    assert events(plain, "route.fallback") and not events(plain, "task.blocked")


def test_a_helium_executor_that_hits_an_auth_failure_stops_without_falling_back(plain):
    d = helium_dispatch(plain)
    fail(plain, d, "authentication failed: please run /login")
    [failed] = events(plain, "route.failed")
    assert json.loads(failed["payload_json"])["reason"] == "auth"
    assert not queued(plain, "route_fallback")
    task = state.get_task(plain.con, "run-A", "T1")
    assert task["status"] == "blocked"
    assert task["pause_reason"] == f"authorization failure on {HELIUM_TRIPLE}; operator intervention required"
    assert [e["summary"] for e in events(plain, "task.blocked")] == ["T1 stopped after authorization failure; no automatic fallback"]
    assert not events(plain, "route.fallback") and len(plain.dispatches()) == 1
