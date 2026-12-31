"""#1852: a frontend-heavy M or L task has its own order. The shipped catalog and policy run here. No model is called."""
import pytest

from office import adaptive, candidates, config as office_config, executor_slates as slates, routing

HELIUM = "agy@1/gemini-helium@high"
OPUS = "claude@1/claude-opus-5-6@low"
NEON = "agy@1/gemini-4-neon@high"
SONNET = "claude@1/claude-sonnet-5-6@high"
SCORES = {"gemini-helium": 55, "claude-opus-5-6": 63.67, "claude-opus-5-5": 50, "gemini-4-neon": 61,
          "claude-sonnet-5-6": 90, "claude-sonnet-5-5": 42}


def _cand(ref, left=90, **extra):
    harness, rest = ref.split("@1/")
    model, effort = rest.split("@")
    return {"model_id": model, "invocation_model_id": model, "harness": harness, "harness_version": "1.0",
            "effort": effort, "capabilities": ["builder"], "invocation_source": "local-evidence: test fixture",
            "benchmark_indexes": {slates.INDEX: SCORES[model]}, "route_status": "available",
            "quota": {"status": "ok", "tightest_remaining_percent": left},
            "price_fields": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}, **extra}


def _decide(size, cands, *, band=0.0, **context):
    return routing.route({
        "role": "executor", "playbook": "Change", "context": {"gear": size, "size_class": size, **context},
        "size_class": size, "policy": {"required_capabilities": ["builder"], "quota_reserve_percent": 5},
        "allow_free_models": True, "cost_policy": "balanced", "routing_seed": "issue-1852", "slate_anchor": True,
        "adaptive_config": {"exploration": {"rate": 0.0}, "competitive_band": band},
        "preferred_seed": slates.frontend_slate(size, {"domain": "ui"}, None), "candidates": cands})


def _slate(decision):
    return [e["route"] for e in decision["selection_disclosure"]["slate"]]


def _shape(seed):
    return [(r["harness"], r["model_id"], r["effort"], r["rung"], bool(r.get("frontend_lead"))) for r in seed]


def test_the_two_slates_are_the_owners_order():
    assert _shape(slates.frontend_slate("M", {"domain": "ui"}, None)) == [
        ("agy", "gemini-helium", "high", 1, True), ("claude", "claude-sonnet-5-6", "high", 2, False)]
    assert _shape(slates.frontend_slate("L", {"domain": "ui"}, None)) == [
        ("claude", "claude-opus-5-6", "low", 1, True), ("agy", "gemini-4-neon", "high", 2, True),
        ("claude", "claude-sonnet-5-6", "high", 3, False)]
    for size in ("XS", "S", "XL", None):
        assert slates.frontend_slate(size, {"domain": "ui"}, None) is None
    assert slates.frontend_slate("L", {"domain": "backend"}, ["a.py"]) is None


def test_the_leads_rank_ahead_of_a_higher_scoring_sonnet():
    decision = _decide("L", [_cand(SONNET), _cand("claude@1/claude-sonnet-5-5@high"), _cand(NEON), _cand(OPUS)])
    assert _slate(decision) == [OPUS, NEON, SONNET, "claude@1/claude-sonnet-5-5@high"]
    assert "ranked first while qualified" in routing.selection_disclosure(
        "executor", _cand(OPUS), slates.frontend_slate("L", {"domain": "ui"}, None), "balanced")["reason"]


def test_the_ordinary_quota_score_decides_between_the_two_leads():
    """Equal evidence and an L task's own weights: Opus keeps the lead at half its quota and loses it near the reserve.
    Quota has the weight it has everywhere, so usage alone turns the order only that late."""
    def first(opus_left):
        pair = [{**_cand(OPUS, opus_left), "benchmark_indexes": {slates.INDEX: 62}},
                {**_cand(NEON, 100), "benchmark_indexes": {slates.INDEX: 62}}]
        return _slate(_decide("L", [*pair, _cand(SONNET)], dispatch_profile="deep",
                              dispatch_profile_version=adaptive.PROFILE_WEIGHTS_VERSION))[0]
    assert [first(left) for left in (100, 50, 6)] == [OPUS, OPUS, NEON]


def test_helium_leads_a_frontend_m_task_ahead_of_a_higher_scoring_sonnet():
    """Ranking only: the Helium gate runs before it and needs a receipt."""
    ranked = adaptive.recommend([_cand(SONNET), _cand(HELIUM)], {
        "role": "executor", "context": {"gear": "M", "size_class": "M"}, "slate_anchor": True,
        "policy": {"quota_reserve_percent": 5}, "routing_seed": "issue-1852",
        "adaptive_config": {"exploration": {"rate": 0.0}, "competitive_band": 0.0},
        "preferred_seed": slates.frontend_slate("M", {"domain": "ui"}, None)})
    assert [e["route"] for e in ranked["slate"]] == [HELIUM, SONNET]


