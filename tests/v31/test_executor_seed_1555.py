"""#1555: executor preference peers, effort boundaries and hard floor/quota gates.

Synthetic routing decisions prove policy behavior only, never live model qualification.
"""
from __future__ import annotations

import pytest

from office import candidates, executor_slates, route_policy, route_probe, routing, shipped_catalog
from test_issue_1428_intelligence_floor import _cand, _policy, _request

VERSIONS = {"claude": "2.1.337", "codex": "0.170.0", "agy": "1.5.23"}
SIZES = ("XS", "S", "M", "L", "XL")
# Independent literal owner expectations, including the exact harness and effort.
ROWS = [
    ("XS", "codex", "gpt-6.1-terra", "low"),
    ("XS", "claude", "claude-haiku-5-5", "high"),
    ("S", "codex", "gpt-6.1-terra", "medium"),
    ("S", "claude", "claude-haiku-5-5", "xhigh"),
    ("M", "codex", "gpt-6.1-terra", "high"),
    ("M", "claude", "claude-sonnet-5-6", "high"),
    ("L", "claude", "claude-opus-5-6", "low"),
    ("L", "agy", "gemini-4-neon", "medium"),
    ("L", "codex", "gpt-6.2-sol", "medium"),
    ("XL", "codex", "gpt-6.2-sol", "high"),
    ("XL", "claude", "claude-opus-5-6", "high"),
    ("XL", "agy", "gemini-4-neon", "high"),
]


def candidate(harness, model, effort, score=65):
    return _cand(model, effort, score, harness=harness, harness_version=VERSIONS[harness])


def decision(size, rows, **kwargs):
    return routing.route(_request(size, rows, preferred_seed=executor_slates.ideal_seed(size), **kwargs))


@pytest.mark.parametrize("size", [*SIZES, None])
@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_claude_opus_exact_size_effort_allow_boundary(size, effort):
    row = candidate("claude", "claude-opus-5-6", effort)
    effective = route_policy.effective_role_state(row, "executor", [], size)
    if effort == "low":  # #1852: allowed at L, for frontend-heavy tasks; neutral elsewhere as before #1555.
        expected = ("allow", "shipped") if size == "L" else ("neutral", "default")
    elif effort == "medium" and size == "L":
        expected = ("neutral", "default")  # #1852: no longer an automatic route, still open to a named one.
    elif size is None and effort in {"medium", "high"}:
        expected = ("neutral", "default")  # An unsized conformance probe is not an executor allow.
    else:
        state = "allow" if (size, effort) in {("XL", "high")} else "deny"
        expected = (state, "shipped")
    assert (effective["state"], effective["source"]) == expected


@pytest.mark.parametrize("size", SIZES)
def test_neutral_opus_low_keeps_the_automatic_size_restriction_and_floor(size):
    # The L lane admits only Opus low (size_efforts, #1852). route_role holds it back from a task that is not
    # frontend-heavy before this decision (tests/test_issue_1852_frontend_slate.py).
    row = candidate("claude", "claude-opus-5-6", "low")
    result = decision(size, [row])
    if size not in ("L", "XL"):
        assert result["status"] == "no_qualifying_candidate", result
        assert any(r.get("category") == "size-model-restriction" for r in result["rejected"])
    else:
        assert result["selected"] == routing.candidate_id(row), result
        below = candidate("claude", "claude-opus-5-6", "low", executor_slates.POLICY["floors"][size] - 0.25)
        blocked = decision(size, [below])
        assert blocked["status"] == "no_qualifying_candidate", blocked
        assert any(r["candidate"] == routing.candidate_id(below) and r["stage"] == 4 for r in blocked["rejected"])


@pytest.mark.parametrize("effort", ["medium", "high"])
@pytest.mark.parametrize("bound", [False, True], ids=["unbound-manual", "bound-run"])
def test_unsized_opus_conformance_probe_is_not_role_denied(effort, bound, monkeypatch):
    # Probing must be possible before a fresh exact conformance result can exist.
    monkeypatch.setattr(candidates, "live_user_policies", lambda repo_root: [])
    run = {"repo_root": "/probe-repo"} if bound else None
    row = candidate("claude", "claude-opus-5-6", effort)
    assert route_probe._denial(row, run, {}) is None


