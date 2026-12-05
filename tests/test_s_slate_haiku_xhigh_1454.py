"""S executor slate (Rico 2026-12-04 13:46): Haiku 5.5 xhigh is rung 1, Terra medium rung 2, conditional Hydrogen
medium rung 3. Sonnet medium is off the slate. Literal expectations, not derived from the YAML.

These tests use the shipped policy alone (no user policy) unless a test says otherwise. claude/claude-haiku-5-5@xhigh is
`dispatchable: true` in catalog/routes.tsv on its exact probe of 2026-11-27, so the S decision needs no user allow."""
from pathlib import Path

import pytest
import yaml

from office import adapters, candidates, executor_slates as slates, route_policy, routing

ROOT = Path(__file__).resolve().parents[1]
CLAUDE_VERSION = "2.1.337"
S_SLATE = [("claude", "claude-haiku-5-5", "xhigh"), ("codex", "gpt-6.1-terra", "medium"),
           ("agy", "gemini-4-hydrogen", "medium")]


def _cand(harness, model, effort, version=CLAUDE_VERSION):
    return {"harness": harness, "model_id": model, "effort": effort,
            "invocation_model_id": model, "harness_version": version}


def _haiku_xhigh(scores=None):
    return {**_cand("claude", "claude-haiku-5-5", "xhigh"), "benchmark_indexes": scores or {}}


def test_s_slate_is_haiku_xhigh_then_terra_medium_then_conditional_hydrogen():
    rows = slates.POLICY["executor_preferred"]["S"]
    assert [(r["harness"], r["model_id"], r["effort"]) for r in rows] == S_SLATE
    assert [r["rung"] for r in rows] == [1, 2, 3]
    assert [r.get("conditional", False) for r in rows] == [False, False, True]
    assert "claude-sonnet-5-5" not in {r["model_id"] for r in rows}
    assert [(r["harness"], r["model_id"], r["effort"]) for r in slates.ideal_seed("S")] == [
        (h, m, e) for h, m, e in S_SLATE]


def test_haiku_xhigh_has_no_published_engineering_score_so_the_s_floor_needs_the_owner_exception():
    cand = _haiku_xhigh()
    assert slates.benchmark_gate(cand, "S", slates.POLICY) is not None, "no score: the gate fails closed"
    waiver = slates.floor_exception(cand, "S", "executor", slates.POLICY)
    assert waiver is not None and waiver["exception"] == "haiku-xhigh-s-owner-authorized-floor"
    assert waiver["waived"].startswith(f"{slates.INDEX} >= 37")
    for size in ("XS", "M", "L", "XL"):
        assert slates.floor_exception(cand, size, "executor", slates.POLICY) is None, size
    assert slates.floor_exception(cand, "S", "code_reviewer", slates.POLICY) is None


def test_the_owner_exception_never_covers_a_haiku_xhigh_score_or_another_effort():
    below = _haiku_xhigh({slates.INDEX: 30})
    assert slates.floor_exception(below, "S", "executor", slates.POLICY) is None
    assert slates.benchmark_gate(below, "S", slates.POLICY) is not None
    assert slates.floor_exception({**_haiku_xhigh(), "effort": "high"}, "S", "executor", slates.POLICY) is None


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
ROUTE_VERSIONS = {"claude": "2.1.337", "agy": "1.5.13", "codex": "2.0.0"}


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(adapters, "installed", lambda a: True)
    monkeypatch.setattr(adapters, "route_version", lambda harness, *args: ROUTE_VERSIONS.get(harness, "1.0.0"))


def _is_haiku_xhigh(cand):
    return (cand["harness"], cand["invocation_model_id"], cand["effort"]) == ("claude", "claude-haiku-5-5", "xhigh")


def _s_decision(built):
    """An offline executor decision for an S run over real catalog candidates: the shipped executor floor, no probe."""
    return routing.route({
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


def _outcome(decision):
    """What routing decided, for comparing two decisions: the selection, every rejection and the slate order."""
    selected = decision.get("candidate")
    return (decision["status"], routing.candidate_id(selected) if selected else None,
            [r["candidate"] for r in decision["rejected"]], [r["route"] for r in decision["routing"]["slate"]])


def test_with_an_empty_user_policy_haiku_xhigh_is_a_built_s_candidate_that_routing_does_not_reject(installed):
    # The effective S slate lists it at rung 1 with no user config (test_route_policy_effective.py). Routing then
    # ranks it by adaptive fit, so this asserts eligibility only: no floor, role or dispatch rejection.
    built, _ = candidates.build_candidates(None, "executor", probe=False, user_policies=[], task_size="S")
    assert [c for c in built if _is_haiku_xhigh(c)], "the shipped S allow and dispatchable row must build a candidate"
    decision = _s_decision(built)
    assert not [r for r in decision["rejected"] if r["candidate"].endswith("haiku@xhigh")
                or r["candidate"].endswith("haiku-5-5@xhigh")], decision["rejected"]


def test_a_user_allow_for_haiku_xhigh_at_s_changes_nothing_in_the_s_decision(installed):
    user = route_policy.user_policy({"routing": {"user_policy": {"role_rules": [
        {"role": "executor", "route": "claude/claude-haiku-5-5@xhigh", "state": "allow", "sizes": ["S"]}]}}})
    # route_role passes user_policies=[] and the live allows as allow_policies; mirror that call shape.
    plain, _ = candidates.build_candidates(None, "executor", probe=False, user_policies=[], task_size="S")
    allowed, _ = candidates.build_candidates(None, "executor", probe=False, user_policies=[],
                                             allow_policies=[user], task_size="S")
    assert [routing.candidate_id(c) for c in allowed] == [routing.candidate_id(c) for c in plain]
    assert _outcome(_s_decision(allowed)) == _outcome(_s_decision(plain))
