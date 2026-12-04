"""#1439: XL executor rung 1 is Opus 5.5 medium; L and below never get Opus."""
from __future__ import annotations

import subprocess

import pytest

from office import adapters, config, dispatch, executor_slates, guide, routing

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


# Verified source of run 9f2d47e3 T3's "(declared)" route (#1439), from runs.db as read by the orchestrator:
# tasks.route_json had route_source "override" and route_authority {actor: user, flag: --as,
# quote: "Claude Sonnet high (Recommended)"}, selected_route claude@2/claude-sonnet-5-5@high. The first Sonnet
# dispatch was 2026-12-03 06:33 UTC, after two agy gemini-4-neon-high dispatches. It was a user-quoted --as pin,
# not a plan `route:` line, so the rung change does not override it.
RUN_9F2D47E3_T3_ROUTE = {
    "route_source": "override", "declared": True, "override": True,
    "route_authority": {"actor": "user", "flag": "--as", "quote": "Claude Sonnet high (Recommended)"},
}


@pytest.fixture
def isolated_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "my-config.yaml"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    real = adapters.route_version
    monkeypatch.setattr(adapters, "route_version",
                        lambda harness, adapter, sources=None: "2.1.311" if harness == "claude"
                        else real(harness, adapter, sources))
    return repo


def test_user_quoted_as_override_on_xl_task_shows_declared_and_keeps_the_pinned_route(isolated_repo):
    repo = isolated_repo
    live, _ = config.resolve(repo)
    sonnet = _cand("claude-sonnet-5-5", "high", 46.1934013528139)
    recorded = {**RUN_9F2D47E3_T3_ROUTE, "candidate": sonnet}
    # the real --as selection path: a user-quoted override on an XL task keeps Sonnet, never the new Opus rung
    decision = dispatch.named_executor_route(
        None, {"id": "R", "repo_root": str(repo), "policy": live}, {"id": "T3", "size": "XL"},
        "claude/claude-sonnet-5-5@high", quote=RUN_9F2D47E3_T3_ROUTE["route_authority"]["quote"])
    assert decision["route_source"] == "override"
    assert decision["route_authority"]["actor"] == "user"
    assert decision["route_authority"]["flag"] == "--as"
    assert decision["candidate"]["model_id"] == "claude-sonnet-5-5"
    assert decision["candidate"]["effort"] == "high"
    assert "opus" not in routing.candidate_id(decision["candidate"])
    # the recorded route has no plan slate: status reads it as a reused declared route
    text = guide._route_text({"decision": {**recorded, "planned": None}, "planned": False}, {})
    assert text == "claude@2/claude-sonnet-5-5@high (declared)"
    assert "claude-opus-5-5" not in text
    assert routing.candidate_id(recorded["candidate"]) == "claude@2/claude-sonnet-5-5@high"
    assert recorded["route_authority"]["actor"] == "user"
    assert recorded["route_authority"]["flag"] == "--as"
    # the same XL task routed automatically gets the new rung 1: the pin is the user's, not the policy's
    pool = [_opus("medium", OPUS_MEDIUM_XL_SCORE), sonnet]
    res = routing.route(_request("XL", pool))
    assert res["selected"].endswith("claude-opus-5-5@medium"), res


@pytest.mark.parametrize("size", ["XS", "S", "M", "L"])
@pytest.mark.parametrize("effort", ["medium", "high"])
def test_opus_is_never_picked_at_l_or_below(size, effort):
    score = OPUS_MEDIUM_XL_SCORE if effort == "medium" else OPUS_HIGH_XL_SCORE
    opus = _opus(effort, score)
    res = routing.route(_request(size, [opus]))
    assert res.get("selected") != routing.candidate_id(opus), res
    assert not any(effort_rung["model_id"] == "claude-opus-5-5"
                   for effort_rung in executor_slates.POLICY["executor_preferred"][size])