@pytest.mark.parametrize("effort", ["medium", "high"])
@pytest.mark.parametrize("source", ["user", "repo"])
@pytest.mark.parametrize("deny_kind", ["role", "legacy"])
def test_unsized_opus_probe_still_honors_the_live_exact_user_deny(effort, source, deny_kind, monkeypatch):
    spec = f"claude/claude-opus-5-6@{effort}"
    if deny_kind == "role":
        policy = _policy({"role": "executor", "route": spec, "state": "deny"})
        policy["sources"]["role_rules"] = source
    else:
        policy = _policy()
        policy.update(denied=[spec], sources={"denied_models": source})
    monkeypatch.setattr(candidates, "live_user_policies", lambda repo_root: [policy])
    run = {"repo_root": "/probe-repo"} if source == "repo" else None
    denial = route_probe._denial(candidate("claude", "claude-opus-5-6", effort), run, {})
    assert denial is not None and denial[0] == "route-denied"
    assert source in denial[1]


@pytest.mark.parametrize("effort", ["medium", "high"])
@pytest.mark.parametrize("context", [{}, {"gear": "retired-preset"}], ids=["no-gear", "legacy-gear"])
@pytest.mark.parametrize("classification_required", [None, False], ids=["flag-absent", "flag-false"])
def test_unsized_opus_is_never_automatically_selected(effort, context, classification_required):
    row = candidate("claude", "claude-opus-5-6", effort)
    request = _request(None, [row])
    request["context"] = dict(context)
    if classification_required is not None:
        request["require_classified_executor_size"] = classification_required
    result = routing.route(request)
    assert result["status"] == "no_qualifying_candidate", result
    assert result["selected"] is None
    assert any(r["candidate"] == routing.candidate_id(row) and r["stage"] == 1
               and r.get("category") in {"role-deny", "size-model-restriction"} for r in result["rejected"])


@pytest.mark.parametrize("size,effort", [
    ("XS", "medium"), ("XS", "high"), ("S", "medium"), ("S", "high"),
    ("M", "medium"), ("M", "high"), ("L", "high"), ("XL", "medium"),
])
@pytest.mark.parametrize("context", [{}, {"gear": "retired-preset"}], ids=["no-gear", "legacy-gear"])
@pytest.mark.parametrize("size_location", ["request", "context"])
def test_opus_outside_size_boundary_cannot_use_legacy_or_missing_gear(size, effort, context, size_location):
    row = candidate("claude", "claude-opus-5-6", effort)
    request = _request(None, [row])
    request["context"] = dict(context)
    request["require_classified_executor_size"] = False
    (request if size_location == "request" else request["context"])["size_class"] = size
    result = routing.route(request)
    assert result["status"] == "no_qualifying_candidate", result
    assert result["selected"] is None
    assert any(r["candidate"] == routing.candidate_id(row) and r["stage"] == 1
               and r.get("category") in {"role-deny", "size-model-restriction"} for r in result["rejected"])


@pytest.mark.parametrize("effort", ["medium", "high"])
def test_unsized_model_restriction_changes_only_the_executor_opus_boundary(effort):
    opus = candidate("claude", "claude-opus-5-6", effort)
    assert executor_slates.model_restriction(opus, None, role="executor") is not None
    assert executor_slates.model_restriction(opus, None, role="worker") is None
    sonnet = candidate("codex", "claude-sonnet-5-5", "high")
    assert executor_slates.model_restriction(sonnet, None, role="executor") is None


@pytest.mark.parametrize("effort,size", [("low", "L"), ("high", "XL")])
def test_discovery_pool_keeps_the_opus_size_guard_without_changing_worker_or_other_models(effort, size):
    opus = candidate("claude", "claude-opus-5-6", effort)
    gate = routing._pool_gate(opus, {"builder"}, None, "Change", set(), policy_size=None, role="executor")
    assert gate is not None and gate[0] == 1
    assert routing._pool_gate(opus, {"builder"}, None, "Change", set(), policy_size=size, role="executor") is None
    assert routing._pool_gate(opus, {"builder"}, None, "Change", set(), policy_size=None, role="worker") is None
    sonnet = candidate("codex", "claude-sonnet-5-5", "high")
    assert routing._pool_gate(sonnet, {"builder"}, None, "Change", set(), policy_size=None, role="executor") is None


