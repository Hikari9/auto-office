"""#1454: candidates.route_role lifts a usage-limit bench whose provider probe shows quota, at a real routing decision."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from office import adapters, candidates, db, route_health, route_policy, route_probe, routing
from office.util import now_iso

MODEL = "gemini-4-hydrogen"
SPEC = f"agy@1/{MODEL}@medium"
RUN = {"id": "run-wire1454", "gear": "S", "risk": {"size_class": "S"}}


def homes(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("OFFICE_QUOTA_PROBE", raising=False)
    monkeypatch.delenv("OFFICE_DISPATCH_ID", raising=False)


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """(connection, call, route id, home) with one allowed, probe-passed agy route; the usage probe is a fixture, never a
    process. Built once for the module: the schema and candidate setup are the slow part under host load."""
    tmp_path = tmp_path_factory.mktemp("wire1454")
    monkeypatch = pytest.MonkeyPatch()
    homes(monkeypatch, tmp_path)
    adapter = {"id": "agy", "capabilities": ["code"]}
    monkeypatch.setattr(adapters, "load_sources", lambda: {"agy": (adapter, None)})
    monkeypatch.setattr(adapters, "load_all", lambda: {"agy": adapter})
    monkeypatch.setattr(adapters, "installed", lambda _: True)
    monkeypatch.setattr(adapters, "route_version", lambda *args: "1.2.3")
    monkeypatch.setattr(adapters, "profile", lambda *args: {"command": "fake"})
    monkeypatch.setattr(candidates, "catalog_rows", lambda: [
        {"invocation_harness": "agy", "model_id": MODEL, "effort": "medium", "dispatchable": False}])
    cfg = {"routing": {"user_policy": {"role_rules": [
        {"role": "executor", "route": SPEC, "state": "allow", "sizes": ["S"]}]}}}
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [route_policy.user_policy(cfg)])
    con = db.connect()  # the default runs.db: route() opens its own connection to it outside a transaction
    con.execute("INSERT INTO runs(id, status, phase, repo_root) VALUES(?, 'active', 'executing', ?)",
                (RUN["id"], str(tmp_path)))
    built, _ = candidates.build_candidates(con, "executor", probe=False,
                                           allow_policies=[route_policy.user_policy(cfg)], task_size="S")
    cand = built[0]
    fp = route_probe.fingerprint(cand, adapter)
    con.execute("INSERT INTO route_probes(key, harness, harness_version, adapter_hash, profile, "
                "invocation_model_id, effort, result, probed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (route_probe.key(cand, adapter), fp["harness"], fp["harness_version"], fp["adapter_hash"],
                 fp["profile"], fp["invocation_model_id"], fp["effort"], "pass", now_iso()))
    con.commit()

    def call(quota, observe=False):
        monkeypatch.setenv("OFFICE_QUOTA_FIXTURE", json.dumps({"agy": quota}))
        candidates._QUOTA_CACHE.clear()
        return candidates.route_role(con, cfg, dict(RUN), "executor", probe=True, observe=observe)

    yield con, call, routing.candidate_id(cand), tmp_path
    candidates._QUOTA_CACHE.clear()
    con.close()
    monkeypatch.undo()


@pytest.fixture
def decide(world, monkeypatch):
    """The module world, its homes re-pointed (the per-test isolation resets them), with no bench or event left."""
    con, call, route_id, tmp_path = world
    homes(monkeypatch, tmp_path)
    with db.transaction(con):
        con.execute("DELETE FROM route_cooldowns")
        con.execute("DELETE FROM events")
    return con, call, route_id


def bench(con, reason):
    now = datetime.now(timezone.utc)
    with db.transaction(con):
        route_health.record(con, routing.demotion_key("agy", MODEL, "medium"), now + timedelta(hours=4),
                            now - timedelta(hours=1), reason)


def test_route_role_lifts_a_usage_limit_bench_when_the_probe_shows_quota(decide):
    con, call, route_id = decide
    bench(con, "usage_limit")
    decision = call(70)
    assert decision["selected"] == route_id, decision
    assert con.execute("SELECT COUNT(*) FROM route_cooldowns").fetchone()[0] == 0
    [(payload,)] = con.execute("SELECT payload_json FROM events WHERE kind='route.recovered'").fetchall()
    assert json.loads(payload)["lifted_early"] is True


def test_route_role_keeps_a_usage_limit_bench_when_the_probe_has_no_reading(decide):
    con, call, route_id = decide
    bench(con, "usage_limit")
    assert call(None)["selected"] != route_id
    assert con.execute("SELECT COUNT(*) FROM route_cooldowns").fetchone()[0] == 1


def test_an_observe_call_never_lifts_a_usage_limit_bench_even_when_the_probe_shows_quota(decide):
    con, call, _ = decide
    bench(con, "usage_limit")
    call(70, observe=True)
    assert con.execute("SELECT COUNT(*) FROM route_cooldowns").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM events WHERE kind='route.recovered'").fetchone()[0] == 0


def test_the_quota_probe_off_never_lifts_a_usage_limit_bench(decide, monkeypatch):
    con, call, _ = decide
    bench(con, "usage_limit")
    monkeypatch.setenv("OFFICE_QUOTA_PROBE", "off")
    call(70)
    assert con.execute("SELECT COUNT(*) FROM route_cooldowns").fetchone()[0] == 1


def test_route_role_keeps_a_runtime_failure_bench_even_when_the_probe_shows_quota(decide):
    con, call, route_id = decide
    bench(con, "timeout")
    assert call(70)["selected"] != route_id
    assert con.execute("SELECT COUNT(*) FROM route_cooldowns").fetchone()[0] == 1