@pytest.mark.parametrize("size, gone, first", [
    ("L", {OPUS}, NEON), ("L", {NEON}, OPUS), ("L", {OPUS, NEON}, SONNET), ("M", {HELIUM}, SONNET)])
def test_low_quota_falls_to_the_next_route_and_ends_on_sonnet(size, gone, first):
    routes = [SONNET, OPUS, NEON] if size == "L" else [SONNET, HELIUM]
    decision = _decide(size, [_cand(r, 3 if r in gone else 90) for r in routes])
    assert _slate(decision)[0] == first
    why = {r["candidate"]: r["reason"] for r in decision["rejected"]}
    assert all("reserve" in why[r] for r in gone - {HELIUM}) and gone <= set(why)


class _Routed(Exception):
    pass


def _request(monkeypatch, tmp_path, size, *, domain="ui", switch=None, live=None, roles=None, **kw):
    """The request route_role hands to routing.route, with the shipped candidates."""
    from office import adapters, db
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(tmp_path / "runs.db"))
    user = tmp_path / "user.yaml"
    user.write_text("" if live is None else f"routing:\n  frontend_gemini: {live}\n")
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(user))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(adapters, "installed", lambda _a: True)
    monkeypatch.setattr(adapters, "route_version", lambda *_a: "2.0.0")
    monkeypatch.setattr(candidates.state, "get_task", lambda *_a, **_k: {"scope": [], "descriptor": {}})
    monkeypatch.setattr(candidates, "_effective_task_descriptor", lambda *_a, **_k: {"task_size": size, "domain": domain})
    seen = {}

    def capture(request, **_kw):
        seen.update(request)
        raise _Routed

    monkeypatch.setattr(routing, "route", capture)
    pinned = {} if switch is None else {"routing": {"frontend_gemini": switch}}
    if roles:
        pinned["roles"] = roles
    with db.connect() as con, pytest.raises(_Routed):
        candidates.route_role(con, pinned, {"id": "r1", "gear": size, "risk": {"size_class": size}}, "executor",
                              task_id="T1", probe=False, **kw)
    return seen


def _has_opus_low(request):
    return any(c["model_id"].startswith("claude-opus-") and c["effort"] == "low" for c in request["candidates"])


def test_only_a_frontend_l_task_gets_opus_low(monkeypatch, tmp_path):
    heavy = _request(monkeypatch, tmp_path, "L")
    assert heavy["preferred_seed"][0]["frontend_lead"] == "descriptor domain is ui" and _has_opus_low(heavy)
    plain = _request(monkeypatch, tmp_path, "L", domain="backend")
    assert plain["preferred_seed"] == slates.ideal_seed("L") and not _has_opus_low(plain)
    # A route already chosen for the task is checked again as it is, whatever the task looks like now.
    assert _has_opus_low(_request(monkeypatch, tmp_path, "L", domain="backend", exact="claude@2/claude-opus-5-6@low"))


def _allow_opus_low(monkeypatch, sizes=None):
    rule = {"role": "executor", "route": "claude/claude-opus-5-6@low", "state": "allow", **({"sizes": sizes} if sizes else {})}
    policy = {"denied": [], "role_rules": [rule], "strict_roles": [], "ceilings": {}, "ceiling_sources": {},
              "overkill": [], "sources": {"role_rules": "user"}}
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [policy])


@pytest.mark.parametrize("sizes, kept", [(None, True), (["L"], True), (["XL"], False)])
def test_a_user_allow_keeps_opus_low_on_any_l_task(monkeypatch, tmp_path, sizes, kept):
    _allow_opus_low(monkeypatch, sizes)
    assert _has_opus_low(_request(monkeypatch, tmp_path, "L", domain="backend")) is kept


@pytest.mark.parametrize("key", ["preferred_seed", "preferred_seed_by_size"])
def test_a_users_own_list_keeps_opus_low_on_any_l_task(monkeypatch, tmp_path, key):
    seed = [{"harness": "claude", "model_id": "claude-opus-5-6", "effort": "low"}]
    roles = {"executor": {key: {"L": seed} if key.endswith("size") else seed}}
    assert _has_opus_low(_request(monkeypatch, tmp_path, "L", domain="backend", roles=roles))


@pytest.mark.parametrize("size", ["S", "M", "L"])
def test_the_live_switch_turns_every_frontend_order_off(monkeypatch, tmp_path, size):
    off = _request(monkeypatch, tmp_path, size, switch=True, live="false")
    assert off["preferred_seed"] == slates.ideal_seed(size)
    on = _request(monkeypatch, tmp_path, size, switch=False, live="true")
    assert on["preferred_seed"] != slates.ideal_seed(size)


def test_the_switch_must_be_a_boolean():
    assert office_config._validate_frontend_gemini({"routing": {"frontend_gemini": "off"}})
    assert not office_config._validate_frontend_gemini({"routing": {"frontend_gemini": False}})
    assert not office_config._validate_frontend_gemini({})
