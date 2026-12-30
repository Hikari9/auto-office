"""#1851: the ranking names the true reason a preferred route did not get the task, and M and L keep a fallback of
another model behind the Sonnet routes.

The shipped catalog and policy run here. Only the installed-harness probes are stubbed. No model is called."""
import pytest

from office import adapters, candidates, db, dispatch, executor_slates, route_probe, routing
from office import hydrogen_trials as h
from office.util import now_iso

INSTALLED = "2.0.0"
SONNET = "claude@2/claude-sonnet-5-6@high"
NEON = "agy/gemini-4-neon@medium"
SOL = "codex/gpt-6.2-sol@medium"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(tmp_path / "runs.db"))
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "user-config.yaml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [])
    monkeypatch.setattr(adapters, "installed", lambda _a: True)
    monkeypatch.setattr(adapters, "route_version", lambda *_a: INSTALLED)
    monkeypatch.setattr(adapters, "harness_version", lambda _a: INSTALLED)
    return tmp_path


def _route_role(size="L", **kw):
    with db.connect() as con:
        return candidates.route_role(con, {}, {"gear": size, "risk": {"size_class": size}}, "executor",
                                     probe=False, observe=True, **kw)


def _status(decision, route):
    return next((r["status"], r["reason"]) for r in decision["ideal_route_order"] if r["route"] == route)


def test_rechecking_a_chosen_route_does_not_call_the_others_missing_from_the_catalog(home):
    """Run 5086ca4c T4: the plan scored Neon, the relaunch recorded it as not-in-catalog."""
    full = _route_role()
    assert _status(full, NEON)[0] not in ("not-in-catalog", "not-rechecked")
    again = _route_role(exact=SONNET)
    assert again["selected"] == SONNET
    assert _status(again, "claude/claude-sonnet-5-6@high")[0] == "selected"
    for route in (NEON, SOL):
        status, reason = _status(again, route)
        assert status == "not-rechecked" and f"only the chosen route {SONNET}" in reason


def test_an_excluded_route_says_it_was_excluded(home):
    decision = _route_role(exclude={"harness:agy"})
    assert _status(decision, NEON) == ("not-rechecked", "excluded from this decision")


def test_a_catalog_row_that_never_became_a_candidate_gives_its_own_reason(home, monkeypatch):
    monkeypatch.setattr(adapters, "installed", lambda a: a.get("id") != "agy")
    assert _status(_route_role(), NEON) == ("not-a-candidate", "agy not installed")


def test_only_a_route_the_catalog_does_not_have_is_not_in_catalog():
    seed = [{"harness": "x", "model_id": "nope", "effort": "high"}]
    note = [{"candidate": "x/nope@high", "reason": "preferred_seed entry matches no candidate"}]
    row = executor_slates.route_summary(seed, [], [], [], considered=[], skipped=note)[0]
    assert (row["status"], row["reason"]) == ("not-in-catalog", "the catalog has no such route")


def test_the_dispatched_route_is_the_selected_one_in_its_ranking():
    ideal = [{"route": "a", "status": "selected", "qualified_routes": ["a@1"]},
             {"route": "b", "status": "in-slate", "qualified_routes": ["b@1"]},
             {"route": "c", "status": "unqualified", "qualified_routes": []}]
    assert [r["status"] for r in executor_slates.with_selected(ideal, "b@1")] == \
        ["qualified-outscored", "selected", "unqualified"]
    assert executor_slates.with_selected(None, "b@1") == []


