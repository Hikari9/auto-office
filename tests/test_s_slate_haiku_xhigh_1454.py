"""S executor slate (#1555): Terra medium and Haiku 5.5 xhigh are rung 1 peers, conditional Helium
medium (which took Hydrogen's executor rung 2026-12-20) is rung 2. Sonnet medium is off the slate. Literal expectations, not derived from the YAML.

These tests use the shipped policy alone (no user policy) unless a test says otherwise. claude/claude-haiku-5-5@xhigh is
`dispatchable: true` in catalog/routes.tsv on its exact probe of 2026-11-27, so the S decision needs no user allow."""
from pathlib import Path

import pytest
import yaml

from office import adapters, candidates, executor_slates as slates, route_policy, routing

ROOT = Path(__file__).resolve().parents[1]
CLAUDE_VERSION = "2.1.337"
S_SLATE = [("codex", "gpt-6.1-terra", "medium"), ("claude", "claude-haiku-5-5", "xhigh"),
           ("agy", "gemini-helium", "medium")]


def _cand(harness, model, effort, version=CLAUDE_VERSION):
    return {"harness": harness, "model_id": model, "effort": effort,
            "invocation_model_id": model, "harness_version": version}


def _haiku_xhigh(scores=None):
    return {**_cand("claude", "claude-haiku-5-5", "xhigh"), "benchmark_indexes": scores or {}}


def test_s_slate_has_terra_medium_and_haiku_xhigh_peers_then_conditional_helium():
    rows = slates.POLICY["executor_preferred"]["S"]
    assert [(r["harness"], r["model_id"], r["effort"]) for r in rows] == S_SLATE
    assert [r["rung"] for r in rows] == [1, 1, 2]
    assert [r.get("conditional", False) for r in rows] == [False, False, True]
    assert not any(r["model_id"].startswith("claude-sonnet-") for r in rows)
    assert [(r["harness"], r["model_id"], r["effort"]) for r in slates.ideal_seed("S")] == [
        (h, m, e) for h, m, e in S_SLATE]


def test_haiku_xhigh_has_no_published_engineering_score_so_the_s_floor_needs_the_owner_exception():
    # A candidate with no score in the live index (the shipped catalog row now carries 36; see test_ei_repin_2026_12_19).
    cand = _haiku_xhigh()
    assert slates.benchmark_gate(cand, "S", slates.POLICY) is not None, "no score: the gate fails closed"
    waiver = slates.floor_exception(cand, "S", "executor", slates.POLICY)
    assert waiver is not None and waiver["exception"] == "haiku-xhigh-s-owner-authorized-floor"
    assert waiver["waived"].startswith(f"{slates.INDEX} >= 33")
    for size in ("XS", "M", "L", "XL"):
        assert slates.floor_exception(cand, size, "executor", slates.POLICY) is None, size
    assert slates.floor_exception(cand, "S", "code_reviewer", slates.POLICY) is None


def test_the_owner_exception_never_covers_a_haiku_xhigh_score_or_another_effort():
    below = _haiku_xhigh({slates.INDEX: 30})
    assert slates.floor_exception(below, "S", "executor", slates.POLICY) is None
    assert slates.benchmark_gate(below, "S", slates.POLICY) is not None
    assert slates.floor_exception({**_haiku_xhigh(), "effort": "high"}, "S", "executor", slates.POLICY) is None


def test_the_owner_exception_is_not_granted_to_another_model_or_harness_at_s_xhigh():
    assert slates.floor_exception(_cand("claude", "claude-sonnet-5-5", "xhigh"), "S", "executor", slates.POLICY) is None
    assert slates.floor_exception(_cand("pi", "claude-haiku-5-5", "xhigh"), "S", "executor", slates.POLICY) is None


def test_shipped_role_policy_allows_haiku_xhigh_at_s_only_and_denies_it_unsized():
    cand = _cand("claude", "claude-haiku-5-5", "xhigh")
    states = {size: route_policy.effective_role_state(cand, "executor", [], size) for size in route_policy.SIZES}
    assert {size: (rule["state"], rule["source"]) for size, rule in states.items()} == {
        "XS": ("deny", "shipped"), "S": ("allow", "shipped"), "M": ("deny", "shipped"),
        "L": ("deny", "shipped"), "XL": ("deny", "shipped")}
    unsized = route_policy.effective_role_state(cand, "executor", [], None)
    assert (unsized["state"], unsized["source"]) == ("deny", "shipped"), "an unknown size is never admitted"
    max_s = route_policy.effective_role_state(_cand("claude", "claude-haiku-5-5", "max"), "executor", [], "S")
    assert max_s["state"] == "deny"


def test_a_user_allow_for_haiku_xhigh_at_s_keeps_the_s_state_allow_and_only_relabels_its_source():
    cand = _cand("claude", "claude-haiku-5-5", "xhigh")
    user = route_policy.user_policy({"routing": {"user_policy": {"role_rules": [
        {"role": "executor", "route": "claude/claude-haiku-5-5@xhigh", "state": "allow", "sizes": ["S"]}]}}})
    shipped = route_policy.effective_role_state(cand, "executor", [], "S")
    with_user = route_policy.effective_role_state(cand, "executor", [user], "S")
    assert (shipped["state"], shipped["source"]) == ("allow", "shipped"), "the shipped allow alone admits S"
    assert (with_user["state"], with_user["source"]) == ("allow", "user")