@pytest.mark.parametrize("effort", ["medium", "high"])
def test_manual_opus_probe_returns_its_fresh_cache_until_the_user_denies_it(effort, tmp_path, monkeypatch):
    # Reuse fake installed-harness metadata, not the shipped-denial-removing fixture.
    from test_route_probe import World, _write_policy, kinds
    world = World(tmp_path, monkeypatch)
    world.script(version=f"{VERSIONS['claude']} (Claude Code)")
    probe_calls = []

    def synthetic_probe(reservation, row, adapter):
        probe_calls.append(reservation["attempt_id"])
        return "pass", None, "synthetic result for the cache-policy regression"

    monkeypatch.setattr(route_probe, "_run_probe", synthetic_probe)
    con = world.con()
    spec = f"claude/claude-opus-5-6@{effort}"
    row = route_probe.candidate_from_spec(spec)
    assert row["harness_version"] == VERSIONS["claude"]
    context = {"origin": "manual", "config": world.config(enabled=False)}
    first = route_probe.ensure(con, None, row, attempt_id="opus-first", context=context)
    assert isinstance(first, dict) and first["result"] == "pass", first
    cached = route_probe.ensure(con, None, row, attempt_id="opus-cached", context=context)
    assert isinstance(cached, dict) and cached["result"] == "pass", cached
    assert cached["cached"] and cached["freshness"] == "cached-fresh"
    assert cached["source_attempt_id"] == "opus-first"
    assert kinds(con, "opus-cached") == ["probe-cache-hit"]
    assert probe_calls == ["opus-first"] and world.launches() == []
    _write_policy(world.tmp / "user-config.yaml", [spec])
    refused = route_probe.ensure(con, None, row, attempt_id="opus-denied", context=context)
    assert refused == route_probe.Refused("route-denied")
    assert route_probe.status(con, row)["result"] == "pass"  # The cache still exists; policy vetoes its use.
    assert kinds(con, "opus-denied") == ["probe-refused"]
    assert probe_calls == ["opus-first"] and world.launches() == []


@pytest.mark.parametrize("effort", ["medium", "high"])
def test_unsized_opus_model_restriction_preserves_explicit_manual_route(effort):
    row = candidate("claude", "claude-opus-5-6", effort)
    policy = _policy({"role": "executor", "route": f"claude/claude-opus-5-6@{effort}", "state": "allow"})
    request = _request(None, [row], user_policies=[policy])
    request.update(context={}, manual_route=True, declared_route=routing.candidate_id(row))
    result = routing.route(request)
    assert result["status"] == "selected", result
    assert result["selected"] == routing.candidate_id(row)


@pytest.mark.parametrize("size", [*SIZES, None])
@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_agy_opus_remains_denied_for_every_executor_lane(size, effort):
    effective = route_policy.effective_role_state(candidate("agy", "claude-opus-5-5", effort), "executor", [], size)
    assert (effective["state"], effective["source"]) == ("deny", "shipped")


@pytest.mark.parametrize("size", SIZES)
def test_sol_medium_is_l_only_even_when_its_score_clears_every_floor(size):
    sol = candidate("codex", "gpt-6.2-sol", "medium")
    state = route_policy.effective_role_state(sol, "executor", [], size)
    assert state["state"] == ("allow" if size == "L" else "deny")
    result = decision(size, [sol])
    assert result["status"] == ("selected" if size == "L" else "no_qualifying_candidate"), result
    if size != "L":
        assert any(row.get("category") == "role-deny" for row in result["rejected"])


