"""#1454: route benches end when the usage window or the probe says so, and `office route health` lists and clears them."""
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from office import db
from office import guide
from office import route_health
from office import routecmd
from office import routing
from office.state import OfficeError, Refused

NOW = datetime.now(timezone.utc).replace(microsecond=0)
ROUTE = "claude/claude-sonnet-5-5"
KEY = f"{ROUTE}@high"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(tmp_path / "runs.db"))
    for name in ("OFFICE_DISPATCH_ID", "OFFICE_ROLE", "OFFICE_RUN_ID"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    con = db.connect()
    con.execute("INSERT OR IGNORE INTO runs(id, status, phase, repo_root) VALUES('run-aaaa1111','active','executing',?)",
                (str(repo),))
    con.execute("INSERT OR IGNORE INTO runs(id, status, phase, repo_root) VALUES('run-done0000','done','closed',?)",
                (str(repo),))
    yield con
    con.close()


def bench(con, key=KEY, *, reason="usage_limit", age=timedelta(minutes=30), ttl=timedelta(hours=4)):
    with db.transaction(con):
        route_health.record(con, key, NOW + ttl, NOW - age, reason)


def sonnet(quota):
    return {"harness": "claude", "adapter_id": "claude", "model_id": "claude-sonnet-5-5",
            "invocation_model_id": "claude-sonnet-5-5", "effort": "high", "quota": quota}


def live(con, now=NOW):
    return {b["route"] for b in route_health.list_benches(con, now)}


def kinds(con, kind):
    return [json.loads(r[0]) for r in con.execute("SELECT payload_json FROM events WHERE kind=? ORDER BY seq", (kind,))]


def test_a_usage_limit_with_no_reset_is_capped_at_the_limit_window_not_midnight(home):
    # The old path doubled 30m per hit up to the next local midnight, which can be most of a day away.
    for hits in range(12):
        home.execute("INSERT INTO events(run_id, kind, audience, summary, payload_json, office_version, created_at) "
                     "VALUES('run-aaaa1111', 'route.failed', 'orchestrator', 'x', ?, '3', ?)",
                     (json.dumps({"reason": "usage_limit", "route": "claude@1/m@high"}),
                      datetime.now(timezone.utc).isoformat()))
    ttl = guide._usage_limit_cooldown(home, datetime.now(timezone.utc), None, "claude@1/m@high")
    assert ttl == route_health.LIMIT_WINDOW == timedelta(hours=5)


def test_a_bench_past_its_expiry_is_not_listed_and_not_held(home):
    bench(home, ttl=timedelta(hours=4))
    assert live(home, NOW) == {KEY}
    assert live(home, NOW + timedelta(hours=4, seconds=1)) == set()


def test_a_usage_limit_bench_lifts_when_the_probe_shows_quota_and_logs_it(home):
    bench(home)
    bench(home, ROUTE, reason="usage_limit")
    lifted = route_health.lift_recovered(
        home, {"id": "run-aaaa1111"}, [sonnet({"status": "ok", "tightest_remaining_percent": 62})], now=NOW)
    assert sorted(lifted) == sorted([KEY, ROUTE])
    assert live(home) == set()
    [event] = kinds(home, "route.recovered")
    assert sorted(event["routes"]) == sorted([KEY, ROUTE]) and event["lifted_early"] is True


def test_a_lifted_bench_makes_the_route_selectable_again(home):
    def rows():  # routing annotates the candidates it reads, so each call gets fresh ones
        return [{**sonnet({"status": "ok", "tightest_remaining_percent": 80}), "harness_version": "1.0.0",
                 "capabilities": [], "route_status": "available", "benchmark_indexes": {},
                 "cost_per_million_input_tokens": 0, "cost_per_million_output_tokens": 0}]

    def request():
        return {"role": "code_reviewer", "candidates": rows(), "preferred_seed": [{"model_id": "claude-sonnet-5-5"}],
                "policy": {"required_capabilities": [], "cost_policy": "balanced"}}
    assert routing.route(request(), connection=home)["selected"] is not None
    with db.transaction(home):
        route_health.record(home, KEY, datetime.now(timezone.utc) + timedelta(hours=4),
                            datetime.now(timezone.utc) - timedelta(hours=1), "usage_limit")
    assert routing.route(request(), connection=home)["selected"] is None
    assert route_health.lift_recovered(home, {"id": "run-aaaa1111"}, rows()) == [KEY]
    assert routing.route(request(), connection=home)["selected"] is not None


@pytest.mark.parametrize("quota", [
    {"status": "unknown", "tightest_remaining_percent": None, "cause": "probe timed out"},
    {"status": "unavailable", "tightest_remaining_percent": None},
    {"status": "ok", "tightest_remaining_percent": 0},
    {"status": "ok", "tightest_remaining_percent": 100.0, "unlimited": True},
    {},
], ids=["unknown", "unavailable", "empty", "unlimited-declaration", "no-reading"])
def test_a_probe_that_fails_or_shows_no_quota_keeps_the_bench(home, quota):
    bench(home)
    assert route_health.lift_recovered(home, {"id": "run-aaaa1111"}, [sonnet(quota)], now=NOW) == []
    assert live(home) == {KEY} and not kinds(home, "route.recovered")


def test_a_fresh_bench_is_not_lifted_by_a_reading_that_may_predate_the_wall(home):
    bench(home, age=timedelta(minutes=1))
    assert route_health.lift_recovered(
        home, {"id": "run-aaaa1111"}, [sonnet({"status": "ok", "tightest_remaining_percent": 90})], now=NOW) == []
    assert live(home) == {KEY}


@pytest.mark.parametrize("reason", ["unsupported-model-effort", "timeout", "launch-failed", "auth", "credits", "quota", None])
def test_a_runtime_failure_bench_is_never_lifted_by_the_quota_probe(home, reason):
    with db.transaction(home):
        home.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at, reason) VALUES(?,?,?,?)",
                     (KEY, (NOW + timedelta(minutes=20)).isoformat(), (NOW - timedelta(hours=1)).isoformat(), reason))
    ok = [sonnet({"status": "ok", "tightest_remaining_percent": 90})]
    assert route_health.lift_recovered(home, {"id": "run-aaaa1111"}, ok, now=NOW) == []
    assert live(home) == {KEY}


