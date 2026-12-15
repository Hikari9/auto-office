"""#845: a user allow is dispatchable with no proof; a runtime failure is logged and falls back.

Unit tier. The same isolated Office home and scripted fake `codex` as the discovery suites, a real runs.db
and the real `dispatch` module. No model is called.
"""
import json

import pytest
import yaml

from test_discovery_dispatch import Cold, cold, launched  # noqa: F401 (cold is a fixture)
from test_route_discovery_consumer_contract import SOL, World, world  # noqa: F401 (world is a fixture)

from office import candidates, db, dispatch, jobs, paths, routing, state, user_catalog
from office.util import now_iso


def allow(world_, role, route):
    world_.user_config.write_text(yaml.safe_dump({"routing": {"user_policy": {"role_rules": [
        {"role": role, "route": route, "state": "allow"}]}}}))


def policies(world_):
    return candidates.required_user_policies(str(world_.tmp / "repo"))


def build(world_, role="executor", **kw):
    built, skipped = candidates.build_candidates(world_.con, role, probe=False, user_policies=[],
                                                 allow_policies=policies(world_), **kw)
    return {routing.candidate_id(c): c for c in built}, skipped


# ------------------------------------------------------------------ allow is dispatchable, no proof


# ------------------------------------------------------------------ a legacy overlay no longer overrides an allow

def disabled_luna(monkeypatch):
    rows = candidates.catalog_rows()
    overlay = {"models": [], "disabled": [{"harness": "codex", "model_id": "gpt-6-luna", "effort": "low"}]}
    merged = user_catalog.apply(rows, overlay)
    [row] = [r for r in merged if r.get("model_id") == "gpt-6-luna" and r.get("effort") == "low"
             and r.get("invocation_harness") == "codex"]
    assert row["dispatchable"] is False and row["user_disabled"] is True
    monkeypatch.setattr(candidates, "catalog_rows", lambda: merged)


# ------------------------------------------------------------------ a user allow is not held to a benchmark floor

def test_a_user_allow_skips_the_benchmark_floor_but_not_a_deny():
    low = {"harness": "claude", "harness_version": "2.1.311", "model_id": "claude-haiku-5-5",
           "invocation_model_id": "claude-haiku-5-5", "effort": "low", "capabilities": ["review"],
           "quota": {"status": "ok", "tightest_remaining_percent": 80}, "route_status": "available",
           "benchmark_indexes": {"Artificial Analysis Intelligence Index v4.3.2": 1}}
    rule = {"role": "code_reviewer", "route": "claude/claude-haiku-5-5@low", "state": "allow"}
    pol = {"role_rules": [rule], "denied": [], "overkill": [], "ceilings": {}, "sources": {"role_rules": "user"}}

    def run(*policy):
        return routing.route({"role": "code_reviewer", "candidates": [low], "preferred_seed": None, "runs_db": None,
                              "policy": {"floor": {"min_effort": "high"}, "required_capabilities": []},
                              "user_policies": list(policy)})

    assert run()["status"] == "no_qualifying_candidate"
    assert run(pol)["status"] == "selected"
    assert run({**pol, "role_rules": [{**rule, "state": "deny"}]})["status"] == "no_qualifying_candidate"


# ------------------------------------------------------------------ runtime failure: log, demote, fall back

@pytest.mark.parametrize("classification,text,reason", [
    ("launch_failed", "", "launch-failed"),
    ("timeout", "still thinking", "timeout"),
    ("nonzero", "error: unknown model 'gpt-9'", "unsupported-model-effort"),
    ("nonzero", "Error: reasoning effort 'max' is not supported by this model", "unsupported-model-effort"),
    ("nonzero", "Error: unknown option '--effort' for model gpt-x", "unsupported-model-effort"),
    ("nonzero", "authentication failed: please run /login", "auth"),
    ("nonzero", "fetch failed: ECONNRESET", "transport"),
    ("nonzero", "tests failed: 3 assertions", None),
    ("success", "unknown model", None),
])
def test_route_failures_are_classified_from_the_end_and_the_stderr_tail(classification, text, reason):
    got = dispatch.route_failure(classification, text)
    assert (got[0] if got else None) == reason


@pytest.fixture
def plain(cold):
    """`cold` with discovery off (an ordinary dispatch, not a trial) and executors allowed on two codex routes."""
    config = json.loads(cold.con.execute("SELECT policy_json FROM runs WHERE id='run-A'").fetchone()[0])
    config["routing"]["discovery"]["enabled"] = False
    with db.transaction(cold.con):
        cold.con.execute("UPDATE runs SET policy_json=? WHERE id='run-A'", (json.dumps(config),))
    return cold


def fail(cold, d, text, classification="nonzero"):
    ddir = paths.run_dir("run-A") / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "output.log").write_text(text + "\n")
    launched(cold, d)
    dispatch._finish(d["id"], 1, None, classification, 0.1)


def events(cold, kind):
    return [dict(r) for r in cold.con.execute("SELECT * FROM events WHERE kind=? ORDER BY seq", (kind,))]


def test_no_eligible_fallback_blocks_the_task_with_the_reasons(plain, monkeypatch):
    plain.dispatch("T1")
    (d,) = plain.dispatches()
    fail(plain, d, "error: unknown model")
    monkeypatch.setattr(dispatch, "planned_route", lambda *a, **k: {"status": "no_qualifying_candidate", "rejected": []})
    job = plain.con.execute("SELECT id FROM outbox WHERE kind='route_fallback'").fetchone()
    assert jobs.execute(plain.con, job["id"]) == 0
    task = state.get_task(plain.con, "run-A", "T1")
    assert task["status"] == "blocked" and "no fallback is eligible" in task["pause_reason"]
    assert len(plain.dispatches()) == 1


def test_a_clean_run_clears_the_demotion(plain):
    plain.dispatch("T1")
    (d,) = plain.dispatches()
    key = routing.demotion_key(d["harness"], d["invocation_model_id"], d["effort"])
    plain.con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?)",
                      (key, "2999-01-01T00:00:00+00:00", now_iso()))
    launched(plain, d)
    dispatch._finish(d["id"], 0, None, "success", 0.1)
    assert plain.con.execute("SELECT 1 FROM route_cooldowns WHERE route=?", (key,)).fetchone() is None


def test_a_stale_fallback_job_failing_does_not_block_a_task_that_moved_on(plain):
    plain.dispatch("T1")
    (d,) = plain.dispatches()
    fail(plain, d, "error: unknown model")
    job = state.get_job(plain.con, plain.con.execute("SELECT id FROM outbox WHERE kind='route_fallback'").fetchone()["id"])
    with db.transaction(plain.con):
        state.update_task(plain.con, "run-A", "T1", current_dispatch_id="Dnewer")
        jobs.on_permanent_failure(plain.con, state.get_run(plain.con, "run-A"), job, "boom")
    assert state.get_task(plain.con, "run-A", "T1")["status"] != "blocked"


# ------------------------------------------------------------------ #850: shipped denies and size-scoped allows

def _disable(monkeypatch, model, effort):
    rows = candidates.catalog_rows()
    merged = user_catalog.apply(rows, {"models": [], "disabled": [{"harness": "codex", "model_id": model, "effort": effort}]})
    monkeypatch.setattr(candidates, "catalog_rows", lambda: merged)