@pytest.mark.parametrize("size,harness,model,effort", ROWS)
@pytest.mark.parametrize("user_allow", [False, True])
def test_every_seed_keeps_the_executor_floor_even_under_a_size_scoped_allow(size, harness, model, effort, user_allow):
    # A numeric below-floor score must not use the missing-score Haiku xhigh exception.
    row = candidate(harness, model, effort, executor_slates.POLICY["floors"][size] - 0.25)
    policies = [_policy({"role": "executor", "route": f"{harness}/{model}@{effort}",
                         "state": "allow", "sizes": [size]})] if user_allow else []
    result = decision(size, [row], user_policies=policies)
    assert result["status"] == "no_qualifying_candidate", result
    assert any(r["candidate"] == routing.candidate_id(row) and r["stage"] == 4 for r in result["rejected"])
    assert result["selected"] is None


@pytest.mark.parametrize("size,harness,model,effort", ROWS)
def test_every_nonconditional_seed_clears_its_real_pinned_floor_or_exact_haiku_exception(size, harness, model, effort):
    rows = {shipped_catalog.key(row): row for row in shipped_catalog.load()["models"]}
    row = {**rows[f"{harness}/{model}@{effort}"], "harness": harness}
    exception = executor_slates.floor_exception(row, size, "executor")
    if (model, effort) == ("claude-haiku-5-5", "xhigh"):
        # AA published 36 on 2026-12-19, so Haiku xhigh clears S 33 on its score and its exception is dormant.
        assert row["benchmark_indexes"][executor_slates.INDEX] == 36
    assert exception is None
    assert executor_slates.benchmark_gate(row, size) is None


def test_size_scoped_allow_and_seed_never_make_subfloor_route_a_fallback():
    low = candidate("claude", "claude-haiku-5-5", "high", 32)
    good = candidate("claude", "claude-sonnet-5-6", "high", 42)
    policies = [_policy({"role": "executor", "route": "claude/claude-haiku-5-5@high",
                         "state": "allow", "sizes": ["M"]})]
    preferred = [{"harness": "claude", "model_id": "claude-haiku-5-5", "effort": "high", "rung": 1}]
    first = routing.route(_request("M", [low, good], user_policies=policies, preferred_seed=preferred))
    assert first["selected"] == routing.candidate_id(good)
    benched = {**good, "quota": {"status": "ok", "tightest_remaining_percent": 0}}
    fallback = routing.route(_request("M", [low, benched], user_policies=policies, preferred_seed=preferred))
    assert fallback["status"] == "protected_quota_would_be_consumed", fallback
    assert fallback["selected"] is None
    assert any(r["candidate"] == routing.candidate_id(low) and r["stage"] == 4 for r in fallback["rejected"])


@pytest.mark.parametrize("model", ["gemini-helium", "gemini-4-hydrogen"])
@pytest.mark.parametrize("size,effort", [("XS", "low"), ("S", "medium"), ("M", "high")])
def test_equal_peer_preference_never_activates_helium_or_hydrogen_without_its_gate(size, effort, model):
    gemini = candidate("agy", model, effort)
    result = decision(size, [gemini])
    assert result["status"] == "no_qualifying_candidate"
    assert any(row.get("category") == "hydrogen-safety" for row in result["rejected"])
    # Helium holds the conditional executor rung since the 2026-12-20 cutover; Hydrogen has none.
    conditional = [row for row in executor_slates.POLICY["executor_preferred"][size] if row.get("conditional")]
    assert len(conditional) == 1 and conditional[0]["model_id"] == "gemini-helium"


def test_xl_high_peers_share_one_rung_and_each_can_survive_the_others_quota_exhaustion():
    peers = [candidate("codex", "gpt-6.2-sol", "high"), candidate("claude", "claude-opus-5-6", "high"),
             candidate("agy", "gemini-4-neon", "high")]
    assert [row["rung"] for row in executor_slates.ideal_seed("XL")] == [1, 1, 1]
    for survivor in peers:
        pool = [row if row is survivor else {**row, "quota": {"status": "ok", "tightest_remaining_percent": 0}}
                for row in peers]
        result = decision("XL", pool)
        assert result["selected"] == routing.candidate_id(survivor), result
        assert result["qualifying"] == [routing.candidate_id(survivor)]