def test_neon_is_denied_at_every_effort_as_an_xs_s_or_m_executor_in_the_shipped_role_policy():
    for size in ("XS", "S", "M"):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            rule = route_policy.effective_role_state(_cand("agy", "gemini-4-neon", effort, "1.5.23"), "executor", [], size)
            assert (rule["state"], rule["source"]) == ("deny", "shipped"), (size, effort)


def test_default_config_ships_no_active_harness_preference():
    data = yaml.safe_load((ROOT / "config" / "config.default.yaml").read_text(encoding="utf-8"))
    found = []

    def walk(node):
        if isinstance(node, dict):
            found.extend(key for key in node if str(key).startswith("harness_preference"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    assert found == []


# Majors key the shipped role rules (claude@2, agy@1, codex@2); an unlisted harness gets a placeholder major.
ROUTE_VERSIONS = {"claude": CLAUDE_VERSION, "agy": "1.5.13", "codex": "2.0.0"}


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(adapters, "installed", lambda a: True)
    monkeypatch.setattr(adapters, "route_version", lambda harness, *args: ROUTE_VERSIONS.get(harness, "1.0.0"))


def _is_haiku_xhigh(cand):
    return (cand["harness"], cand["invocation_model_id"], cand["effort"]) == ("claude", "claude-haiku-5-5", "xhigh")


def _s_decision(built, user_policies=None):
    """An offline executor decision for an S run over real catalog candidates: the shipped executor floor, no probe.
    `user_policies` rides in the request as route_role sends it when the user has routing rules."""
    return routing.route({
        **({"user_policies": user_policies} if user_policies else {}),
        "role": "executor",
        "playbook": "Change",
        "policy": {"required_capabilities": ["builder"],
                   "floor": {"min_effort": "none", "allowed_sources": ["local-evidence:", "documented:"],
                             "min_benchmark_index": {"index_name": slates.INDEX, "min_score": 31}},
                   "quota_reserve_percent": 5},
        "context": {"gear": "S", "size_class": "S"},
        "allow_free_models": True,
        "cost_policy": "balanced",
        "routing_seed": "s-slate-1454",
        "adaptive_config": {"exploration": {"rate": 0.0}, "competitive_band": 0.0},
        "preferred_seed": slates.ideal_seed("S"),
        "slate_anchor": True,  # what route_role sets for a size-slate seed
        "candidates": built,
    })


def test_with_an_empty_user_policy_haiku_xhigh_qualifies_for_s_and_routing_selects_a_route(installed):
    # The effective S slate lists it at rung 1 with no user config (test_route_policy_effective.py). Routing then
    # ranks qualifying routes by adaptive fit, so this asserts eligibility and a selection, not that Haiku wins.
    built, _ = candidates.build_candidates(None, "executor", probe=False, user_policies=[], task_size="S")
    haiku_ids = {routing.candidate_id(c) for c in built if _is_haiku_xhigh(c)}  # the canonical and alias rows
    assert haiku_ids, "the shipped S allow and dispatchable row must build a candidate"
    decision = _s_decision(built)
    assert decision["status"] == "selected", decision["rejected"]
    assert haiku_ids & set(decision["qualifying"]), decision["qualifying"]


def test_a_user_allow_for_haiku_xhigh_at_s_changes_nothing_in_the_s_decision(installed):
    user = route_policy.user_policy({"routing": {"user_policy": {"role_rules": [
        {"role": "executor", "route": "claude/claude-haiku-5-5@xhigh", "state": "allow", "sizes": ["S"]}]}}})
    # route_role passes user_policies=[] to the build and the live allows as allow_policies, and sends the
    # policies in the routing request. Mirror both, so the comparison is between two different inputs.
    plain_built, _ = candidates.build_candidates(None, "executor", probe=False, user_policies=[], task_size="S")
    allowed_built, _ = candidates.build_candidates(None, "executor", probe=False, user_policies=[],
                                                   allow_policies=[user], task_size="S")
    plain = _s_decision(plain_built)
    allowed = _s_decision(allowed_built, user_policies=[user])
    assert plain["status"] == allowed["status"] == "selected"
    assert routing.candidate_id(plain["candidate"]) == routing.candidate_id(allowed["candidate"])
    assert plain["qualifying"] == allowed["qualifying"]
    assert [r["candidate"] for r in plain["rejected"]] == [r["candidate"] for r in allowed["rejected"]]


def test_routing_rejects_every_neon_build_as_an_s_executor_at_stage_one(installed):
    built, _ = candidates.build_candidates(None, "executor", probe=False, user_policies=[], task_size="S")
    neon = [c for c in built if c["model_id"] == "gemini-4-neon"]
    assert neon, "Neon must build a candidate, or this test proves nothing"
    decision = _s_decision(built)
    rejected = {r["candidate"]: r for r in decision["rejected"]}
    for c in neon:
        cid = routing.candidate_id(c)
        assert rejected.get(cid, {}).get("category") == "role-deny", (cid, rejected.get(cid))
        assert cid not in decision["qualifying"], cid
