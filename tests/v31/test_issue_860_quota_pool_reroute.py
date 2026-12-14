"""#860: quota stalls are provider availability, never hidden policy denies."""
from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest

from office import dispatch, routing


def test_only_known_opencode_free_routes_share_a_quota_pool():
    a = routing.shared_quota_pool_key("opencode", "glm-5.3-flash-free")
    b = routing.shared_quota_pool_key("opencode", "deepseek-v4.1-flash-free")
    assert a and a == b
    assert a in routing._demotion_keys({"harness": "opencode", "invocation_model_id": "glm-5.3-flash-free",
                                       "effort": "max"})
    assert a in routing._demotion_keys({"harness": "opencode", "invocation_model_id": "deepseek-v4.1-flash-free",
                                       "effort": "low"})
    assert routing.shared_quota_pool_key("opencode", "paid-model") is None
    assert routing.shared_quota_pool_key("agy", "glm-5.3-flash-free") is None
    assert routing.shared_quota_pool_key("codex", "gpt-6.1-sol") is None


def test_actual_router_skips_same_pool_fallback_then_recovers_after_ttl():
    """Exercise the real router, not only the pool-key helper."""
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE route_cooldowns(route TEXT PRIMARY KEY, expires_at TEXT, updated_at TEXT)")
    con.execute("CREATE TABLE dispatches(id TEXT, money_estimate REAL, money_actual REAL, triple TEXT)")
    key = routing.shared_quota_pool_key("opencode", "glm-5.3-flash-free")

    def candidate(harness, model, effort):
        return {"harness": harness, "harness_version": "1.0.0", "model_id": model,
                "invocation_model_id": model, "effort": effort, "capabilities": [],
                "route_status": "available", "quota": {"status": "ok", "tightest_remaining_percent": 90},
                "benchmark_indexes": {}, "cost_per_million_input_tokens": 0,
                "cost_per_million_output_tokens": 0}

    def choose(*, independent=True):
        rows = [candidate("opencode", "glm-5.3-flash-free", "max"),
                candidate("opencode", "deepseek-v4.1-flash-free", "max")]
        if independent:
            rows.append(candidate("codex", "gpt-6-luna", "high"))
        return routing.route({
            "role": "code_reviewer", "candidates": rows, "allow_free_models": True,
            "preferred_seed": [{"model_id": "glm-5.3-flash-free"},
                               {"model_id": "deepseek-v4.1-flash-free"},
                               {"model_id": "gpt-6-luna"}],
            "policy": {"required_capabilities": [], "cost_policy": "balanced"}
        }, connection=con)

    assert choose()["selected"] == "opencode@1/glm-5.3-flash-free@max"
    con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?)",
                (key, "2999-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    during = choose()
    assert during["selected"] == "codex@1/gpt-6-luna@high", during
    same_pool = [r for r in during["rejected"] if r.get("category") == "route-demoted"]
    assert len(same_pool) == 2 and all(r["candidate"].startswith("opencode@") for r in same_pool)
    exhausted = choose(independent=False)
    assert exhausted["status"] == "no_qualifying_candidate" and exhausted["selected"] is None
    con.execute("UPDATE route_cooldowns SET expires_at='2000-01-01T00:00:00+00:00' WHERE route=?", (key,))
    after = choose()
    assert after["selected"] == "opencode@1/glm-5.3-flash-free@max", after


def test_repeated_usage_limits_each_get_the_same_short_cooldown(env):
    """#860 doubled the cooldown on each repeat hit, up to local midnight. Rico 2026-12-06 (#1501 addendum): "The cool
    down should just take 10mins and should be revokable." A repeat hit cools the route again for the same short
    stretch; nothing escalates to a long bench."""
    from office import cooldowns
    assert cooldowns.ttl(None) == timedelta(minutes=10)
    assert cooldowns.ttl({"quota": {"cooldown_minutes": 10}}) == cooldowns.ttl(None)


def test_credit_balance_wall_text_matches_the_quota_signatures_1194():
    from office import gates
    wall = "⚠ Your AI credits balance is too low to continue."
    assert dispatch._usage_limit(wall) is not None
    assert gates._quota_signature(wall)
    assert dispatch.route_failure("nonzero", wall)[0] == "quota"
    # A prompt echo below the wall means the agent went on.
    assert dispatch._usage_limit(wall + "\n> continue") is None


PI_CREDIT_400 = ('400 {"type":"error","error":{"type":"invalid_request_error","message":"Your credit balance is too '
                 'low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits."}}')


def test_pi_anthropic_credit_balance_400_is_quota_everywhere():
    """#771: pi's exact Anthropic text is a quota wall in every classifier, not a model or auth fault."""
    from office import gates
    assert dispatch._usage_limit(PI_CREDIT_400)
    assert gates._quota_signature(PI_CREDIT_400)
    reason, _ = dispatch.route_failure("nonzero", PI_CREDIT_400)
    assert reason == "quota"
