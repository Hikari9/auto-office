"""#1428 audit: every executor and reviewer route-selection path and the floor it enforces.

docs/routing-floor-audit.md has one row per selection path. This file proves the rows marked enforced that
test_issue_1428_intelligence_floor.py does not already prove, pins the rows marked exempt-by-design so a
silent change to an exemption fails here, and keeps the table honest (every cited test and function exists).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from office import adaptive, candidates, db, dispatch, gates, jobs, rerun, routing, state, task_sizing
from office.util import dumps
from test_issue_1428_intelligence_floor import (
    ENGINEERING_INDEX,
    LiveEnv,
    _cand,
    _fail_dispatch,
    _policy,
    _request,
)

REPO = Path(__file__).resolve().parents[2]
AUDIT = REPO / "docs" / "routing-floor-audit.md"
HAIKU_HIGH = "claude/claude-haiku-5-5@high"
HAIKU_ID = "claude@2/claude-haiku-5-5@high"
SONNET_ID = "claude@2/claude-sonnet-5-6@high"
PREDECESSOR_ID = "claude@2/claude-sonnet-5-5@high"
ALLOW_HAIKU = {"role": "executor", "route": HAIKU_HIGH, "state": "allow"}


def _task(env: LiveEnv) -> dict:
    return state.get_task(env.con, "run-1428", "T1")


def _reasons(res: dict, cid: str) -> list[dict]:
    return [r for r in res["rejected"] if r["candidate"] == cid]


# ------------------------------------------------------------------ stages 1-9 of routing.route (S1-S7)

def test_s1_opus_is_held_to_its_xl_reservation_even_under_an_unscoped_allow():
    # Historical test name retained for docs references; #1555 admits L medium as well, but M remains excluded.
    opus = _cand("claude-opus-5-6", "high", 57.8)
    pol = _policy({"role": "executor", "route": "claude/claude-opus-5-6@high", "state": "allow"})
    at_m = routing.route(_request("M", [opus], user_policies=[pol]))
    assert at_m["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 1 and r.get("category") == "size-model-restriction"
               for r in _reasons(at_m, routing.candidate_id(opus))), at_m["rejected"]
    assert routing.route(_request("XL", [opus], user_policies=[pol]))["status"] == "selected"


def test_s2_s5_s6_s7_cannot_readmit_a_candidate_stage_4_rejected():
    # The sub-floor route is the cheapest, the fastest, the seeded first choice and quota-safe: every later stage
    # would pick it if stage 4 had let it through.
    haiku = _cand("claude-haiku-5-5", "high", 32, money=0.01, wall=1.0)
    sonnet = _cand("claude-sonnet-5-6", "high", 42, money=15.0, wall=60.0)
    pol = _policy(ALLOW_HAIKU)
    seed = [{"harness": "claude", "model_id": "claude-haiku-5-5", "effort": "high"}]
    res = routing.route(_request("M", [haiku, sonnet], user_policies=[pol], preferred_seed=seed))
    assert res["selected"] == routing.candidate_id(sonnet)
    assert [(r["stage"], r.get("category")) for r in _reasons(res, routing.candidate_id(haiku))] == [
        (4, "subtask-intelligence-floor")]
    assert routing.candidate_id(haiku) not in res["qualifying"]


def test_s4_unsized_legacy_request_keeps_the_role_floor_for_an_unscoped_allow():
    # No size means no size floor, but the allow must not skip the role floor either (#1428 holds it at every pick).
    pol = _policy({"role": "executor", "route": "claude/claude-sonnet-5-6@medium", "state": "allow"})
    low_effort = _cand("claude-sonnet-5-6", "medium", 46.0)
    res = routing.route(_request("legacy", [low_effort], user_policies=[pol],
                                 floor={"min_effort": "high", "allowed_sources": ["local-evidence:"]}))
    assert res["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 4 and "effort below role floor" in r["reason"] for r in res["rejected"]), res["rejected"]
    unscored = _cand("claude-haiku-5-5", "high", 20.0)
    res = routing.route(_request("legacy", [unscored], user_policies=[_policy(ALLOW_HAIKU)]))
    assert res["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 4 for r in res["rejected"]), res["rejected"]


def test_s7_reviewer_cost_and_seed_ordering_only_sees_stage_4_survivors():
    cheap_low = _cand("cheap-model", "high", 20.0, capabilities=["review"], money=0.01, wall=1.0)
    solid = _cand("solid-model", "high", 47.0, capabilities=["review"], money=15.0, wall=60.0)
    floor = {"min_effort": "none", "allowed_sources": ["local-evidence:"],
             "min_benchmark_index": {"index_name": ENGINEERING_INDEX, "min_score": 31}}
    seed = [{"harness": "claude", "model_id": "cheap-model", "effort": "high"}]
    res = routing.route(_request("M", [cheap_low, solid], role="code_reviewer", required=["review"], floor=floor,
                                 preferred_seed=seed))
    assert res["selected"] == routing.candidate_id(solid)
    assert [r["stage"] for r in _reasons(res, routing.candidate_id(cheap_low))] == [4]


# ------------------------------------------------------------------ planned slate and runtime fallback (P2, P3)

def test_p2_a_planned_primary_below_the_floor_is_skipped_for_the_next_qualifying_planned_fallback(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    env.write_rules(ALLOW_HAIKU)
    plan = {"primary": HAIKU_ID, "fallbacks": [SONNET_ID], "chooser": "planner", "audit_id": "audit-1",
            "decision_hash": "hash-1"}
    monkeypatch.setattr(dispatch, "_planned_slate", lambda con, run, tid: plan)
    decision = dispatch.planned_route(env.con, env.run, _task(env), observe=True)
    assert decision["status"] == "selected"
    assert decision["selected"] == SONNET_ID
    (taken,) = decision["fallbacks_taken"]
    assert taken["route"] == HAIKU_ID and "requires" in taken["reason"], taken


# ------------------------------------------------------------------ planner choice (P6)

def test_p6_a_planner_cannot_name_a_route_the_floor_rejected():
    haiku = _cand("claude-haiku-5-5", "high", 32, money=0.1, wall=1.0)
    sonnet = _cand("claude-sonnet-5-6", "high", 42, money=15.0, wall=60.0)
    res = routing.route(_request("M", [haiku, sonnet], user_policies=[_policy(ALLOW_HAIKU)]))
    plan = adaptive.apply_planner_choice(
        res["routing"], {"routes": [HAIKU_HIGH], "why": "cheapest and fastest for this small change"})
    assert plan["primary"] == routing.candidate_id(sonnet)
    assert plan["chooser"] == "router"
    assert "rejected at stage 4" in plan["planner_error"], plan
    mixed = adaptive.apply_planner_choice(
        res["routing"], {"routes": [HAIKU_HIGH, "claude/claude-sonnet-5-6@high"], "why": "cheap first, then sonnet"})
    assert mixed["primary"] == routing.candidate_id(sonnet)
    assert "rejected at stage 4" in mixed["planner_notice"], mixed


# ------------------------------------------------------------------ discovery pool (P7)

def test_p7_an_untried_route_is_floor_checked_in_the_pool_and_an_allow_does_not_promote_it():
    below = {**_cand("claude-haiku-5-5", "high", 32), "route_status": "untried"}
    floor = {"min_effort": "none", "allowed_sources": ["local-evidence:"]}
    gate = routing._pool_gate(below, {"builder"}, floor, "Change", set(), policy_size="M")
    assert gate and gate[0] == 4 and gate[2] == "floor", gate
    low_effort = {**_cand("claude-sonnet-5-6", "medium", 42), "route_status": "untried"}
    gate = routing._pool_gate(low_effort, {"builder"}, {**floor, "min_effort": "high"}, "Change", set(), policy_size="M")
    assert gate and gate[0] == 4 and "effort below role floor" in gate[1], gate
    res = routing.route(_request("M", [below], user_policies=[_policy(ALLOW_HAIKU)]))
    assert res["status"] == "no_qualifying_candidate"
    assert any(r.get("category") == "untried" for r in _reasons(res, routing.candidate_id(below))), res["rejected"]


def test_p15_a_trial_recovery_fallback_is_requalified_against_the_floor(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    env.write_rules(ALLOW_HAIKU)
    task = _task(env)
    # A recorded fallback that no longer clears the floor (policy changed since the trial) is not launched.
    recorded = {"route": {"discovery": {"fallback": {"selected": HAIKU_ID}}}}
    fresh, why = dispatch._recovery_fallback(env.con, env.run, task, recorded, {"fallback_route": HAIKU_ID})
    assert fresh is None and "no longer qualifies" in why, (fresh, why)
    fresh, why = dispatch._recovery_fallback(env.con, env.run, task, recorded, {"fallback_route": SONNET_ID})
    assert why == "" and fresh["selected"] == SONNET_ID


# ------------------------------------------------------------------ --reroute, rerun, --route (P9-P11)

def test_p9_the_fallback_after_a_runtime_failure_never_picks_the_subfloor_allowed_route(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    env.write_rules(ALLOW_HAIKU)
    dispatch.dispatch(env.con, env.run, ["T1"])
    (first,) = env.dispatches()
    _fail_dispatch(env, first, f"error: unknown model '{first['invocation_model_id']}'")
    job = env.con.execute("SELECT id FROM outbox WHERE kind='route_fallback'").fetchone()
    assert jobs.execute(env.con, job["id"]) == 0
    # The previous generation is the only other M-qualifying route, so it takes over ahead of the Haiku allow.
    (_, second) = env.dispatches()
    assert (first["triple"], second["triple"]) == (SONNET_ID, PREDECESSOR_ID)
    _fail_dispatch(env, second, f"error: unknown model '{second['invocation_model_id']}'")
    job = env.con.execute("SELECT id FROM outbox WHERE kind='route_fallback' AND status='queued'").fetchone()
    assert jobs.execute(env.con, job["id"]) == 0
    # With both demoted, no M-qualifying route is left: the task waits for the bench, it never runs Haiku (#1454).
    assert state.get_task(env.con, "run-1428", "T1")["status"] != "blocked"
    assert env.con.execute("SELECT 1 FROM outbox WHERE kind='route_fallback' AND status='queued'").fetchone()
    assert [d["triple"] for d in env.dispatches()] == [first["triple"], second["triple"]]
    assert HAIKU_ID not in {d["triple"] for d in env.dispatches()}


def test_p24_a_fall_through_after_the_planned_routes_are_out_never_picks_the_subfloor_allowed_route(tmp_path, monkeypatch):
    """#1454: the planned routes are benched, and the Haiku allow the plan names as a fallback is below the M floor.
    The fall-through is a fresh routing decision, so the floor holds: the task waits, it does not run Haiku."""
    from datetime import datetime, timedelta, timezone
    env = LiveEnv(tmp_path, monkeypatch)
    env.write_rules(ALLOW_HAIKU)
    monkeypatch.setattr(dispatch, "_planned_slate", lambda con, run, tid: {
        "primary": SONNET_ID, "fallbacks": [HAIKU_ID], "chooser": "router", "audit_id": None, "decision_hash": "h"})
    top = candidates.route_role(env.con, state.pinned_config(env.run), env.run, "executor", task_id="T1",
                                dispatch_kind="fresh")
    assert top["selected"] == SONNET_ID, top["selected"]
    cand = top["candidate"]
    now = datetime.now(timezone.utc)
    with db.transaction(env.con):
        for key in (routing.cooldown_key("claude", cand.get("invocation_model_id") or cand["model_id"]),
                    *routing._demotion_keys(cand)):
            env.con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?) "
                            "ON CONFLICT(route) DO UPDATE SET expires_at=excluded.expires_at",
                            (key, (now + timedelta(hours=1)).isoformat(), now.isoformat()))
    res = dispatch.dispatch(env.con, env.run, ["T1"])
    assert env.dispatches() == [] and HAIKU_ID not in str(res.lines)
    assert env.con.execute("SELECT 1 FROM outbox WHERE kind='route_wait' AND status='queued'").fetchone()
    assert _task(env)["status"] == "planned"


def _recorded(**authority) -> dict:
    cand = candidates.declared_candidate("claude", "claude-haiku-5-5", "high", run_id="run-1428", scope="T1")
    return {"candidate": cand, **({"route_authority": authority} if authority else {})}


def test_p10_a_rerun_requalifies_its_reused_route_and_holds_a_non_user_route_to_the_floor(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    env.write_rules(ALLOW_HAIKU)
    task = _task(env)
    router_route = _recorded()
    orchestrator_route = _recorded(actor="orchestrator", flag="--as", reason="orchestrator choice (--as)")
    for route in (router_route, orchestrator_route):
        with pytest.raises(state.Refused) as exc:
            dispatch.qualify_recorded_route(env.con, env.run, task, route, observe=True)
        assert exc.value.category == "route-unavailable", exc.value
        with pytest.raises(state.Refused):
            rerun._reused_route(env.con, env.run, task, {}, route, observe=True)
    # --as on a rerun is the orchestrator's pick unless the user's words come with it (rerun._route_decision).
    with pytest.raises(state.Refused):
        rerun._route_decision(env.con, env.run, task, {}, as_model=HAIKU_HIGH, reroute=False, resume=False)
    quote = "Use Haiku high for this M task"
    quoted = _recorded(actor="user", quote=quote, flag="--as", reason=f'user override (--as {HAIKU_HIGH}): "{quote}"')
    kept = dispatch.qualify_recorded_route(env.con, env.run, task, quoted, observe=True)
    assert kept["selected"] == HAIKU_ID


def test_p11_route_flag_is_held_to_the_size_floor_like_an_unquoted_as(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    env.write_rules(ALLOW_HAIKU)
    with pytest.raises(state.Refused) as exc:
        dispatch.dispatch(env.con, env.run, ["T1"], route=HAIKU_HIGH)
    assert exc.value.category == "no-route"
    assert "requires" in str(exc.value) and "(got 32)" in str(exc.value)
    assert env.dispatches() == []


# ------------------------------------------------------------------ override receipt, amend route (P13, P14)

def test_p13_an_override_receipt_lifts_a_deny_for_executors_but_not_the_size_floor():
    haiku = _cand("claude-haiku-5-5", "high", 32)
    cid = routing.candidate_id(haiku)
    denied = routing.route(_request("M", [haiku]))  # the shipped M deny, no receipt
    assert any(r.get("category") == "role-deny" for r in _reasons(denied, cid)), denied["rejected"]
    receipt = {**_request("M", [haiku]), "policy_overrides": {cid: "receipt-1"}}
    res = routing.route(receipt)
    assert res["status"] == "no_qualifying_candidate"
    assert [(r["stage"], r.get("category")) for r in _reasons(res, cid)] == [(4, "subtask-intelligence-floor")]
    # Reviewers keep #845: a receipt-allowed route is not held to the benchmark floor.
    low = _cand("claude-haiku-5-5", "high", 20.0, capabilities=["review"])
    floor = {"min_effort": "none", "allowed_sources": ["local-evidence:"],
             "min_benchmark_index": {"index_name": ENGINEERING_INDEX, "min_score": 31}}
    deny = _policy({"role": "code_reviewer", "route": HAIKU_HIGH, "state": "deny"})
    review = {**_request("M", [low], role="code_reviewer", required=["review"], floor=floor, user_policies=[deny]),
              "policy_overrides": {routing.candidate_id(low): "receipt-1"}}
    assert routing.route(review)["status"] == "selected"


def test_p14_a_declared_route_skips_the_floor_but_never_a_user_deny(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    with pytest.raises(state.Refused) as exc:  # the shipped M deny stays in force for a declared route
        candidates.declared_candidate("claude", "claude-haiku-5-5", "high", run_id="run-1428", scope="T1")
    assert exc.value.category == "route-denied"
    env.write_rules(ALLOW_HAIKU)
    declared = candidates.declared_candidate("claude", "claude-haiku-5-5", "high", run_id="run-1428", scope="T1")
    assert routing.candidate_id(declared) == HAIKU_ID  # the user's own words decide; no floor is read here
    env.write_rules({"role": "executor", "route": HAIKU_HIGH, "state": "deny"})
    with pytest.raises(state.Refused):
        candidates.declared_candidate("claude", "claude-haiku-5-5", "high", run_id="run-1428", scope="T1")


# ------------------------------------------------------------------ worker role (P16)

def test_p16_worker_routes_hold_an_unscoped_allow_to_the_size_floor_like_executors():
    haiku = _cand("claude-haiku-5-5", "high", 32, capabilities=[])
    pol = _policy({"role": "worker", "route": HAIKU_HIGH, "state": "allow"})
    res = routing.route(_request("M", [haiku], role="worker", required=[], user_policies=[pol]))
    assert res["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 4 and r.get("category") == "subtask-intelligence-floor"
               for r in _reasons(res, routing.candidate_id(haiku))), res["rejected"]
    scoped = _policy({"role": "worker", "route": HAIKU_HIGH, "state": "allow", "sizes": ["M"]})
    assert routing.route(_request("M", [haiku], role="worker", required=[], user_policies=[scoped]))["status"] == "selected"


# ------------------------------------------------------------------ reviewers (P17-P20)

# Shipped reviewers have no minimum score (decided 2026-12-31). These paths must still honour one a user config sets.
REVIEW_INDEX = "Artificial Analysis Intelligence Index v4.3.2"


def _set_minimum(env, role: str, score: int) -> dict:
    floor = env.config["roles"][role]["floor"]
    assert "min_benchmark_index" not in floor, "shipped reviewers have no minimum score"
    floor["min_benchmark_index"] = {"index_name": REVIEW_INDEX, "min_score": score}
    return floor["min_benchmark_index"]


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
def test_p17_p18_reviewer_fallback_hops_keep_the_reviewer_floor(tmp_path, monkeypatch, role):
    env = LiveEnv(tmp_path, monkeypatch)
    # gates._review_attempt routes each hop with candidates.route_role(exclude=<failed routes>).
    index = _set_minimum(env, role, 40)
    env.config["roles"][role]["floor"].pop("newest_generation_passes")  # the floor itself, without the shipped pass
    picked: list[str] = []
    scores: dict[str, float | None] = {}
    for _ in range(30):  # fail every selected route in turn, as each failed review attempt does
        hop = candidates.route_role(env.con, env.config, env.run, role, task_id="T1", probe=False, exclude=set(picked))
        scores = scores or {routing.candidate_id(c): c["benchmark_indexes"].get(index["index_name"])
                            for c in hop["request"]["candidates"]}
        if hop["status"] != "selected":
            break
        picked.append(hop["selected"])
    assert hop["status"] == "no_qualifying_candidate" and picked, (picked, hop["status"])
    assert all(scores[cid] >= index["min_score"] for cid in picked), {cid: scores[cid] for cid in picked}
    assert HAIKU_ID not in picked and scores[HAIKU_ID] < index["min_score"]
    haiku = [r for r in hop["rejected"] if r["candidate"] == HAIKU_ID]
    assert [r["stage"] for r in haiku] == [4] and "below role floor" in haiku[0]["reason"], haiku
    # #845: the reviewer's own user allow is the exemption.
    env.write_rules({"role": role, "route": HAIKU_HIGH, "state": "allow"})
    allowed = candidates.route_role(env.con, env.config, env.run, role, task_id="T1", probe=False,
                                    exclude=set(picked))
    assert allowed["selected"] == HAIKU_ID


def test_p19_visual_reviewer_keeps_its_effort_floor_without_an_allow():
    low_effort = _cand("claude-haiku-5-5", "low", 35.0, capabilities=["review", "vision"])
    floor = {"min_effort": "high", "allowed_sources": ["local-evidence:"]}
    res = routing.route(_request("M", [low_effort], role="visual_reviewer", required=["review", "vision"], floor=floor))
    assert res["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 4 and "effort below role floor" in r["reason"]
               for r in _reasons(res, routing.candidate_id(low_effort))), res["rejected"]


def test_p20_a_reviewer_pin_reads_no_floor_but_keeps_the_deny(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    _set_minimum(env, "code_reviewer", 99)
    pin = candidates.declared_decision("claude/claude-haiku-5-5@high", flag="--review-as", role="code_reviewer",
                                       config=env.config, run_id="run-1428")
    assert pin["selected"] == HAIKU_ID and pin["override"] is True
    env.write_rules({"role": "code_reviewer", "route": HAIKU_HIGH, "state": "deny"})
    with pytest.raises(state.Refused) as exc:
        candidates.declared_decision("claude/claude-haiku-5-5@high", flag="--review-as", role="code_reviewer",
                                     config=env.config, run_id="run-1428")
    assert exc.value.category == "route-denied"


def test_p17_integration_reviewer_reads_the_code_reviewer_floor(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)  # candidates.ROLE_POLICY_FALLBACK: integration_reviewer -> code_reviewer
    _set_minimum(env, "code_reviewer", 99)
    passed = candidates.route_role(env.con, env.config, env.run, "integration_reviewer", probe=False)
    # The borrowed floor carries the shipped pass too: only a named newest generation clears a floor nothing scores.
    assert passed["selected"] in passed["floor_passes"], passed["rejected"]
    env.config["roles"]["code_reviewer"]["floor"].pop("newest_generation_passes")
    res = candidates.route_role(env.con, env.config, env.run, "integration_reviewer", probe=False)
    assert res["status"] == "no_qualifying_candidate"
    assert any(r["stage"] == 4 and "below role floor" in r["reason"] for r in res["rejected"]), res["rejected"]


# ------------------------------------------------------------------ known gaps (strict xfail: they flip when fixed)

@pytest.mark.xfail(strict=True, reason="F1: an unquoted --as is exact and manual, so routing.route skips stage 1 "
                   "size-model-restriction that --route and automatic routing enforce")
def test_f1_unquoted_as_keeps_the_opus_xl_reservation(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    env.write_rules({"role": "executor", "route": "claude/claude-opus-5-6@high", "state": "allow"})
    with pytest.raises(state.Refused):
        dispatch.dispatch(env.con, env.run, ["T1"], as_model="claude/claude-opus-5-6@high")


@pytest.mark.xfail(strict=True, reason="F2: an orchestrator reviewer pin goes through candidates.declared_decision, "
                   "which reads no reviewer floor, so gates.reviewer_pin keeps a below-floor pin")
def test_f2_an_orchestrator_reviewer_pin_below_the_floor_is_not_kept(tmp_path, monkeypatch):
    env = LiveEnv(tmp_path, monkeypatch)
    _set_minimum(env, "code_reviewer", 99)
    with db.transaction(env.con):  # gates.reviewer_pin reads the run's pinned config
        env.con.execute("UPDATE runs SET policy_json=? WHERE id='run-1428'", (dumps(env.config),))
    state.update_task(env.con, "run-1428", "T1", review_override=gates.review_pin(HAIKU_HIGH))
    run = state.get_run(env.con, "run-1428")
    assert gates.reviewer_pin(env.con, run, "code_reviewer", {"task_id": "T1"}) is None


# ------------------------------------------------------------------ fastlane (P21, P22)

def test_p21_fastlane_quality_check_applies_the_size_floor_to_the_orchestrators_route():
    assert "requires" in task_sizing.orchestrator_floor("claude/claude-haiku-5-5@high: haiku is plenty here", "M")
    assert task_sizing.orchestrator_floor("claude/claude-sonnet-5-5@high: sonnet is plenty here", "M") is None
    assert task_sizing.orchestrator_floor("claude/claude-sonnet-5-5@high: sonnet is plenty here", "XL") is not None


def test_p22_a_forced_fastlane_flag_and_the_xs_default_do_not_read_the_floor():
    low = {"task_size": "M", "task_size_rationale": "one module, two functions, no interfaces",
           "inline_quality": "claude/claude-haiku-5-5@high: haiku is plenty for this work"}
    risk = {"classification": "low"}
    forced = {"policy": "on", "by": "flag"}
    assert task_sizing.execution_mode("M", low, risk, fastlane=forced)["mode"] == "inline"
    auto = {"policy": "auto", "by": "default"}
    assert task_sizing.execution_mode("M", low, risk, fastlane=auto)["mode"] == "delegated"
    xs = {"task_size": "XS", "task_size_rationale": "one line change in one file"}
    assert task_sizing.execution_mode("XS", xs, risk, fastlane=auto)["mode"] == "inline"


# ------------------------------------------------------------------ the audit table

ROW = re.compile(r"^\|\s*(?P<id>[SP]\d+)\s*\|(?P<rest>.*)\|\s*$")
REQUIRED = {"S1", "S2", "S3", "S4", "S5", "S6", "S7"} | {f"P{n}" for n in range(1, 24)}
FLOORS = {"yes", "no", "exempt-by-design"}


def _rows() -> dict[str, dict]:
    rows = {}
    for line in AUDIT.read_text(encoding="utf-8").splitlines():
        m = ROW.match(line)
        if not m:
            continue
        cells = [c.strip() for c in m["rest"].split("|")]
        assert len(cells) == 6, f"{m['id']}: expected path, where, floor, why, test, issues; got {len(cells)} cells"
        path, where, floor, why, tests, issues = cells
        rows[m["id"]] = {"path": path, "where": where, "floor": floor, "why": why, "tests": tests, "issues": issues}
    return rows


def _symbols(where: str) -> list[tuple[str, str]]:
    return re.findall(r"`([\w/.]+\.py):(\w+)`", where)


def test_audit_has_a_complete_row_per_selection_path():
    rows = _rows()
    assert REQUIRED <= set(rows), sorted(REQUIRED - set(rows))
    for rid, row in rows.items():
        assert row["floor"] in FLOORS, (rid, row["floor"])
        assert row["why"] and row["tests"] and row["issues"], rid
        assert re.search(r"#\d+", row["issues"]), f"{rid} must cite an issue or decision"
        if row["floor"] == "exempt-by-design":
            assert re.search(r"#\d+|Rico \d{4}-\d{2}-\d{2}", row["issues"]), f"{rid} exempt without a decision"


def test_every_cited_function_and_proving_test_exists():
    for rid, row in _rows().items():
        symbols = _symbols(row["where"])
        assert symbols, f"{rid}: where must name file:function in backticks"
        for rel, name in symbols:
            path = REPO / "src" / "office" / rel if not rel.startswith(("src/", "tests/")) else REPO / rel
            assert path.is_file(), f"{rid}: {rel} does not exist"
            assert re.search(rf"^\s*(?:async )?def {name}\b", path.read_text(encoding="utf-8"), re.M), (rid, rel, name)
        for ref in re.findall(r"`(tests/[\w/.]+\.py)::(\w+)`", row["tests"]):
            path, name = REPO / ref[0], ref[1]
            assert path.is_file(), f"{rid}: {ref[0]} does not exist"
            assert re.search(rf"^def {name}\b", path.read_text(encoding="utf-8"), re.M), (rid, ref)
        assert re.search(r"`tests/[\w/.]+\.py::\w+`", row["tests"]), f"{rid}: no proving test named"
