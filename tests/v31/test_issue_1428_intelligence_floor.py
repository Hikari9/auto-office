"""#1428 / #1555: executor allows stay held to the role and size intelligence floors."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from office import (
    adapters,
    adaptive,
    candidates,
    config as cfg,
    db,
    dispatch,
    executor_slates,
    jobs,
    paths,
    plans,
    prs,
    route_policy,
    routing,
    state,
    version,
)
from office.util import dumps, now_iso


ENGINEERING_INDEX = executor_slates.POLICY["benchmark_index"]


def _cand(model: str, effort: str, score: float | None, *, harness: str = "claude",
          harness_version: str = "2.1.329", capabilities: list[str] | None = None,
          money: float = 2.0, wall: float = 10.0) -> dict:
    return {
        "harness": harness,
        "harness_version": harness_version,
        "model_id": model,
        "invocation_model_id": model,
        "effort": effort,
        "capabilities": ["builder"] if capabilities is None else capabilities,
        "invocation_source": "local-evidence: test fixture",
        "benchmark_indexes": ({ENGINEERING_INDEX: score} if score is not None else {}),
        "quota": {"status": "ok", "tightest_remaining_percent": 80, "projected_burn_percent": 1},
        "route_status": "available",
        "price_fields": {"input_per_mtok": money / 2, "output_per_mtok": money},
        "speed_fields": {"output_tok_per_s": 100.0, "ttft_ms": 100.0},
        "cost": {"money_estimate": money, "quota_burn": 1, "wall_clock_seconds": wall},
    }


def _policy(*rules: dict) -> dict:
    return {"role_rules": list(rules), "denied": [], "overkill": [], "ceilings": {},
            "sources": {"role_rules": "user"}}


def _request(size: str, cands: list[dict], *, role: str = "executor",
             user_policies: list[dict] | None = None,
             floor: dict | None = None,
             required: list[str] | None = None,
             preferred_seed: list[dict] | None = None,
             adaptive_config: dict | None = None,
             evidence: dict | None = None,
             routing_seed: str = "issue-1428-seed") -> dict:
    return {
        "role": role,
        "playbook": "Change",
        "policy": {
            "required_capabilities": ["builder"] if required is None else required,
            "floor": {"min_effort": "none", "allowed_sources": ["local-evidence:"],
                      "min_benchmark_index": {"index_name": ENGINEERING_INDEX, "min_score": 31}}
            if floor is None else floor,
            "quota_reserve_percent": 5,
        },
        "context": {"gear": size, "size_class": size},
        "allow_free_models": True,
        "cost_policy": "balanced",
        "routing_seed": routing_seed,
        "adaptive_config": adaptive_config or {"exploration": {"rate": 0.0}, "competitive_band": 0.0},
        "preferred_seed": preferred_seed,
        "candidates": cands,
        **({"user_policies": user_policies} if user_policies is not None else {}),
        **({"evidence": evidence} if evidence is not None else {}),
    }


class LiveEnv:
    """Isolated Office home with real catalog, shipped policy, fake claude/codex, and persisted M run."""

    def __init__(self, tmp_path: Path, monkeypatch, *, install_codex: bool = False):
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        for name in ("bin", "data", "state", "repo"):
            (tmp_path / name).mkdir()
        repo = tmp_path / "repo"
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        for args in (["config", "user.email", "t@t"], ["config", "user.name", "t"],
                     ["commit", "-q", "--allow-empty", "-m", "base"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        self.base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                   check=True, capture_output=True, text=True).stdout.strip()
        self.user_config = tmp_path / "user-config.yaml"
        for key, value in (("OFFICE_DATA_HOME", tmp_path / "data"),
                           ("OFFICE_STATE_HOME", tmp_path / "state"),
                           ("OFFICE_USER_CONFIG", self.user_config),
                           ("OFFICE_QUOTA_PROBE", "off"),
                           ("OFFICE_JOBS", "manual"),
                           ("OFFICE_WORKER_LAUNCHER", "external"),
                           ("CODEX_HOME", tmp_path / "codex-home"),
                           ("CLAUDE_CONFIG_DIR", tmp_path / "claude-home")):
            monkeypatch.setenv(key, str(value))
        monkeypatch.chdir(repo)
        installed_exes = {"claude"} | ({"codex"} if install_codex else set())
        monkeypatch.setattr(adapters, "installed",
                            lambda adapter: adapters.executable(adapter) in installed_exes)
        real_version = adapters.route_version
        versions = {"claude": "2.1.329", "codex": "0.170.0"}
        monkeypatch.setattr(adapters, "route_version",
                            lambda h, a, sources=None: versions.get(h) or real_version(h, a, sources))
        self.config = copy.deepcopy(cfg.resolve(None)[0])
        self.config["routing"]["discovery"]["enabled"] = False
        self.config["routing"]["adaptive"]["exploration"] = {"rate": 0.0, "margin": 0.10,
                                                             "max_cost_vs_primary_percent": 125.0}
        self.config[route_policy.DIGEST_KEY] = route_policy.policy_digest(self.config)
        self.con = db.connect(paths.runs_db())
        now = now_iso()
        sdir = paths.run_dir("run-1428")
        sdir.mkdir(parents=True, exist_ok=True)
        with db.transaction(self.con):
            self.con.execute(
                "INSERT INTO runs(id, family_id, created_at, status, office_version, repo_root, git_common_dir, goal, "
                "phase, gear, playbook, base_sha, state_dir, requirements_version, plan_version, routing_version, "
                "policy_json, risk_json, gates_json, envelope_json, plan_review_json, planner_mode, updated_at, "
                "escalations_used) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                ("run-1428", "run-1428", now, "executing", version.current(), str(repo), str(repo / ".git"),
                 "goal", "executing", "M", "Change", self.base, str(sdir), 1, 3, 1, dumps(self.config),
                 dumps({"size_class": "M", "blast_radius": "repo", "irreversible": False}),
                 dumps({"gear_model_version": "run-gear-1", "code_review": True}), "[]", "{}", "inline", now),
            )
            self.con.execute(
                "INSERT INTO tasks(run_id, id, title, role, scope_json, depends_json, interfaces_json, accept_json, "
                "checks_json, visual_json, descriptor_json, status, introduced_plan_version, contract_version, "
                "acceptance_version, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("run-1428", "T1", "task T1", "executor", dumps(["src/a.py"]), "[]", "[]", "[]", "[]", None,
                 dumps({"task_size": "M", "profile": "balanced", "profile_version": "task-dispatch-profile-1"}),
                 "planned", 3, 3, 3, now, now),
            )
        self.run = state.get_run(self.con, "run-1428")
        monkeypatch.setattr(plans, "require_dispatchable", lambda con, run: None)
        monkeypatch.setattr(plans, "require_scope_clear", lambda con, run, tid, **_: None)
        monkeypatch.setattr(prs, "settings", lambda con, run: None)

    def write_rules(self, *rules: dict) -> None:
        self.user_config.write_text(yaml.safe_dump({"routing": {"user_policy": {"role_rules": list(rules)}}}))

    def dispatches(self) -> list[dict]:
        return [dict(r) for r in self.con.execute("SELECT * FROM dispatches ORDER BY started_at, id")]


def _fail_dispatch(env: LiveEnv, d: dict, text: str) -> None:
    ddir = paths.run_dir("run-1428") / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "output.log").write_text(text + "\n")
    with db.transaction(env.con):
        env.con.execute("UPDATE dispatches SET status='running', pid=12345 WHERE id=?", (d["id"],))
    dispatch._finish(d["id"], 1, None, "nonzero", 0.1)


# ------------------------------------------------------------------ stage 4: unscoped vs scoped allow

@pytest.mark.parametrize("size", ["M", "L"])
def test_unscoped_haiku_allow_rejected_at_m_and_l_with_subtask_intelligence_floor(size):
    haiku = _cand("claude-haiku-5-5", "high", 32)
    pol = _policy({"role": "executor", "route": "claude/claude-haiku-5-5@high", "state": "allow"})
    res = routing.route(_request(size, [haiku], user_policies=[pol]))
    assert res["status"] == "no_qualifying_candidate", res
    assert any(
        r["candidate"] == routing.candidate_id(haiku)
        and r["stage"] == 4
        and r.get("category") == "subtask-intelligence-floor"
        for r in res["rejected"]
    ), res["rejected"]


@pytest.mark.parametrize("size", ["M", "L"])
def test_unscoped_haiku_allow_rejected_via_route_role_with_real_catalog(tmp_path, monkeypatch, size):
    env = LiveEnv(tmp_path, monkeypatch)
    env.write_rules({"role": "executor", "route": "claude/claude-haiku-5-5@high", "state": "allow"})
    with db.transaction(env.con):
        env.con.execute("UPDATE runs SET gear=? WHERE id='run-1428'", (size,))
        env.con.execute("UPDATE tasks SET descriptor_json=? WHERE id='T1'",
                        (dumps({"task_size": size, "profile": "balanced",
                                "profile_version": "task-dispatch-profile-1"}),))
    env.run = state.get_run(env.con, "run-1428")
    decision = candidates.route_role(env.con, env.config, env.run, "executor", task_id="T1", probe=False)
    haiku_id = "claude@2/claude-haiku-5-5@high"
    assert decision["selected"] != haiku_id
    assert any(
        r["candidate"] == haiku_id and r["stage"] == 4 and r.get("category") == "subtask-intelligence-floor"
        for r in decision["rejected"]
    ), decision["rejected"]


def test_unscoped_executor_allow_still_checks_role_floor_and_honors_floor_exception():
    # Role floor still applies when an unscoped allow fails it.
    low_effort = _cand("claude-sonnet-5-6", "medium", 46.0)
    pol = _policy({"role": "executor", "route": "claude/claude-sonnet-5-6@medium", "state": "allow"})
    res = routing.route(_request("M", [low_effort], user_policies=[pol],
                                 floor={"min_effort": "high", "allowed_sources": ["local-evidence:"]}))
    assert res["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 4 and "effort below role floor" in r["reason"] for r in res["rejected"]), res["rejected"]

    # Existing floor_exception waiver (argon-medium-l-intelligence-floor) still applies to an unscoped allow.
    argon = _cand("gemini-4-argon", "medium", None, harness="agy", harness_version="1.0.0")
    argon_pol = _policy({"role": "executor", "route": "agy/gemini-4-argon@medium", "state": "allow"})
    waived = routing.route(_request("L", [argon], user_policies=[argon_pol]))
    assert waived["status"] == "selected", waived
    assert waived["routing"]["floor_exceptions"][0]["exception"] == "argon-medium-l-intelligence-floor"


def test_haiku_allow_scoped_to_m_rejected_at_m_and_l():
    haiku = _cand("claude-haiku-5-5", "high", 32)
    pol = _policy({"role": "executor", "route": "claude/claude-haiku-5-5@high", "state": "allow", "sizes": ["M"]})

    rejected_m = routing.route(_request("M", [haiku], user_policies=[pol]))
    assert rejected_m["status"] == "no_qualifying_candidate", rejected_m
    assert any(r["stage"] == 4 and r.get("category") == "subtask-intelligence-floor"
               for r in rejected_m["rejected"]), rejected_m["rejected"]

    # At L, the M-scoped allow does not match, so shipped deny applies...
    rejected_l = routing.route(_request("L", [haiku], user_policies=[pol]))
    assert rejected_l["status"] == "no_qualifying_candidate"
    assert any(r.get("category") == "role-deny" for r in rejected_l["rejected"]), rejected_l["rejected"]

    # ...and for a route with no shipped deny at L (haiku@low is neutral), stage 4 rejects with subtask-intelligence-floor.
    haiku_low = _cand("claude-haiku-5-5", "low", 35.0)
    pol_low = _policy({"role": "executor", "route": "claude/claude-haiku-5-5@low", "state": "allow", "sizes": ["M"]})
    assert routing.route(_request("M", [haiku_low], user_policies=[pol_low]))["status"] == "no_qualifying_candidate"
    rejected_low_l = routing.route(_request("L", [haiku_low], user_policies=[pol_low]))
    assert rejected_low_l["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 4 and r.get("category") == "subtask-intelligence-floor"
               for r in rejected_low_l["rejected"]), rejected_low_l["rejected"]


# ------------------------------------------------------------------ demotion fallback

@pytest.mark.parametrize("with_terra", [False, True])
@pytest.mark.parametrize("scope", [None, ["M"]])
def test_demotion_of_primary_m_route_never_falls_back_to_subfloor_allowed_route(tmp_path, monkeypatch, with_terra, scope):
    env = LiveEnv(tmp_path, monkeypatch, install_codex=with_terra)
    env.write_rules({"role": "executor", "route": "claude/claude-haiku-5-5@high", "state": "allow",
                     **({"sizes": scope} if scope else {})})

    dispatch.dispatch(env.con, env.run, ["T1"])
    (d1,) = env.dispatches()
    predecessor = "claude@2/claude-sonnet-5-5@high"
    qualifying_m = {"claude@2/claude-sonnet-5-6@high", predecessor, "codex@0/gpt-6.1-terra@high"}
    assert d1["triple"] in qualifying_m - {predecessor}

    _fail_dispatch(env, d1, f"error: unknown model '{d1['invocation_model_id']}'")
    job = env.con.execute("SELECT id FROM outbox WHERE kind='route_fallback'").fetchone()
    assert jobs.execute(env.con, job["id"]) == 0

    dispatches = env.dispatches()
    if with_terra:
        assert len(dispatches) == 2
        assert dispatches[1]["triple"] in qualifying_m - {d1["triple"]}
        assert dispatches[1]["triple"] != "claude@2/claude-haiku-5-5@high"
    else:
        # The previous generation is the only other M-qualifying route: it takes over ahead of the Haiku allow.
        assert [d["triple"] for d in dispatches] == ["claude@2/claude-sonnet-5-6@high", predecessor]
        _fail_dispatch(env, dispatches[1], f"error: unknown model '{dispatches[1]['invocation_model_id']}'")
        job = env.con.execute("SELECT id FROM outbox WHERE kind='route_fallback' AND status='queued'").fetchone()
        assert jobs.execute(env.con, job["id"]) == 0
        # Every M-qualifying route is benched, and the sub-floor Haiku allow is never a substitute: the task waits
        # for the bench to lapse instead of blocking on a route question (#1454).
        assert len(env.dispatches()) == 2
        task = state.get_task(env.con, "run-1428", "T1")
        assert task["status"] != "blocked"
        (wait,) = env.con.execute("SELECT * FROM outbox WHERE kind='route_fallback' AND status='queued'").fetchall()
        assert wait["not_before"] and wait["not_before"] > now_iso()
        assert env.con.execute("SELECT 1 FROM events WHERE kind='route.waiting'").fetchone()


# ------------------------------------------------------------------ adaptive rank + exploration

def _seed_with_low_explore_draw(rate: float = 0.25) -> str:
    for i in range(500):
        seed = f"explore-seed-{i}"
        if adaptive._draw(seed, "explore") < rate:
            return seed
    raise AssertionError("could not find deterministic low explore draw")


@pytest.mark.parametrize("explore_rate", [0.0, 0.25])
def test_adaptive_best_fit_and_forced_exploration_never_pick_subfloor_or_size_denied(explore_rate):
    sonnet_high = _cand("claude-sonnet-5-6", "high", 42, money=15.0, wall=60.0)
    # Much cheaper/faster and unbenchmarked-in-evidence (n_effective=0), so adaptive utility + exploration
    # would pick it if stage 1/4 didn't exclude it.
    haiku_subfloor = _cand("claude-haiku-5-5", "high", 32, money=0.1, wall=1.0)
    sonnet_med_denied = _cand("claude-sonnet-5-6", "medium", 41.0, money=0.1, wall=1.0)
    pol = _policy({"role": "executor", "route": "claude/claude-haiku-5-5@high", "state": "allow"})
    evidence = {
        "routes": {
            "claude@2/claude-sonnet-5-6@high": {
                "successes": 10, "failures": 0, "n_effective": 10.0, "n_raw": 10,
            }
        },
        "pooling": {"prior_strength": 8},
    }
    seed = _seed_with_low_explore_draw(0.25)
    assert adaptive._draw(seed, "explore") < 0.25
    res = routing.route(_request(
        "M", [haiku_subfloor, sonnet_med_denied, sonnet_high],
        user_policies=[pol],
        adaptive_config={
            "exploration": {"rate": explore_rate, "margin": 1.0, "min_samples_mature": 6.0,
                            "max_cost_vs_primary_percent": 100000.0},
            "competitive_band": 0.0,
        },
        evidence=evidence,
        routing_seed=seed,
    ))
    assert res["status"] == "selected"
    assert res["selected"] == routing.candidate_id(sonnet_high)
    assert res["qualifying"] == [routing.candidate_id(sonnet_high)]
    assert res["routing"]["exploration"]["picked"] is None


# ------------------------------------------------------------------ Sol-like XS-L deny + XL allow

@pytest.mark.parametrize("score", [52.05, 48.0])
def test_sol_like_route_denied_for_xs_to_l_allowed_at_xl_is_pickable_at_xl_and_not_at_l(score):
    sol = _cand("gpt-6.1-sol", "medium", score, harness="codex", harness_version="0.170.0")
    pol = _policy(
        {"role": "executor", "route": "codex/gpt-6.1-sol@medium", "state": "deny", "sizes": ["XS", "S", "M", "L"]},
        {"role": "executor", "route": "codex/gpt-6.1-sol@medium", "state": "allow", "sizes": ["XL"]},
    )
    at_l = routing.route(_request("L", [sol], user_policies=[pol]))
    assert at_l["status"] == "no_qualifying_candidate"
    assert any(r.get("category") == "role-deny" for r in at_l["rejected"]), at_l["rejected"]

    at_xl = routing.route(_request("XL", [sol], user_policies=[pol]))
    if score >= executor_slates.POLICY["floors"]["XL"]:
        assert at_xl["status"] == "selected", at_xl
        assert at_xl["selected"] == routing.candidate_id(sol)
    else:
        assert at_xl["status"] == "no_qualifying_candidate", at_xl
        assert any(r["stage"] == 4 and r.get("category") == "subtask-intelligence-floor"
                   for r in at_xl["rejected"]), at_xl["rejected"]


# ------------------------------------------------------------------ quoted --as pin unchanged

def test_quoted_as_pin_unchanged_while_unquoted_as_enforces_size_floor(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    # Unscoped allow lifts the shipped M deny on Haiku@high, leaving it subject to the M intelligence floor (40).
    env.write_rules({"role": "executor", "route": "claude/claude-haiku-5-5@high", "state": "allow"})

    # Unquoted --as (orchestrator choice) routes through stage 4 and is refused by subtask-intelligence-floor.
    with pytest.raises(state.Refused) as exc:
        dispatch.dispatch(env.con, env.run, ["T1"], as_model="claude/claude-haiku-5-5@high")
    assert "subtask-intelligence-floor" in str(exc.value) or "requires" in str(exc.value)
    assert env.dispatches() == []

    # Quoted --as (user override) keeps its #845/#1106 contract and dispatches unchanged.
    dispatch.dispatch(env.con, env.run, ["T1"], as_model="claude/claude-haiku-5-5@high",
                      quote="Use Haiku high for this M task")
    (d,) = env.dispatches()
    assert d["triple"] == "claude@2/claude-haiku-5-5@high"
    recorded = json.loads(d["route_json"])
    assert dispatch.qualify_recorded_route(env.con, env.run, state.get_task(env.con, "run-1428", "T1"),
                                           recorded, observe=True)["selected"] == d["triple"]


# ------------------------------------------------------------------ stage 3 vision + non-adaptive roles

def test_stage3_vision_stand_in_requires_size_scoped_allow_for_executors_only():
    no_vision_exec = _cand("claude-sonnet-5-6", "high", 42, capabilities=["builder"])
    unscoped = _policy({"role": "executor", "route": "claude/claude-sonnet-5-6@high", "state": "allow"})
    scoped = _policy({"role": "executor", "route": "claude/claude-sonnet-5-6@high", "state": "allow", "sizes": ["M"]})

    missed = routing.route(_request("M", [no_vision_exec], required=["builder", "vision"], user_policies=[unscoped]))
    assert missed["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 3 and "vision" in r["reason"] for r in missed["rejected"]), missed["rejected"]

    ok = routing.route(_request("M", [no_vision_exec], required=["builder", "vision"], user_policies=[scoped]))
    assert ok["status"] == "selected"

    # Reviewer roles keep #845 behavior: an unscoped allow stands in for vision and skips the role floor.
    no_vision_rev = _cand("claude-haiku-5-5", "low", 1.0, capabilities=["review"])
    rev_pol = _policy({"role": "visual_reviewer", "route": "claude/claude-haiku-5-5@low", "state": "allow"})
    rev_res = routing.route(_request(
        "M", [no_vision_rev], role="visual_reviewer", required=["review", "vision"],
        floor={"min_effort": "high", "allowed_sources": ["local-evidence:"]}, user_policies=[rev_pol],
    ))
    assert rev_res["status"] == "selected", rev_res


def test_non_adaptive_roles_keep_845_unscoped_allow_floor_bypass():
    low_planner = _cand("claude-haiku-5-5", "low", 1.0, capabilities=["planning"])
    pol = _policy({"role": "planner", "route": "claude/claude-haiku-5-5@low", "state": "allow"})
    res = routing.route(_request(
        "M", [low_planner], role="planner", required=["planning"],
        floor={"min_effort": "high", "allowed_sources": ["local-evidence:"],
               "min_benchmark_index": {"index_name": ENGINEERING_INDEX, "min_score": 45}},
        user_policies=[pol],
    ))
    assert res["status"] == "selected", res