def test_opus_medium_is_never_an_automatic_l_route_but_a_named_one_still_runs():
    # #1852: Sonnet high replaces Opus on an ordinary L task.
    opus = candidate("claude", "claude-opus-5-6", "medium", 46.2)
    assert all(row["model_id"] != opus["model_id"] for row in executor_slates.ideal_seed("L"))
    assert decision("L", [opus])["status"] == "no_qualifying_candidate"
    named = routing.route({**_request("L", [opus], preferred_seed=executor_slates.ideal_seed("L")), "manual_route": True,
                           "exact_route": routing.candidate_id(opus)})
    assert named["selected"] == routing.candidate_id(opus), named


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
def test_opus_executor_effort_change_does_not_promote_high_in_review_roles(role):
    low = route_policy.effective_role_state(candidate("claude", "claude-opus-5-6", "low"), role, [], None)
    assert low["state"] == "allow"
    for effort in ("medium", "high", "xhigh", "max"):
        assert route_policy.effective_role_state(candidate("claude", "claude-opus-5-6", effort), role, [], None)["state"] == "deny"


# The worker role historically shared these preferences. #1555 changes executor only.
WORKER_SEEDS = {
    "XS": [("claude", "claude-haiku-5-5", "high", 1), ("agy", "gemini-4-hydrogen", "low", 1),
           ("codex", "gpt-6.1-terra", "low", 2)],
    "S": [("claude", "claude-haiku-5-5", "xhigh", 1), ("codex", "gpt-6.1-terra", "medium", 2),
          ("agy", "gemini-4-hydrogen", "medium", 3)],
    "M": [("claude", "claude-sonnet-5-6", "high", 1), ("agy", "gemini-4-hydrogen", "high", 1),
          ("codex", "gpt-6.1-terra", "high", 2)],
    "L": [("claude", "claude-sonnet-5-6", "high", 1), ("agy", "gemini-4-neon", "high", 2),
          ("hermes", "claude-sonnet-5-6", "high", 3), ("agy", "claude-sonnet-5-5", "high", 4),
          ("codex", "gpt-6.1-terra", "high", 5)],
    "XL": [("claude", "claude-opus-5-6", "medium", 1), ("agy", "gemini-4-neon", "high", 2),
           ("codex", "gpt-6.2-sol", "high", 3)],
}


@pytest.mark.parametrize("size,expected", WORKER_SEEDS.items())
def test_worker_effective_seed_preserves_every_existing_size_rung(size, expected):
    from office import candidates
    seed = candidates._preferred_seed({}, {"gear": size}, size, role="worker")
    assert [(r["harness"], r["model_id"], r["effort"], r["rung"]) for r in seed] == expected
    assert seed == executor_slates.ideal_seed(size, role="worker")


def test_opus_xl_effort_inference_changes_only_for_executor():
    from office import candidates
    assert candidates.infer_route("XL", "executor", "claude", "claude-opus-5-6")["effort"] == "high"
    assert candidates.infer_route("XL", "worker", "claude", "claude-opus-5-6")["effort"] == "medium"


def test_worker_retains_the_opus_xl_restriction_for_normal_and_discovery_routes():
    opus = candidate("claude", "claude-opus-5-6", "medium")
    seed = executor_slates.ideal_seed("L", role="worker")
    result = routing.route(_request("L", [opus], role="worker", preferred_seed=seed))
    assert result["status"] == "no_qualifying_candidate"
    assert any(row.get("category") == "size-model-restriction" for row in result["rejected"])
    probe = {**opus, "route_status": "untried"}
    gate = routing._pool_gate(probe, {"builder"}, None, "Change", set(), policy_size="L", role="worker")
    assert gate and gate[0] == 1 and "XL" in gate[1]
    low = {**opus, "effort": "low"}
    assert executor_slates.model_restriction(low, "L", role="executor") is None
    assert executor_slates.model_restriction(low, "L", role="worker") is not None


def test_legacy_policy_without_worker_snapshot_keeps_its_shared_behavior():
    legacy = {k: v for k, v in executor_slates.POLICY.items()
              if k not in ("worker_preferred", "worker_model_restrictions")}
    for size in SIZES:
        assert executor_slates.ideal_seed(size, legacy, role="worker") == executor_slates.ideal_seed(size, legacy)
    opus = candidate("claude", "claude-opus-5-6", "low")
    assert executor_slates.model_restriction(opus, "L", legacy, role="worker") is None
