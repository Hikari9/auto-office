"""#1439: XL executor rung 1 is Opus 5.5 medium; L and below never get Opus."""
from __future__ import annotations

import pytest

from office import executor_slates, guide, routing

ENGINEERING_INDEX = executor_slates.POLICY["benchmark_index"]
OPUS_MEDIUM_XL_SCORE = 53.7490511363636  # catalog/benchmarks.tsv, claude/claude-opus-5-5@medium
OPUS_HIGH_XL_SCORE = 57.8455251623377


def _cand(model: str, effort: str, score: float, harness: str = "claude") -> dict:
    return {
        "harness": harness, "harness_version": "2.1.329",
        "model_id": model, "invocation_model_id": model, "effort": effort,
        "capabilities": ["builder"],
        "invocation_source": "local-evidence: test fixture",
        "benchmark_indexes": {ENGINEERING_INDEX: score},
        "quota": {"status": "ok", "tightest_remaining_percent": 80, "projected_burn_percent": 1},
        "route_status": "available",
        "price_fields": {"input_per_mtok": 1.0, "output_per_mtok": 2.0},
        "speed_fields": {"output_tok_per_s": 100.0, "ttft_ms": 100.0},
        "cost": {"money_estimate": 2.0, "quota_burn": 1, "wall_clock_seconds": 10.0},
    }


def _request(size: str, cands: list[dict], **extra) -> dict:
    return {
        "role": "executor", "playbook": "Change",
        "policy": {
            "required_capabilities": ["builder"],
            "floor": {"min_effort": "none", "allowed_sources": ["local-evidence:"],
                      "min_benchmark_index": {"index_name": ENGINEERING_INDEX, "min_score": 31}},
            "quota_reserve_percent": 5,
        },
        "context": {"gear": size, "size_class": size},
        "allow_free_models": True, "cost_policy": "balanced",
        "routing_seed": "issue-1439-seed",
        "adaptive_config": {"exploration": {"rate": 0.0}, "competitive_band": 0.0},
        "preferred_seed": executor_slates.ideal_seed(size),
        "candidates": cands,
        **extra,
    }


def _opus(effort: str, score: float) -> dict:
    return _cand("claude-opus-5-5", effort, score)


def test_xl_rung_one_is_opus_medium_and_other_rungs_unchanged():
    xl = executor_slates.POLICY["executor_preferred"]["XL"]
    assert [(r["model_id"], r["effort"], r["harness"]) for r in xl] == [
        ("claude-opus-5-5", "medium", "claude"),
        ("gemini-4-neon", "high", "agy"),
        ("gpt-6.2-sol", "high", "codex"),
    ]


def test_opus_medium_clears_the_xl_floor_with_its_engineering_index_score():
    floor = executor_slates.POLICY["floors"]["XL"]
    assert OPUS_MEDIUM_XL_SCORE >= floor  # below 52 would be a blocker, not a waiver
    assert executor_slates.benchmark_gate(_opus("medium", OPUS_MEDIUM_XL_SCORE), "XL") is None


def test_automatic_xl_pick_is_claude_opus_medium():
    pool = [_opus("medium", OPUS_MEDIUM_XL_SCORE), _opus("high", OPUS_HIGH_XL_SCORE)]
    res = routing.route(_request("XL", pool))
    assert res["status"] == "selected", res
    assert res["selected"] == routing.candidate_id(pool[0])
    assert res["selected"].startswith("claude@") and res["selected"].endswith("claude-opus-5-5@medium")


def test_xl_task_declaring_sonnet_high_reports_source_declared():
    sonnet = _cand("claude-sonnet-5-5", "high", 46.1934013528139)
    plan = {"chooser": "declared", "primary": routing.candidate_id(sonnet)}
    text = guide._route_text({"decision": {"candidate": sonnet, "planned": plan}, "planned": True},
                             {"declared": True})
    assert text == "claude@2/claude-sonnet-5-5@high (declared)"
    assert "claude-opus-5-5" not in text


@pytest.mark.parametrize("size", ["XS", "S", "M", "L"])
@pytest.mark.parametrize("effort", ["medium", "high"])
def test_opus_is_never_picked_at_l_or_below(size, effort):
    score = OPUS_MEDIUM_XL_SCORE if effort == "medium" else OPUS_HIGH_XL_SCORE
    opus = _opus(effort, score)
    res = routing.route(_request(size, [opus]))
    assert res.get("selected") != routing.candidate_id(opus), res
    assert not any(effort_rung["model_id"] == "claude-opus-5-5"
                   for effort_rung in executor_slates.POLICY["executor_preferred"][size])