@pytest.mark.parametrize("recorded, carried", [("qualified-outscored", True), ("not-in-catalog", False)])
def test_a_relaunch_keeps_the_ranking_that_chose_the_route(monkeypatch, recorded, carried):
    first = [{"ideal_rank": 1, "route": "claude/claude-sonnet-5-6@high", "status": "selected", "qualified_routes": [SONNET]},
             {"ideal_rank": 2, "route": NEON, "status": recorded, "qualified_routes": []}]
    fresh = [{"route": NEON, "status": "not-rechecked"}]
    monkeypatch.setattr(dispatch.state, "pinned_config", lambda _run: {})
    monkeypatch.setattr(dispatch.candidates, "route_role", lambda *_a, **_k: {
        "status": "selected", "ideal_route_order": fresh, "selection_disclosure": {"ideal_route_order": fresh}})
    cand = {"harness": "claude", "harness_version": "2.1", "model_id": "claude-sonnet-5-6", "effort": "high",
            "invocation_model_id": "claude-sonnet-5-6"}
    decision = dispatch.qualify_recorded_route(None, {"id": "r"}, {"id": "T1"}, {
        "candidate": cand, "selection_disclosure": {"ideal_route_order": first}})
    want = first if carried else fresh
    assert decision["ideal_route_order"] == decision["selection_disclosure"]["ideal_route_order"] == want


def _candidate(harness, model, effort, score):
    return {"model_id": model, "invocation_model_id": model, "harness": harness, "harness_version": "1.0",
            "effort": effort, "capabilities": ["builder"], "invocation_source": "local-evidence: test fixture",
            "benchmark_indexes": {executor_slates.INDEX: score}, "route_status": "available",
            "quota": {"status": "ok", "tightest_remaining_percent": 99},
            "price_fields": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}}


@pytest.mark.parametrize("size, other", [("L", ("agy", "gemini-4-neon", "medium", 56)),
                                         ("M", ("codex", "gpt-6.1-terra", "high", 50))])
def test_the_older_sonnet_routes_leave_one_fallback_for_another_model(size, other):
    sonnets = [_candidate("claude", "claude-sonnet-5-6", "high", 90), _candidate("claude", "claude-sonnet-5-5", "high", 42),
               _candidate("agy", "claude-sonnet-5-5", "high", 42)]
    decision = routing.route({
        "role": "executor", "playbook": "Change", "context": {"gear": size, "size_class": size}, "size_class": size,
        "policy": {"required_capabilities": ["builder"], "quota_reserve_percent": 5},
        "allow_free_models": True, "cost_policy": "balanced", "routing_seed": "issue-1851", "slate_anchor": True,
        "adaptive_config": {"exploration": {"rate": 0.0}, "competitive_band": 0.0},
        "preferred_seed": executor_slates.ideal_seed(size), "candidates": [*sonnets, _candidate(*other)]})
    slate = [e["route"] for e in decision["selection_disclosure"]["slate"]]
    assert slate == ["claude@1/claude-sonnet-5-6@high", "claude@1/claude-sonnet-5-5@high",
                     "agy@1/claude-sonnet-5-5@high", f"{other[0]}@1/{other[1]}@{other[2]}"]


def _pass(con, spec, version):
    cand = {**route_probe.candidate_from_spec(spec), "harness_version": version}
    adapter = route_probe._adapter(cand)
    fp = route_probe.fingerprint(cand, adapter)
    con.execute("INSERT INTO route_probes(key, harness, harness_version, adapter_hash, profile, invocation_model_id, "
                "effort, result, probed_at, attempt_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (route_probe.key(cand, adapter), fp["harness"], fp["harness_version"], fp["adapter_hash"], fp["profile"],
                 fp["invocation_model_id"], fp["effort"], "pass", now_iso(), "att-1851"))
    con.commit()


def test_a_receipt_from_an_older_agy_version_is_named_as_that(home):
    spec = "agy/gemini-helium@high"
    cand = {**route_probe.candidate_from_spec(spec), "harness_version": INSTALLED}
    with db.connect() as con:
        missing = h.manual_denial(con, cand, role="executor", size="M")[1]
        _pass(con, spec, "1.6.5")
        stale = h.manual_denial(con, cand, role="executor", size="M")
        _pass(con, spec, INSTALLED)
        assert h.manual_denial(con, cand, role="executor", size="M") is None
    assert missing.endswith("conformance receipt") and "manual route" not in missing
    assert stale[1].endswith(f"receipt: the last pass is for agy 1.6.5, installed is {INSTALLED}")
    assert f"office doctor --probe-route {spec}" in stale[2]