def test_health_lists_each_bench_with_reason_expiry_and_source(home):
    bench(home, KEY, reason="usage_limit")
    # Default ttl (4h): NOW is fixed at import, so a short ttl expires during a long suite run.
    bench(home, "claude/*", reason="auth")
    bench(home, "pool:opencode:free", reason="quota")
    with db.transaction(home):  # a row written before the reason column existed
        home.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES('old/m@x', '2999-01-01T00:00:00+00:00', 'x')")
    result = routecmd.health()
    by_route = {b["route"]: b for b in result.data["benches"]}
    assert {(r, b["reason"], b["source"]) for r, b in by_route.items()} == {
        (KEY, "usage_limit", "route"), ("claude/*", "auth", "harness"),
        ("pool:opencode:free", "quota", "pool"), ("old/m@x", "unknown", "route")}
    assert all(b["expires_at"] for b in by_route.values())
    assert sorted(line.split()[0] for line in result.lines) == sorted(by_route)


def test_health_with_no_bench_says_so(home):
    assert routecmd.health().lines == ["no live route benches"]


def test_clear_one_deletes_only_that_row_and_logs_an_event(home):
    bench(home, KEY)
    bench(home, "codex/gpt-6-luna@high", reason="quota")
    result = routecmd.health(clear=KEY, run="run-aaaa1111")
    assert [c["route"] for c in result.data["cleared"]] == [KEY]
    assert {r[0] for r in home.execute("SELECT route FROM route_cooldowns")} == {"codex/gpt-6-luna@high"}
    [event] = kinds(home, "route.bench_cleared")
    assert event["route"] == KEY and event["reason"] == "usage_limit"


def test_clear_all_deletes_every_row_and_logs_one_event_each_to_open_runs_only(home):
    bench(home, KEY)
    bench(home, "claude/*", reason="auth")
    result = routecmd.health(clear_all=True)
    assert len(result.data["cleared"]) == 2
    assert home.execute("SELECT COUNT(*) FROM route_cooldowns").fetchone()[0] == 0
    assert sorted(e["route"] for e in kinds(home, "route.bench_cleared")) == sorted([KEY, "claude/*"])
    assert not home.execute("SELECT 1 FROM events WHERE run_id='run-done0000'").fetchone()


def test_clearing_a_route_that_is_not_benched_is_refused_and_removes_nothing(home):
    bench(home, KEY)
    with pytest.raises(Refused) as exc:
        routecmd.health(clear="nothing/here@high")
    assert exc.value.category == "no-such-bench"
    assert live(home) == {KEY}


@pytest.mark.parametrize("env_name", ["OFFICE_DISPATCH_ID", "OFFICE_ROLE"])
def test_a_worker_cannot_clear_a_bench_but_can_list(home, monkeypatch, env_name):
    bench(home, KEY)
    monkeypatch.setenv(env_name, "x")
    for kw in ({"clear": KEY}, {"clear_all": True}):
        with pytest.raises(Refused) as exc:
            routecmd.health(**kw)
        assert exc.value.category == "worker-cannot-clear-bench"
    assert live(home) == {KEY} and not kinds(home, "route.bench_cleared")
    assert routecmd.health().data["benches"]


def test_clear_and_all_together_are_a_usage_error(home):
    with pytest.raises(OfficeError) as exc:
        routecmd.health(clear=KEY, clear_all=True)
    assert exc.value.category == "usage" and "not both" in str(exc.value)


@pytest.mark.parametrize("empty", ["", "  "])
def test_an_empty_clear_route_is_a_usage_error_not_a_listing(home, empty):
    bench(home)
    with pytest.raises(Exception) as exc:
        routecmd.health(clear=empty)
    assert "needs a route" in str(exc.value)
    assert live(home) == {KEY}
