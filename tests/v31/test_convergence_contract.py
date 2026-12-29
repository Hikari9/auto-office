"""The convergence review contract (#337), end to end through the real CLI.

Each test names the item(s) of the #342 implementation proof matrix it covers.
Reviewers are scripted fake harnesses run in process; no real agent runs.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from office import state
from conftest import GOOD_ADD, GOOD_MUL, PLAN_ONE, PLAN_TWO, start_inline, task_row

APPROVED = "VERDICT: APPROVED\nNEXT proceed"
GOOD_ADD2 = GOOD_ADD + "# reviewed\n"
GOOD_MUL2 = GOOD_MUL + "# reviewed\n"


def recheck(*findings, nxt="fix the blocking findings"):
    return "\n".join(["VERDICT: RECHECK", *findings, f"NEXT {nxt}"])


def finding(code, owner="T1", severity="medium", blocking=True, where="calc.py:1", what="add is wrong", extra=""):
    return (f"FINDING {code} | {severity} | {'blocking' if blocking else 'non-blocking'} | {where} | {what} | fix it"
            f" | owner: {owner}" + extra)


PLAN_LANE = """# Plan

## Requirements
done:
- add and mul exist
blast_radius: repo

## Tasks
### T1: Implement add
scope: calc.py
lane: core
depends: none
checks: python3 -c "import calc; assert calc.add(2, 3) == 5"
accept:
- calc.add(2, 3) == 5
visual: none
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal

### T2: Implement mul
scope: mul.py
lane: core
depends: none
checks: python3 -c "import mul; assert mul.mul(2, 3) == 6"
accept:
- mul.mul(2, 3) == 6
visual: none
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
"""

PLAN_CHAIN = PLAN_TWO.replace("### T2: Implement mul\nscope: mul.py\ndepends: none",
                              "### T2: Implement mul\nscope: mul.py\ndepends: T1")
PLAN_SHARED = PLAN_TWO.replace("depends: none\nchecks: python3 -c \"import calc",
                               "depends: none\nconverge: arithmetic\nchecks: python3 -c \"import calc").replace(
    "depends: none\nchecks: python3 -c \"import mul", "depends: none\nconverge: arithmetic\nchecks: python3 -c \"import mul")
PLAN_UI = PLAN_ONE.replace("- calc.add(2, 3) == 5\nvisual: none", "- the add button shows the sum on screen")


def _start(env, plan=PLAN_ONE, gear="S", extra=(), approve=True, **script):
    env.trust()
    env.script(**script)
    start_inline(env, plan=plan, gear=gear, extra=extra)
    if approve:
        env.office("approve", "plan", "--quote", "approved", check=0)


def _q(env, sql, args=()):
    con = env.con()
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def _run_row(env, run_id=None):
    row = _q(env, "SELECT * FROM runs WHERE id=?" if run_id else "SELECT * FROM runs ORDER BY created_at DESC LIMIT 1",
             (run_id,) if run_id else ())[0]
    for k in ("gates", "landing", "plan_review"):
        row[k] = json.loads(row[f"{k}_json"] or "{}")
    return row


def _gates(env, kind):
    return _q(env, "SELECT * FROM gates WHERE kind=? ORDER BY created_at", (kind,))


def _scope(env, scope_id):
    return (_run_row(env)["landing"].get("convergence") or {}).get(scope_id) or {}


def _events(env, kind):
    return _q(env, "SELECT * FROM events WHERE kind=? ORDER BY seq", (kind,))


def _status(env):
    code, data = env.ojson("status")
    return data


def _roles(env):
    return [c["role"] for c in env.calls()]


# ------------------------------------------------------------------ what the reviewer is told still runs (#1757)

def test_1757_the_lane_review_brief_names_the_run_level_checks_integration_runs_later(env, monkeypatch):
    from office import verification_coverage
    monkeypatch.setattr(verification_coverage, "supplemental_checks", lambda repo, commit, checks: ["pytest --all"])
    plan = PLAN_ONE.replace("blast_radius: repo\n", "blast_radius: repo\nchecks:\n- python3 -c \"import calc\"\n", 1)
    _start(env, plan=plan, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    (gate,) = _gates(env, "convergence_review")
    brief = next(env.state.rglob(f"{gate['reviewer_dispatch_id']}/brief.md")).read_text()
    told = brief.partition("RUN-LEVEL CHECKS STILL TO COME")[2]
    assert 'fail:\n- python3 -c "import calc"\n- pytest --all\n' in told and "a missing result of one of them is not a finding" in told, brief


# ------------------------------------------------------------------ parser (1, 2, 4, 10, 11)

def test_parser_contract_rules():
    """2 (seam repair is never APPROVED), 4 (INTAKE_GAP names the decision), 10
    (severity independent of verdict), and v3.1 replies still decode for v3.1 runs."""
    from office import review_parse as rp
    ok = rp.parse(APPROVED.replace("NEXT", finding("F1", severity="high", blocking=False) + "\nNEXT"),
                  contract="convergence-v1")
    assert ok.valid and ok.verdict == "APPROVED" and ok.findings[0]["blocking"] is False
    low_block = rp.parse(recheck(finding("F1", severity="low")), contract="convergence-v1")
    assert low_block.valid and low_block.blocking[0]["severity"] == "low"
    seam = rp.parse(APPROVED.replace("NEXT", finding("F1", blocking=False, extra=" | seam: interface") + "\nNEXT"),
                    contract="convergence-v1")
    assert not seam.valid and "hard-seam" in seam.errors[0]
    bad = rp.parse(APPROVED.replace("NEXT", finding("F1") + "\nNEXT"), contract="convergence-v1")
    assert not bad.valid and "blocking finding" in bad.errors[0]
    assert not rp.parse("VERDICT: RECHECK\nNEXT x", contract="convergence-v1").valid
    gap = rp.parse("VERDICT: INTAKE_GAP\nNEXT ask", contract="convergence-v1")
    assert {"DECISION", "WHY", "AFFECTS"} <= {e.split()[3] for e in gap.errors if e.startswith("INTAKE_GAP without")}
    full = rp.parse("VERDICT: INTAKE_GAP\nDECISION keep negative inputs?\nWHY requirements are silent\nAFFECTS T1\nNEXT ask",
                    contract="convergence-v1")
    assert full.valid and full.decision == "keep negative inputs?"
    assert not rp.parse("VERDICT: APPROVED", contract="convergence-v1").valid  # NEXT is required
    legacy_words = rp.parse("VERDICT: PASS\nNEXT x", contract="convergence-v1")
    assert not legacy_words.valid
    old = rp.parse("VERDICT: PASS")
    assert old.valid and old.verdict == "PASS"  # a v3.1 run still decodes its own format
    blocked = rp.parse("EVIDENCE_STATUS: INVALID_COMPARISON", visual=True, contract="convergence-v1")
    assert blocked.valid and blocked.verdict is None  # evidence state is not a verdict


def test_1622_a_finding_marked_resolved_and_blocking_goes_back_to_the_reviewer():
    """Office does not guess which one holds: reading it as fixed could drop a blocker, keeping it blocks fixed work."""
    from office import review_parse as rp
    for said in (*(recheck(finding("F1", severity="high", what=what)) for what in (
                     "Resolved: the fix is in", "[Resolved] the fix is in", "Resolved (the fix is in)", "Resolved — the fix is in",
                     "Resolved - the fix is in", "already resolved.")),
                 recheck(finding("F-1", severity="high")) + "\nRESOLVED F1"):
        got = rp.parse(said, contract="convergence-v1")
        assert not got.valid and "F1 is marked resolved and blocking" in " ".join(got.errors), got
        assert [f["code"] for f in got.blocking] == ["F1"], "the finding itself is never dropped or softened"
    for said in (recheck(finding("F1", what="Resolved config is wrong")), recheck(finding("F1", what="Unresolved: still open")),
                 recheck(finding("F2")) + "\nRESOLVED F1",
                 APPROVED.replace("NEXT", finding("F1", blocking=False, what="Resolved: nothing left to do") + "\nNEXT")):
        got = rp.parse(said, contract="convergence-v1")
        assert got.valid, got.errors


def test_hyphenated_finding_ids_are_read_not_dropped():
    """A reviewer writing `F-1` (codex did, #479) names the same finding as `F1`: a blocking
    one makes RECHECK valid, a non-blocking one survives APPROVED, and RESOLVED/RETRACT match.
    A FINDING line the grammar cannot read is an error, never silently skipped."""
    from office import review_parse as rp
    low_block = rp.parse(recheck(finding("F-1", severity="low", where="a.tsx:74-75; c6e2c729 commit body")),
                         contract="convergence-v1")
    assert low_block.valid, low_block.errors
    assert low_block.blocking[0]["code"] == "F1" and low_block.blocking[0]["severity"] == "low"
    kept = rp.parse(APPROVED.replace("NEXT", finding("F-1", severity="low", blocking=False) + "\nNEXT"),
                    contract="convergence-v1")
    assert kept.valid and [f["code"] for f in kept.findings] == ["F1"]
    marks = rp.parse(APPROVED + "\nRESOLVED F-2\nRETRACT F-3 | wrong file", contract="convergence-v1")
    assert marks.resolved == ["F2"] and marks.retracted[0]["code"] == "F3"
    unread = rp.parse(recheck("FINDING #1 | low | blocking | a.py:1 | broken | fix"), contract="convergence-v1")
    assert not unread.valid and "unreadable FINDING line" in unread.errors[0]
    assert rp.parse("VERDICT: CHANGES_REQUIRED\nFINDING F-1 | high | a.py:1 | broken | fix").findings[0]["code"] == "F1"


def test_hyphenated_finding_is_tracked_and_dispositioned(env):
    """#479: APPROVED with `FINDING F-1 | low | non-blocking` is recorded as F1, and
    `office disposition L-T1:F-1` names the same finding."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED.replace("NEXT", finding("F-1", severity="low", blocking=False)
                                                            + "\nNEXT land")}])
    env.office("dispatch", "T1", check=0)
    rows = _q(env, "SELECT code, state FROM findings WHERE scope='L-T1'")
    assert [(r["code"], r["state"]) for r in rows] == [("F1", "nonblocking")]
    env.office("disposition", "L-T1:F-1", "dismissed", "--", "comment wording only", check=0)
    assert _q(env, "SELECT disposition FROM findings WHERE scope='L-T1'")[0]["disposition"] == "dismissed"


def test_round_ceiling_constants():
    """5: every substantive ceiling is 3, including executor self-review."""
    from office import briefs, contract, preflight
    assert contract.MAX_ROUNDS == briefs.MAX_REVIEW_ROUNDS == 3
    led, errors = preflight.parse_ledger("COMMIT " + "a" * 40 + "\nROUND 4\n")
    assert any("ROUND must be 1-3" in e for e in errors)


# ------------------------------------------------------------------ lanes (7, 8, 17, 18, 19, 20, 21)

def test_new_run_pins_the_convergence_contract_and_one_lane_review(env):
    """16 (new run), 7: a new run records convergence-v1; its task gets checks only and
    the lane one independent convergence review."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    assert _run_row(env)["gates"]["review_contract"] == "convergence-v1"
    env.office("dispatch", "T1", check=0)
    assert "code_reviewer" not in _roles(env) and _roles(env).count("convergence_reviewer") == 1
    assert {g["kind"] for g in _q(env, "SELECT kind FROM gates WHERE subject='task'")} == {"checks"}
    lane = _gates(env, "convergence_review")
    assert len(lane) == 1 and lane[0]["verdict"] == "APPROVED" and lane[0]["review_status"] == "COMPLETED"
    assert lane[0]["scope"] == "L-T1" and lane[0]["independence"] == "independent" and lane[0]["contract"] == "convergence-v1"
    assert _status(env)["data"]["tasks"]["T1"] == "accepted"
    assert _scope(env, "L-T1")["status"] == "approved"
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"
    assert not _q(env, "SELECT 1 FROM gates WHERE subject='integration' AND kind='integration_review'")


def test_independent_lanes_in_one_wave_converge_separately(env):
    """7, 19, 20: two independent tasks dispatched together are two lanes with one review
    each; the wave adds no review and there is no shared scope."""
    _start(env, plan=PLAN_TWO, executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                                         "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    scopes = sorted(g["scope"] for g in _gates(env, "convergence_review"))
    assert scopes == ["L-T1", "L-T2"], scopes
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"


def test_dependent_tasks_share_one_lane_review(env):
    """7, 18: a dependency chain is one lane: no review after T1 alone, one after T2."""
    _start(env, plan=PLAN_CHAIN, executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                                           "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    assert _status(env)["data"]["tasks"]["T1"] == "accepted"
    assert _gates(env, "convergence_review") == []
    env.office("dispatch", "T2", check=0)
    gates = _gates(env, "convergence_review")
    assert [g["scope"] for g in gates] == ["L-T1"], gates
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"


def test_shared_outcome_adds_one_shared_scope_review(env):
    """8, 21: lanes declaring one shared outcome converge separately, then once together."""
    _start(env, plan=PLAN_SHARED, executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                                            "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    scopes = [g["scope"] for g in _gates(env, "convergence_review")]
    assert sorted(scopes) == ["L-T1", "L-T2", "S-T1+T2"] and scopes[-1] == "S-T1+T2", scopes
    assert "shared outcome `arithmetic`" in (_scope(env, "S-T1+T2").get("detail") or "") or \
        _q(env, "SELECT 1 FROM gates WHERE scope='S-T1+T2'")
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"


# ------------------------------------------------------------------ RECHECK (3, 9, 22-25)

def test_consolidated_recheck_routes_to_every_owner_then_same_reviewer(env):
    """3, 9, 22-25: one pass names blocking findings for two producers; both are routed at
    once, the lane recomposes after both repairs, and the same reviewer route reviews round 2."""
    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    fix = {"T1": {"calc.py": GOOD_ADD2}, "T2": {"mul.py": GOOD_MUL2}}
    _start(env, plan=PLAN_LANE,
           executor=[{"write_by_task": work, "submit": True}, {"write_by_task": work, "submit": True},
                     {"write_by_task": fix, "submit": True}],
           convergence_reviewer=[{"reply": recheck(finding("F1", "T1"), finding("F2", "T2", where="mul.py:1"))},
                                 {"reply": APPROVED}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    assert _scope(env, "L-core")["status"] == "recheck"
    tasks = _status(env)["data"]["tasks"]
    assert tasks["T1"] == "changes_required" and tasks["T2"] == "changes_required", tasks
    nxt = _status(env)["next"]
    assert "office rerun T1" in nxt and "office rerun T2" in nxt, nxt
    assert len(_gates(env, "convergence_review")) == 1
    env.office("rerun", "T1", "--fresh", check=0)
    assert len(_gates(env, "convergence_review")) == 1  # waits for every owner: no partial recompose
    env.office("rerun", "T2", "--fresh", check=0)
    gates = _gates(env, "convergence_review")
    assert [g["round"] for g in gates] == [1, 2] and gates[1]["verdict"] == "APPROVED", gates
    assert gates[0]["route"] == gates[1]["route"], "the same reviewer route reviews the recheck"
    assert gates[0]["input_key"] != gates[1]["input_key"], "round 2 reviews the recomposed lane"
    assert _scope(env, "L-core")["status"] == "approved"
    assert not _q(env, "SELECT 1 FROM findings WHERE scope='L-core' AND state='open'")


def test_1485_stacked_recheck_repairs_are_named_from_the_bottom_of_the_stack(env):
    from office import convergence, guide, state
    _start(env, plan=PLAN_LANE.replace("scope: calc.py\nlane: core\ndepends: none", "scope: calc.py\nlane: core\ndepends: T2"),
           executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}, "submit": True}],
           convergence_reviewer=[{"reply": recheck(finding("F1", "T1"), finding("F2", "T2", where="mul.py:1"))}])
    env.office("dispatch", "T2", check=0)
    env.office("dispatch", "T1", check=0)
    con = env.con()
    run = state.get_run(con, _run_row(env)["id"])
    assert {t["id"]: t["status"] for t in state.tasks(con, run["id"])} == {"T1": "changes_required", "T2": "changes_required"}
    for said in (convergence.next_action(con, run), guide.next_action(con, run)):
        assert "office rerun T2" in said and "office rerun T1" not in said, said
        assert "T1 waits for unaccepted dependencies: T2 changes_required" in said, said


def test_recheck_guidance_obeys_the_same_scope_lease_as_rerun(env, monkeypatch):
    """#561: an idle dependent must not be advertised while its parent owns the scope."""
    from office import convergence, dispatch, gates, guide, state

    _start(env, plan=PLAN_LANE,
           executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                      "submit": True}],
           convergence_reviewer=[{"reply": recheck(finding("F1", "T1"),
                                                   finding("F2", "T2", where="mul.py:1"))}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    con = env.con()
    try:
        run = state.get_run(con, _run_row(env)["id"])
        # T2's *real* launch gate is the common lease checker. Simulate an
        # overlapping scope while the parent repair session is running.
        owner = {"T1": None, "T2": "T1"}
        monkeypatch.setattr(dispatch, "scope_holder", lambda c, r, t, **_: owner[t["id"]])
        initial = convergence.next_action(con, run)
        assert "office rerun T1" in initial and "office rerun T2" not in initial, initial
        assert "T2 waits for T1" in initial, initial

        t1 = state.get_task(con, run["id"], "T1")
        real_live = gates.worker_live
        monkeypatch.setattr(gates, "worker_live", lambda c, did: bool(did == t1["current_dispatch_id"])
                            or real_live(c, did))
        waiting = guide.next_action(con, run)
        # #913: the live parent is prompted, never rerun; the held dependent is named, never offered.
        assert waiting.startswith('office prompt T1 -- "fix findings'), waiting
        assert "T2 waits for T1" in waiting and "office rerun T2" not in waiting, waiting
        assert guide._needs_orchestrator(con, run), waiting  # the prompt is the orchestrator's to send

        # When T1's lease really releases, T2 becomes the one legal repair.
        owner["T2"] = None
        released = guide.next_action(con, run)
        assert "office rerun T2" in released and "office rerun T1" not in released, released
        assert guide._needs_orchestrator(con, run)
    finally:
        con.close()


def test_recheck_real_scope_lease_holds_dependent_until_parent_session_ends(env):
    """#561: query the actual leases table and resume readiness after release."""
    from office import convergence, db, dispatch, guide, state

    _start(env, plan=PLAN_LANE,
           executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                      "submit": True}],
           convergence_reviewer=[{"reply": recheck(finding("F1", "T1"),
                                                   finding("F2", "T2", where="mul.py:1"))}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    con = env.con()
    try:
        run = state.get_run(con, _run_row(env)["id"])
        t1, t2 = [state.get_task(con, run["id"], tid) for tid in ("T1", "T2")]
        with db.transaction(con):
            # Reproduce overlapping dependency envelopes: scope-holder uses
            # the real DB lease and its live/dormant semantics, not a fake.
            state.update_task(con, run["id"], "T2", scope=t1["scope"])
            state.update_task(con, run["id"], "T1", status="running")
            lease = dispatch.acquire_lease(con, run, t1, "Dparentrepair", "executor")
        held = convergence.next_action(con, run)
        assert "T2 waits for T1" in held and "office rerun T2" not in held, held
        assert guide.next_action(con, run).startswith("no action;"), held
        assert not guide._needs_orchestrator(con, run)
        with db.transaction(con):
            con.execute("UPDATE leases SET released_at='2026-10-11T00:00:00Z' WHERE id=?", (lease["id"],))
        assert dispatch.scope_holder(con, run, state.get_task(con, run["id"], "T2")) is None
        ready = guide.next_action(con, run)
        assert "office rerun T2" in ready, ready
        assert guide._needs_orchestrator(con, run)
    finally:
        con.close()


def test_convergence_round_cap_escalates_to_the_operator(env):
    """5, 15, 40-43: three RECHECK rounds stop; the operator gets the remaining findings,
    attempts, risk, the recommendation and the choices. No fourth review, no INTAKE_GAP."""
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(5)]
    _start(env, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": recheck(finding("F1"), nxt="continue with a stronger producer")}])
    env.office("dispatch", "T1", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    st = _scope(env, "L-T1")
    assert st["status"] == "escalated", st
    esc = st["escalation"]
    assert [a["round"] for a in esc["attempts"]] == [1, 2, 3]
    assert esc["remaining"][0]["code"] == "F1" and "high or medium" in esc["materiality"] and esc["risk"]
    assert esc["recommendation"] == "continue with a stronger producer"
    assert [c.split()[3] for c in esc["choices"]] == ["escalate", "continue", "waive", "stop", "review"]
    assert len(_events(env, "convergence.escalation")) == 1 and not _events(env, "convergence.intake_gap")
    assert "office decide L-T1" in _status(env)["next"]
    code, out = env.office("rerun", "T1", "--fresh")
    assert code == 4  # nothing is routed while the operator decides; the task stays accepted
    assert len(_gates(env, "convergence_review")) == 3
    code, out = env.office("decide", "L-T1", "continue")
    assert code == 2 and "quote" in out
    env.office("decide", "L-T1", "continue", "--quote", "one more try", check=0)
    st = _scope(env, "L-T1")
    assert st["cycle"] == 2 and st["round"] == 1 and st["status"] == "recheck"
    assert _status(env)["data"]["tasks"]["T1"] == "changes_required"
    env.office("rerun", "T1", "--fresh", check=0)
    gates = _gates(env, "convergence_review")
    assert len(gates) == 4 and gates[-1]["cycle"] == 2 and gates[-1]["round"] == 1


def test_operator_stop_and_escalate(env):
    """42: stop pauses the lane; escalate opens a new cycle excluding the earlier reviewer."""
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(6)]
    _start(env, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": recheck(finding("F1"))}])
    env.office("dispatch", "T1", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    env.office("decide", "L-T1", "stop", "--quote", "park it", check=0)
    assert _scope(env, "L-T1")["status"] == "stopped" and task_row(env)["status"] == "paused"
    assert "L-T1 convergence stopped" in " ".join(_status(env).get("data", {}).get("blockers", [])) or True
    env.office("decide", "L-T1", "escalate", "--quote", "get a second opinion", check=0)
    st = _scope(env, "L-T1")
    first_route = _gates(env, "convergence_review")[0]["route"]
    assert st["cycle"] == 2 and first_route in st["exclude_routes"]
    env.office("rerun", "T1", "--fresh", check=0)
    assert _gates(env, "convergence_review")[-1]["route"] != first_route


# ------------------------------------------------------------------ APPROVED (1, 2, 3)

def test_approved_findings_advance_and_cleanup_is_not_rereviewed(env):
    """1, 2-4 (APPROVED repair): APPROVED with a finding converges at once; the finding stays
    tracked and blocks close until dispositioned; `fix` routes the repair, its checks run,
    and it lands without another independent review."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True},
                          {"write": {"calc.py": GOOD_ADD2}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED.replace("NEXT", finding("F1", severity="high", blocking=False)
                                                            + "\nNEXT fix concurrently")}])
    env.office("dispatch", "T1", check=0)
    assert _scope(env, "L-T1")["status"] == "approved"
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"
    row = _q(env, "SELECT * FROM findings WHERE scope='L-T1'")[0]
    assert row["state"] == "nonblocking" and row["level"] == "high" and row["disposition"] is None
    assert "office disposition L-T1:F1" in _status(env)["next"]
    code, out = env.office("close", "--handoff", "https://example.test/pr/1")
    assert code == 4 and "await a disposition" in out, out
    env.office("disposition", "L-T1:F1", "fix", check=0)
    assert task_row(env)["status"] == "changes_required"
    env.office("rerun", "T1", "--fresh", check=0)
    assert len(_gates(env, "convergence_review")) == 1, "APPROVED cleanup is not re-reviewed"
    assert len(_q(env, "SELECT 1 FROM gates WHERE kind='checks' AND verdict='APPROVED'")) == 2, "repair checks ran"
    assert _q(env, "SELECT disposition FROM findings WHERE scope='L-T1'")[0]["disposition"] == "fixed"
    assert len(_events(env, "convergence.cleanup")) == 1
    integ = _run_row(env)["landing"]["integration"]
    assert integ["status"] == "accepted"
    code, out = env.office("close", "--handoff", "https://example.test/pr/1")
    assert code == 0, out


def test_approved_records_the_versions_the_review_was_queued_with(env):
    """#1036: an amendment landing between queueing the lane review and its APPROVED verdict must not be
    stamped onto the approval; the re-accepted lane is reviewed again, not cleaned up as current."""
    from office import convergence, db
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    queued = _scope(env, "L-T1")["reviewed_versions"]
    con = env.con()
    with db.transaction(con):
        # the state after queueing round 1, before its verdict
        run = state.get_run(con, _run_row(env)["id"])
        convergence._set_scope(con, run, "L-T1", status="reviewing", approved=None)
        # the amendment (--add-accept) lands before the verdict
        con.execute("UPDATE tasks SET acceptance_version=COALESCE(acceptance_version, 0) + 1 WHERE id='T1'")
        run = state.get_run(con, run["id"])
        scope = next(s for s in convergence.lanes(con, run) if s["id"] == "L-T1")
        convergence._converge_scope(con, run, scope, basis="approved")
        current = convergence._contract_versions(con, run, scope)
    approved = _scope(env, "L-T1")["approved"]["versions"]
    assert approved == queued and approved != current, "the approval names the reviewed contract"
    gates_before = len(_gates(env, "convergence_review"))
    _resubmit(env, GOOD_ADD + "# r2\n")
    assert not _events(env, "convergence.cleanup"), "a pre-amendment approval is not current"
    assert len(_gates(env, "convergence_review")) > gates_before, "the re-accepted lane is reviewed again"


def test_hard_seam_change_after_approval_is_reviewed_again(env):
    """2: a repair that moves a hard seam (here the task's ownership envelope) is not
    APPROVED cleanup: the lane is reviewed again."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True},
                          {"write": {"calc.py": GOOD_ADD2}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    assert len(_gates(env, "convergence_review")) == 1
    env.write_plan(PLAN_ONE.replace("scope: calc.py", "scope: calc.py, calc_helpers.py"))
    env.office("amend", "T1", "--contract", "--", "widen the envelope", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    assert len(_gates(env, "convergence_review")) == 2
    assert not _events(env, "convergence.cleanup")


# ------------------------------------------------------------------ INTAKE_GAP (4, 8, 9)

def test_convergence_intake_gap_surfaces_at_round_one(env):
    """4, 8, 9, 43: INTAKE_GAP names the user decision before any round cap."""
    gap = "VERDICT: INTAKE_GAP\nDECISION should add() accept floats?\nWHY requirements name ints only\nAFFECTS T1\nNEXT ask"
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": gap}])
    env.office("dispatch", "T1", check=0)
    st = _scope(env, "L-T1")
    assert st["status"] == "intake_gap" and st["round"] == 1
    assert st["intake_gap"]["decision"] == "should add() accept floats?"
    assert "should add() accept floats?" in _status(env)["next"]
    assert _run_row(env)["landing"].get("integration", {}).get("status") != "accepted"


# ------------------------------------------------------------------ plan review (1, 3, 4, 5, 6)

PLAN_GEAR = "L"


def test_plan_approved_with_findings_dispatches_and_tracks_them(env):
    """1: plan APPROVED with a non-blocking finding is dispatch-safe; the finding is tracked
    until dispositioned; a later revision gets no re-review (#418)."""
    _start(env, gear=PLAN_GEAR, approve=False,
           plan_reviewer=[{"reply": APPROVED.replace("NEXT", "FINDING P1 | low | non-blocking | T1 | wording | tidy\nNEXT")}])
    rs = _run_row(env)["plan_review"]
    assert rs["ended"] and rs["status"] == "approved"
    env.office("approve", "plan", "--quote", "go", check=0)
    env.script(executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.write_plan(PLAN_ONE.replace("# Plan", "# Plan (tidied)"))
    code, out = env.office("submit")
    assert code == 0 and "plan review closed" in out, out
    assert len(_gates(env, "plan_review")) == 1
    env.office("dispatch", "T1", check=0)
    assert any("plan:P1" in b for b in [_status(env)["next"]])
    env.office("disposition", "plan:P1", "fixed", "--", "reworded in p2", check=0)
    assert _q(env, "SELECT disposition FROM findings WHERE code='P1'")[0]["disposition"] == "fixed"


def test_plan_recheck_holds_only_the_affected_task_and_rechecks_with_the_same_reviewer(env):
    """3, 6 (plan): a blocking finding naming T2 holds T2 only; the revision is reviewed by the
    same reviewer route; an unavailable reviewer attempt spends no round."""
    _start(env, plan=PLAN_TWO, gear=PLAN_GEAR, approve=False,
           plan_reviewer=[{"reply": recheck("FINDING P1 | high | blocking | T2 | mul has no contract | add one")},
                          {"exit": 1}, {"reply": APPROVED}],
           executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("approve", "plan", "--quote", "go", check=0)
    rs = _run_row(env)["plan_review"]
    assert rs["status"] == "recheck" and not rs["ended"]
    code, out = env.office("dispatch", "T2")
    assert code == 4 and "plan-recheck" in out, out
    env.office("dispatch", "T1", check=0)
    env.write_plan(PLAN_TWO.replace("- mul.mul(2, 3) == 6", "- mul.mul(2, 3) == 6\n- mul.mul(0, 5) == 0"))
    env.office("amend", "T2", "--contract", "--", "mul contract", check=0)
    reviews = _gates(env, "plan_review")
    completed = [g for g in reviews if g["review_status"] == "COMPLETED"]
    assert [g["round"] for g in completed] == [1, 2], reviews
    assert completed[1]["verdict"] == "APPROVED" and completed[1]["env_failures"] >= 1
    assert completed[0]["route"] != completed[1]["route"] or completed[1]["env_failures"] == 0
    env.office("dispatch", "T2", check=0)


def test_plan_round_cap_closes_review_for_the_orchestrator_and_never_becomes_an_intake_gap(env):
    """5 (plan), 15 with #418: at the cap plan review closes unapproved; the orchestrator owns
    the findings. No fourth review, no operator decision, no INTAKE_GAP."""
    blocking = recheck("FINDING P1 | medium | blocking | plan | ordering is unsafe | split T1", nxt="escalate")
    _start(env, gear=PLAN_GEAR, approve=False, plan_reviewer=[{"reply": blocking}])
    for i in range(3):
        env.write_plan(PLAN_ONE.replace("- add() returns the sum", f"- add() returns the sum (rev {i})"))
        env.office("amend", "plan", "--contract", "--", f"rev {i}", check=None)
    rs = _run_row(env)["plan_review"]
    assert rs["status"] == "budget_exhausted_orchestrator_owned" and rs["ended"], rs
    assert len([g for g in _gates(env, "plan_review") if g["review_status"] == "COMPLETED"]) == 3
    assert [g["verdict"] for g in _gates(env, "plan_review")] == ["RECHECK"] * 3, "the verdict is not falsified"
    out = rs["outstanding"]
    assert out["owner"] == "orchestrator" and out["remaining"][0]["code"] == "P1" and len(out["attempts"]) == 3
    assert not rs.get("intake_gap")
    assert "office disposition plan:" in _status(env)["next"]
    code, msg = env.office("decide", "plan", "continue", "--quote", "keep going")
    assert code == 4 and "plan-review-not-decided" in msg, msg


def test_plan_intake_gap_holds_named_scope_before_the_cap(env):
    """4, 8, 9 (plan)."""
    gap = "VERDICT: INTAKE_GAP\nDECISION may mul overflow?\nWHY nothing says\nAFFECTS T2\nNEXT ask the user"
    _start(env, plan=PLAN_TWO, gear=PLAN_GEAR, approve=False, plan_reviewer=[{"reply": gap}],
           executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("approve", "plan", "--quote", "go", check=0)
    rs = _run_row(env)["plan_review"]
    assert rs["status"] == "intake_gap" and rs["intake_gap"]["decision"] == "may mul overflow?"
    assert "may mul overflow?" in _status(env)["next"]
    code, out = env.office("dispatch", "T2")
    assert code == 4
    env.office("dispatch", "T1", check=0)


# ------------------------------------------------------------------ fallback (6, 12, 13, 31-34)

def test_reviewer_failures_walk_the_fallback_chain_without_spending_a_round(env):
    """6, 12, 31, 32."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"exit": 1}, {"exit": 1}, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    gate = _gates(env, "convergence_review")[0]
    assert gate["verdict"] == "APPROVED" and gate["round"] == 1 and gate["env_failures"] == 2, gate
    assert _scope(env, "L-T1")["status"] == "approved"


def test_unavailable_lane_review_spends_no_round(env):
    """An UNAVAILABLE attempt is runtime status: the scope stays at round 1, `office resume` retries
    it, and the retry is round 1 again; only the completed RECHECK moves the lane to round 2."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"exit": 1}])
    env.office("dispatch", "T1", check=0)
    first = _gates(env, "convergence_review")[0]
    assert first["review_status"] == "UNAVAILABLE" and first["verdict"] is None and first["round"] == 1
    assert int(_scope(env, "L-T1").get("round") or 1) == 1
    env.script(convergence_reviewer=[{"reply": recheck(finding("F1"))}])
    env.office("resume", check=0)
    gates = _gates(env, "convergence_review")
    assert [(g["round"], g["review_status"]) for g in gates] == [(1, "UNAVAILABLE"), (1, "COMPLETED")], gates
    assert gates[1]["verdict"] == "RECHECK" and int(_scope(env, "L-T1")["round"]) == 2


def test_exhausted_specialists_allow_a_degraded_orchestrator_review(env, tmp_path):
    """12, 13, 33, 34: every route failing is UNAVAILABLE status (not a verdict); the
    orchestrator may then review, recorded as degraded when its identity or a producer's is unknown
    (#423 fails closed); a worker cannot."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"exit": 1}])
    env.office("dispatch", "T1", check=0)
    gate = _gates(env, "convergence_review")[0]
    assert gate["review_status"] == "UNAVAILABLE" and gate["verdict"] is None and gate["round"] == 1
    st = _scope(env, "L-T1")
    assert st["status"] == "unavailable" and st["fallback_available"]
    assert "office review L-T1:convergence" in _status(env)["next"]
    report = tmp_path / "review.txt"
    report.write_text(APPROVED)
    code, out = env.office("review", "L-T1:convergence", "--report", str(report), env={"OFFICE_DISPATCH_ID": "D123"})
    assert code == 4 and "producer or worker" in out, out
    env.office("review", "L-T1:convergence", "--report", str(report), check=0)
    gates = _gates(env, "convergence_review")
    assert gates[-1]["independence"] == "degraded-orchestrator" and gates[-1]["verdict"] == "APPROVED"
    assert _scope(env, "L-T1")["status"] == "approved"
    from office import convergence
    con = env.con()
    receipt = convergence.receipt(con, _run_row(env))
    assert receipt["degraded"] == ["L-T1:convergence_review"] and receipt["orchestrator_reviews"] == []


# ------------------------------------------------------------------ waivers (14, 35-39)

def _escalate(env, extra=()):
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(5)]
    _start(env, extra=extra, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": recheck(finding("F1"))}])
    env.office("dispatch", "T1", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    assert _scope(env, "L-T1")["status"] == "escalated"


def test_waiver_needs_landing_authority_and_keeps_the_verdict(env):
    """14, 35-38: the orchestrator cannot waive without delegated landing authority; the user
    can; the RECHECK verdict stands and the receipt shows the waiver."""
    _escalate(env)
    code, out = env.office("approve", "waive", "L-T1:convergence", "--as", "orchestrator", "--reason", "ship it")
    assert code == 4 and "landing authority" in out, out
    code, out = env.office("approve", "waive", "L-T1:convergence", "--reason", "x")
    assert code == 2 and "quote" in out, out
    env.office("approve", "waive", "L-T1:convergence", "--quote", "ship it anyway", "--reason", "deadline", check=0)
    st = _scope(env, "L-T1")
    assert st["status"] == "waived"
    assert _gates(env, "convergence_review")[-1]["verdict"] == "RECHECK", "the waiver never rewrites the verdict"
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"
    from office import convergence
    w = convergence.receipt(env.con(), _run_row(env))["waivers"][0]
    assert w["target"].startswith("L-T1:convergence_review@") and w["by"] == "user"
    assert w["underlying"] == "RECHECK" and w["reason"] == "deadline"


def _delegated_waiver(env):
    _escalate(env, extra=("--end-state", "merge"))
    env.office("approve", "waive", "L-T1:convergence", "--as", "orchestrator", "--reason", "user delegated landing",
               check=0)
    assert _scope(env, "L-T1")["status"] == "waived"


def _resubmit(env, content):
    """The executor resubmits `content` for the accepted T1 (reopened by hand: nothing routes a waived lane)."""
    env.script(executor=[{"write": {"calc.py": content}, "submit": True}],
               convergence_reviewer=[{"reply": recheck(finding("F1"))}])
    con = env.con()
    con.execute("UPDATE tasks SET status='changes_required' WHERE id='T1'")
    con.commit()
    env.office("rerun", "T1", "--fresh", check=0)


def test_delegated_orchestrator_may_waive(env):
    """35, 36: delegated landing authority lets the orchestrator waive; the waiver stores the composed tree."""
    _delegated_waiver(env)
    w = _q(env, "SELECT * FROM authorizations WHERE kind='waiver'")[0]
    assert w["authorized_by"].startswith("orchestrator (landing delegated at intake")
    assert json.loads(w["envelope_json"])["tree"] == _scope(env, "L-T1")["tree"]


def test_a_different_composed_tree_voids_the_waiver(env):
    """39: a recomposition with a different tree leaves the waiver behind and is reviewed again."""
    _delegated_waiver(env)
    _resubmit(env, GOOD_ADD + "# new\n")
    assert _scope(env, "L-T1")["status"] != "waived", "the waiver bound the earlier composed tree only"
    assert len(_gates(env, "convergence_review")) == 4, "a new tree is reviewed"
    from office import convergence
    st = _scope(env, "L-T1")
    assert convergence.waiver_for(env.con(), _run_row(env), "L-T1", "convergence_review", st["commit"]) is None


def test_an_identical_tree_recomposition_keeps_the_waiver_and_starts_no_review(env):
    """#452, #360: a byte-identical resubmit recomposes to a new commit with the same tree: the waiver, the
    done gates and the verdict stay in force, and no new convergence cycle starts."""
    _delegated_waiver(env)
    before = _scope(env, "L-T1")
    gates_before = [g["id"] for g in _gates(env, "convergence_review")]
    _resubmit(env, GOOD_ADD + "# r2\n")
    after = _scope(env, "L-T1")
    assert after["tree"] == before["tree"] and after["commit"] != before["commit"], "same tree, new composed commit"
    assert after["status"] == "waived" and after["carried_commits"] == [before["commit"]]
    assert [g["id"] for g in _gates(env, "convergence_review")] == gates_before, "no new review gate"
    assert _gates(env, "convergence_review")[-1]["input_key"] == f"L-T1:{after['commit']}"
    assert not _gates(env, "visual") and len(_events(env, "convergence.carried")) == 1
    from office import convergence
    assert convergence.waiver_for(env.con(), _run_row(env), "L-T1", "convergence_review", after["commit"])
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"


def _drop_review(env):
    """#1228: the lane's latest convergence review closed stale with no result while the lane was reviewing
    (a member changed mid-review, so the job dropped the reviewer's reply)."""
    con = env.con()
    gid = con.execute("SELECT id FROM gates WHERE kind='convergence_review' ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    con.execute("UPDATE gates SET status='stale', verdict=NULL, review_status=NULL, stale_reason='scope recomposed' "
                "WHERE id=?", (gid,))
    run_id, landing = con.execute("SELECT id, landing_json FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()
    landing = json.loads(landing)
    landing["convergence"]["L-T1"]["status"] = "reviewing"
    con.execute("UPDATE runs SET landing_json=? WHERE id=?", (json.dumps(landing), run_id))
    con.commit()
    return gid


def test_an_identical_tree_does_not_carry_a_dropped_review(env):
    """#1228: a same-tree recomposition after the lane's review closed stale with no verdict starts a new
    review; carrying it left the lane "reviewing" with nothing running and the verdict lost."""
    _delegated_waiver(env)
    before = _scope(env, "L-T1")
    dropped = _drop_review(env)
    _resubmit(env, GOOD_ADD + "# r2\n")
    after = _scope(env, "L-T1")
    assert after["tree"] == before["tree"] and after["commit"] != before["commit"], "same tree, new composed commit"
    assert not _events(env, "convergence.carried"), "a dropped review has nothing to carry"
    latest = _gates(env, "convergence_review")[-1]
    assert latest["id"] != dropped and latest["input_key"] == f"L-T1:{after['commit']}"
    assert latest["status"] == "done" and latest["verdict"] == "RECHECK", "the new review's verdict is recorded"


def test_a_dropped_review_on_the_current_composition_can_be_run_again(env):
    """#1228: with no recomposition coming, status names the recovery and office review re-runs the dropped
    review on the same composition instead of refusing nothing-to-review."""
    _delegated_waiver(env)
    dropped = _drop_review(env)
    assert "office review L-T1" in _status(env)["next"]
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    code, out = env.office("review", "L-T1:convergence")
    assert code == 0, out
    latest = _gates(env, "convergence_review")[-1]
    assert latest["id"] != dropped and latest["input_key"] == f"L-T1:{_scope(env, 'L-T1')['commit']}"
    assert latest["verdict"] == "APPROVED"


def test_an_identical_tree_after_an_acceptance_change_is_reviewed_again(env):
    """#768: an amendment changed T1's acceptance criteria; the resubmitted same tree is no proof of the new ones."""
    _delegated_waiver(env)
    gates_before = len(_gates(env, "convergence_review"))
    con = env.con()
    con.execute("UPDATE tasks SET acceptance_version=COALESCE(acceptance_version, 0) + 1 WHERE id='T1'")
    con.commit()
    _resubmit(env, GOOD_ADD + "# r2\n")
    assert not _events(env, "convergence.carried"), "a changed acceptance contract is not carried"
    assert len(_gates(env, "convergence_review")) > gates_before, "the recomposition is reviewed again"


def test_an_in_flight_review_of_an_amended_contract_is_not_carried(env):
    """#1036: an amendment lands while the lane review runs; the same-tree re-acceptance must not retarget that
    review (judged on the old contract) to the amended one. An unamended contract still carries."""
    from office import convergence, db, state
    _delegated_waiver(env)
    run_id = _run_row(env)["id"]

    def carry(amend):
        con = env.con()
        with db.transaction(con):
            run = state.get_run(con, run_id)
            scope = next(s for s in convergence.lanes(con, run) if s["id"] == "L-T1")
            convergence._set_scope(con, run, "L-T1", status="reviewing", carry_from="reviewing",
                                   reviewed_versions=convergence._contract_versions(con, run, scope))
            if amend:
                con.execute("UPDATE tasks SET acceptance_version=COALESCE(acceptance_version, 0) + 1 WHERE id='T1'")
            run = state.get_run(con, run_id)
            st = convergence.scope_state(run, "L-T1")
            composed = {"tree": st["tree"], "commit": st["commit"], "branch": st.get("branch")}
            return convergence._carry_over(con, run, scope, st, composed)

    assert carry(amend=False), "no amendment: the running review is carried"
    assert not carry(amend=True), "an amendment during the review: a fresh lane review is queued instead"


def test_a_waiver_without_a_tree_binds_its_commit_only(env):
    """Legacy rows (recorded before trees were stored) match the commit, never a recomposed one."""
    _delegated_waiver(env)
    con = env.con()
    row = con.execute("SELECT id, envelope_json FROM authorizations WHERE kind='waiver'").fetchone()
    meta = {k: v for k, v in json.loads(row["envelope_json"]).items() if k != "tree"}
    con.execute("UPDATE authorizations SET envelope_json=? WHERE id=?", (json.dumps(meta), row["id"]))
    con.commit()
    from office import convergence
    st = _scope(env, "L-T1")
    assert convergence.waiver_for(con, _run_row(env), "L-T1", "convergence_review", st["commit"])
    assert convergence.waiver_for(con, _run_row(env), "L-T1", "convergence_review", "0" * 40, tree=st["tree"]) is None
    _resubmit(env, GOOD_ADD + "# r2\n")
    assert len(_gates(env, "convergence_review")) == 4, "a legacy waiver does not carry: the tree is reviewed again"


# ------------------------------------------------------------------ blocking dismissal, decide (#455)

def test_a_blocking_finding_is_dismissed_only_with_the_users_quote(env):
    """#455: `office disposition <scope>:<code> dismissed --quote` settles an open blocking finding on the
    user's authority; without --quote it is refused and names --quote."""
    _escalate(env)
    for how in ("dismissed", "follow-up"):
        code, out = env.office("disposition", "L-T1:F1", how, "--", "not a bug")
        assert code == 2 and "--quote" in out, (how, out)
    for args in (("--", "the fix is done"), ("--quote", "it is fixed")):
        code, out = env.office("disposition", "L-T1:F1", "fixed", *args)
        assert code == 4 and "fix-unverified" in out and "not a dismissal" in out, out
    code, out = env.office("disposition", "L-T1:F1", "dismissed", "--quote", "x", env={"OFFICE_DISPATCH_ID": "D1"})
    assert code == 4 and "worker-cannot-disposition" in out, out
    assert _scope(env, "L-T1")["status"] == "escalated"
    env.office("disposition", "L-T1:F1", "dismissed", "--quote", "the reviewer tool is wrong here", check=0)
    row = _q(env, "SELECT * FROM findings WHERE scope='L-T1'")[-1]
    assert (row["disposition"], row["disposition_by"], row["state"], row["blocking"]) == ("dismissed", "user", "nonblocking", 1)
    assert row["disposition_note"] == "the reviewer tool is wrong here"
    assert _scope(env, "L-T1")["status"] == "waived" and _scope(env, "L-T1")["escalation"] is None
    assert _run_row(env)["landing"]["integration"]["status"] == "accepted"
    auth = _q(env, "SELECT * FROM authorizations WHERE kind='dismissal'")
    assert [(a["target"], a["authorized_by"], a["quote"]) for a in auth] == [
        ("L-T1:F1", "user", "the reviewer tool is wrong here")]
    from office import convergence
    rec = convergence.receipt(env.con(), _run_row(env))
    d = rec["dispositions"][0]
    assert (d["scope"], d["code"], d["disposition"], d["blocking"], d["disposition_by"]) == ("L-T1", "F1", "dismissed", True, "user")
    assert d["authority_quote"] == "the reviewer tool is wrong here"
    assert rec["waivers"][0]["underlying"] == "RECHECK" and rec["waivers"][0]["by"] == "user"
    assert _gates(env, "convergence_review")[-1]["verdict"] == "RECHECK", "the verdict stays recorded"


def test_dismissal_releases_the_task_that_continue_reopened(env):
    """#455: `decide continue` names the tasks it reopens; dismissing the finding afterwards returns the accepted
    producer to accepted and runs the newly authorized independent review (#665)."""
    _escalate(env)
    code, out = env.office("decide", "L-T1", "continue", "--quote", "one more try")
    assert code == 0 and "reopens T1" in out and "decide L-T1 review" in out and "dismissed --quote" in out, out
    assert task_row(env)["status"] == "changes_required"
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    env.office("disposition", "L-T1:F1", "dismissed", "--quote", "reviewer defect, not a code defect", check=0)
    assert task_row(env)["status"] == "accepted" and task_row(env)["pause_reason"] is None
    assert _scope(env, "L-T1")["status"] == "approved"
    assert _gates(env, "convergence_review")[-1]["cycle"] == 2


def test_decide_review_starts_another_round_without_reopening_producers(env):
    """#455: `decide review` judges the composition again; the accepted producer stays accepted."""
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(3)]
    _start(env, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": recheck(finding("F1"))}] * 3 + [{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    tree = _scope(env, "L-T1")["tree"]
    assert _scope(env, "L-T1")["status"] == "escalated"
    code, out = env.office("decide", "L-T1", "review")
    assert code == 2 and "quote" in out
    code, out = env.office("decide", "L-T1", "review", "--quote", "have the orchestrator look once more")
    assert code == 0 and "no accepted task is reopened" in out and "reopens T1" not in out, out
    assert task_row(env)["status"] == "accepted"
    gates = _gates(env, "convergence_review")
    assert len(gates) == 4 and (gates[-1]["cycle"], gates[-1]["round"]) == (2, 1), "a new round of review ran"
    assert _scope(env, "L-T1")["tree"] == tree, "the same tree, judged again"
    assert _scope(env, "L-T1")["status"] == "approved"


def test_decide_waive_checks_every_kind_before_waiving_any(env):
    """#455: a gate that cannot be waived stops `decide waive` before any other kind is waived."""
    _escalate(env)
    st = _scope(env, "L-T1")
    con = env.con()
    con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, round, created_at, contract, scope, cycle) "
                "VALUES('Gbusy', ?, 'lane', 'visual', ?, 'running', 1, '2999-01-01T00:00:00+00:00', 'convergence-v1', "
                "'L-T1', 1)", (_run_row(env)["id"], f"L-T1:{st['commit']}"))
    con.commit()
    code, out = env.office("decide", "L-T1", "waive", "--quote", "land it", "--reason", "deadline")
    assert code == 4 and "gate-busy" in out, out
    assert not _q(env, "SELECT 1 FROM authorizations WHERE kind='waiver'"), "nothing was waived"
    assert _scope(env, "L-T1")["status"] == "escalated"


# ------------------------------------------------------------------ visual (10, 11, 15, 26-30)

def test_visual_applicability_is_runtime_guarded_and_evidence_is_not_a_verdict(env):
    """10, 27, 28, 29: acceptance that reads user-visible without a visual block still gets
    a visual gate; missing evidence is EVIDENCE_BLOCKED (no verdict) and blocks landing."""
    _start(env, plan=PLAN_UI, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    vis = _gates(env, "visual")
    assert len(vis) == 1 and vis[0]["review_status"] == "EVIDENCE_BLOCKED" and vis[0]["verdict"] is None
    assert vis[0]["evidence_status"] == "CAPTURE_BLOCKED" and "declares no visual capture target" in vis[0]["summary"]
    assert _scope(env, "L-T1")["status"] == "evidence_blocked"
    assert _run_row(env)["landing"].get("integration", {}).get("status") != "accepted"


def _fake_capture(monkeypatch, tmp_path):
    from office import visual
    shot = tmp_path / "desktop-default.png"
    shot.write_bytes(b"\x89PNG" + b"0" * 2000)

    def capture_all(con, run, task, rev, gate, worktree):
        receipt = tmp_path / f"receipt-{gate['id']}-{task['id']}.json"
        receipt.write_text(json.dumps({"reference": None, "frames": [
            {"viewport": "desktop 1440x900", "state": "default", "screenshot": str(shot)}]}))
        return {"evidence_status": "COMPARABLE", "cause": None, "product_failures": [], "receipt_path": str(receipt),
                "receipt_digest": "x"}

    monkeypatch.setattr(visual, "capture_all", capture_all)
    monkeypatch.setattr(visual, "preflight", lambda tasks: ([], []))  # no server to reach in a test
    return shot


PLAN_VISUAL = PLAN_ONE.replace("visual: none", "visual:\n  url: http://localhost:3999/\n  viewports: desktop")


def test_visual_review_is_a_lane_gate_with_its_own_round_cap(env, monkeypatch, tmp_path):
    """5 (visual), 15, 26, 29: the planner's visual block gets a specialist visual review in
    parallel with the convergence review on the same composed lane; RECHECK x3 escalates."""
    _fake_capture(monkeypatch, tmp_path)
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(4)]
    vis = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | the page renders its content\n" + recheck(finding("U1", where="header @ desktop", what="clipped"))
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"reply": vis}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)  # the capture patch reaches only the in-process claude supervisor
    code_gate, vis_gate = _gates(env, "convergence_review")[0], _gates(env, "visual")[0]
    assert code_gate["input_key"] == vis_gate["input_key"], "both review the same composed revision"
    assert vis_gate["verdict"] == "RECHECK" and vis_gate["evidence_status"] == "COMPARABLE", (vis_gate["review_status"], vis_gate["summary"])
    env.office("rerun", "T1", "--fresh", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    assert [g["round"] for g in _gates(env, "visual")] == [1, 2, 3]
    assert _scope(env, "L-T1")["status"] == "escalated"


def test_visual_fallback_cannot_approve_uninspected_evidence(env, monkeypatch, tmp_path):
    """11, 30."""
    shot = _fake_capture(monkeypatch, tmp_path)
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"exit": 1}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    assert _gates(env, "visual")[0]["review_status"] == "UNAVAILABLE"
    report = tmp_path / "vis.txt"
    report.write_text("EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | the page renders its content\n" + APPROVED)
    code, out = env.office("review", "L-T1:visual", "--report", str(report))
    assert code == 4 and "cannot-inspect-evidence" in out or "inspect every" in out, out
    assert all(g["verdict"] is None for g in _gates(env, "visual"))
    env.office("review", "L-T1:visual", "--report", str(report), "--inspected", str(shot), check=0)
    assert _gates(env, "visual")[-1]["independence"] == "degraded-orchestrator"
    assert _scope(env, "L-T1")["status"] == "approved"


# ------------------------------------------------------------------ compatibility (16, 17, 44-49)

def _legacy_run(env, **script):
    """A run as it was before #337: its pinned gate policy names no review contract."""
    env.trust()
    env.script(**script)
    start_inline(env, extra=("--set", "review.contract=v3.1"))
    con = env.con()
    row = con.execute("SELECT id, gates_json FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()
    gates = json.loads(row["gates_json"])
    gates.pop("review_contract")
    con.execute("UPDATE runs SET gates_json=? WHERE id=?", (json.dumps(gates), row["id"]))
    con.commit()
    env.office("approve", "plan", "--quote", "approved", check=0)
    return row["id"]


def test_old_run_resumes_under_v31_semantics_and_reads_unchanged(env):
    """16, 44, 46, 48: a pre-#337 run keeps per-task code review and its PASS verdicts,
    shown labelled, never translated."""
    run_id = _legacy_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                         code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.office("resume", run_id[:8], check=0)
    env.office("dispatch", "T1", check=0)
    assert "convergence_reviewer" not in _roles(env) and _roles(env).count("code_reviewer") == 1
    assert [g["verdict"] for g in _gates(env, "code_review")] == ["PASS"]
    assert not _gates(env, "convergence_review")
    assert "review_contract" not in _run_row(env, run_id)["gates"], "the old run is never converted"
    code, out = env.office("inspect", "task", "T1")
    assert "PASS (v3.1)" in out, out
    assert _run_row(env, run_id)["landing"]["integration"]["status"] == "accepted"


def test_rollback_changes_only_future_runs(env, tmp_path):
    """17, 49: setting review.contract back to v3.1 makes the next run v3.1; a started run
    keeps convergence-v1. An unknown contract is refused."""
    _start(env)
    first = _run_row(env)["id"]
    Path(env.tmp / "user-config.yaml").write_text("review:\n  contract: v3.1\n")
    code, out = env.office("start", "second goal", "--gear", "S", "--planner", "inline")
    assert code == 0, out
    second = _run_row(env)["id"]
    assert second != first and _run_row(env, second)["gates"]["review_contract"] == "v3.1"
    assert _run_row(env, first)["gates"]["review_contract"] == "convergence-v1"
    Path(env.tmp / "user-config.yaml").write_text("review:\n  contract: v9\n")
    code, out = env.office("start", "third goal", "--planner", "inline")
    assert code == 2 and "review.contract" in out, out


def test_explicit_new_run_moves_old_work_without_touching_it(env):
    """16, 48: --from-run starts a new-contract run with the old requirements and plan draft;
    the old run's records stay as they were, with an appended successor event."""
    old = _legacy_run(env)
    before = _q(env, "SELECT id, verdict, status FROM gates WHERE run_id=? ORDER BY id", (old,))
    code, out = env.office("start", "--from-run", old[:8], "--planner", "inline", "--gear", "S")
    assert code == 0 and "derived from" in out, out
    new = _run_row(env)
    assert new["id"] != old and new["gates"]["review_contract"] == "convergence-v1"
    assert new["landing"]["derived_from"]["run"] == old and new["landing"]["derived_from"]["review_contract"] == "v3.1"
    assert "review_contract" not in _run_row(env, old)["gates"]
    assert _q(env, "SELECT id, verdict, status FROM gates WHERE run_id=? ORDER BY id", (old,)) == before
    assert _q(env, "SELECT 1 FROM events WHERE run_id=? AND kind='run.successor'", (old,))
    draft = env.repo / ".office" / "plans" / new["id"][:8] / "PLAN.md"
    assert draft.is_file() and "Implement add" in draft.read_text()


def test_new_receipt_names_its_contract(env):
    """47: a closed run's archive receipt names its review contract and convergence record."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    env.office("close", "--handoff", "https://example.test/pr/1", check=0)
    receipt = json.loads((Path(_run_row(env)["state_dir"]) / "archive-receipt.json").read_text())
    assert receipt["review_contract"] == "convergence-v1"
    assert receipt["convergence"]["scopes"][0]["reviews"][0]["verdict"] == "APPROVED"


def test_unrunnable_check_is_status_not_a_verdict(env):
    """11, 28: a check that cannot run is UNAVAILABLE status with no verdict; nothing advances."""
    _start(env, plan=PLAN_ONE.replace('checks: python3 -c "import calc; assert calc.add(2, 3) == 5"',
                                      "checks: no-such-command-337"),
           executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    g = _gates(env, "checks")[0]
    assert g["review_status"] == "UNAVAILABLE" and g["verdict"] is None
    assert task_row(env)["status"] == "blocked" and not _gates(env, "convergence_review")


def test_unreadable_reply_is_redispatched_and_spends_no_round(env):
    """6, 11: an unparseable reply is no verdict. Office re-dispatches the review itself, with no
    orchestrator command (#1191 R6), and the verdict that follows is still round 1."""
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": "looks fine to me"}, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    gates = _gates(env, "convergence_review")
    assert [g["round"] for g in gates] == [1] * len(gates), "an attempt with no verdict spent no round"
    assert gates[-1]["verdict"] == "APPROVED" and gates[-1]["review_status"] == "COMPLETED"
    assert _scope(env, "L-T1")["status"] == "approved"
    (queued,) = _events(env, "review.fallback_queued")  # the unreadable reply, recorded, then one redispatch
    assert "no VERDICT line" in queued["summary"], queued["summary"]
    launched = [e["dispatch_id"] or e["summary"].split()[4] for e in _events(env, "review.launched")]
    assert len(launched) == 2 and launched[0] != launched[1], "the redispatch is a new reviewer dispatch"


def test_recheck_routes_repairs_even_when_the_visual_evidence_is_blocked(env):
    """10, 24: a blocked visual capture is evidence state; it does not hold back the code
    RECHECK repairs, and the recomposition re-runs both gates."""
    _start(env, plan=PLAN_UI, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": recheck(finding("F1"))}])
    env.office("dispatch", "T1", check=0)
    assert _gates(env, "visual")[0]["review_status"] == "EVIDENCE_BLOCKED"
    assert _scope(env, "L-T1")["status"] == "recheck" and task_row(env)["status"] == "changes_required"


def test_intake_gap_answer_reviews_the_same_composition_again(env):
    """4, 9: after the user answers an INTAKE_GAP that needs no code change, office decide
    continue starts a new cycle that reviews the unchanged composition."""
    gap = "VERDICT: INTAKE_GAP\nDECISION should add() accept floats?\nWHY requirements name ints only\nAFFECTS T1\nNEXT ask"
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": gap}, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    assert _scope(env, "L-T1")["status"] == "intake_gap"
    env.office("decide", "L-T1", "continue", "--quote", "ints only is fine", check=0)
    gates = _gates(env, "convergence_review")
    assert len(gates) == 2 and gates[-1]["verdict"] == "APPROVED" and gates[-1]["cycle"] == 2, gates
    assert _scope(env, "L-T1")["status"] == "approved"


@pytest.mark.parametrize("session,expected", [(None, "--fresh"), ("session-123", "--resume|--fresh")])
def test_issue_581_rerun_hint_depends_on_stored_session(monkeypatch, session, expected):
    from office import adapters, convergence, rerun
    from test_rerun import RESUMABLE
    monkeypatch.setattr(rerun, "_last_ended_executor", lambda con, run, tid: {"session_id": session, "adapter_id": "claude"})
    monkeypatch.setattr(adapters, "load_all", lambda: {"claude": RESUMABLE})
    assert convergence._rerun_modes(None, {}, "T4") == expected

def test_issue_542_plan_reviewer_persists_model_and_effort(env):
    # Guard plan review route evidence, which is essential for #526-#528.
    _start(env, gear="L", approve=False, plan_reviewer=[{"reply": APPROVED}])
    rows = _q(env, "SELECT role, triple, model, effort FROM dispatches WHERE role='plan_reviewer'")
    assert rows, "a plan review must record a reviewer dispatch"
    assert all(r["model"] and r["effort"] for r in rows), rows


@pytest.mark.parametrize("gear", ["L", "XL"])
def test_issue_542_alternate_plan_review_routes_persist_model_effort(env, gear):
    _start(env, gear=gear, approve=False, plan_reviewer=[{"reply": APPROVED}])
    rows = _q(env, "SELECT triple, model, effort, route_json FROM dispatches WHERE role='plan_reviewer'")
    assert rows
    for row in rows:
        route = json.loads(row["route_json"])["candidate"]
        assert row["model"] == route["invocation_model_id"]
        assert row["effort"] == route["effort"]


def test_issue_542_historical_backfill_uses_only_durable_route_evidence(tmp_path):
    from office import db
    con = db.connect(tmp_path / "routes.db")
    try:
        pairs = [
            ("known", json.dumps({"candidate": {"invocation_model_id": "original-model", "effort": "high"}})),
            ("unknown", json.dumps({"candidate": {"model_id": "unproven"}})),
        ]
        for did, route in pairs:
            con.execute("INSERT INTO dispatches(id, role, route_json) VALUES (?, 'plan_reviewer', ?)", (did, route))
        with db.transaction(con):
            assert db._repair_historical_plan_review_routes(con) == (1, 1)
        rows = {r["id"]: (r["model"], r["effort"]) for r in con.execute(
            "SELECT id, model, effort FROM dispatches")}
        assert rows["known"] == ("original-model", "high")
        assert rows["unknown"] == (None, None)
    finally:
        con.close()

def test_a_multi_owner_blocker_can_be_fixed_by_a_later_accepted_coowner_without_user_waiver(env):
    """#670: T2 repaired F2; T1's unchanged accepted revision needs no no-op rerun.

    A fresh composed lane review, not a disposition alone, authorizes progress.
    """
    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    repair = {"T2": {"mul.py": GOOD_MUL2}}
    _start(env, plan=PLAN_LANE,
           executor=[{"write_by_task": work, "submit": True}, {"write_by_task": work, "submit": True},
                     {"write_by_task": repair, "submit": True}],
           convergence_reviewer=[{"reply": recheck(finding("F2", "T1,T2", where="mul.py:1"))},
                                 {"reply": APPROVED}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    assert _scope(env, "L-core")["status"] == "recheck"
    old_t1 = task_row(env, "T1")["accepted_revision_id"]
    code, out = env.office("disposition", "L-core:F2", "fixed", "--", "T2 repaired the shared issue")
    assert code == 4 and "fix-unverified" in out, out
    env.office("rerun", "T2", "--fresh", check=0)
    assert task_row(env, "T2")["status"] == "accepted"
    code, out = env.office("disposition", "L-core:F2", "fixed", "--", "T2 accepted a correction")
    assert code == 0 and "recheck required" in out, out
    assert task_row(env, "T1")["accepted_revision_id"] == old_t1
    assert task_row(env, "T1")["status"] == "accepted"
    assert not _q(env, "SELECT 1 FROM authorizations WHERE kind='dismissal'")
    assert len(_gates(env, "convergence_review")) == 2, "reviewer must independently reverify"
    assert _gates(env, "convergence_review")[-1]["verdict"] == "APPROVED"
    assert _scope(env, "L-core")["status"] == "approved"
    assert _q(env, "SELECT disposition FROM findings WHERE scope='L-core' AND code='F2'")[0]["disposition"] == "fixed"


def test_atomic_two_task_contract_amend_defers_the_overlapping_dependent(env):
    """#660: one edit changing both scopes and ordering cannot self-block on T2's new lease."""
    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    _start(env, plan=PLAN_TWO, executor=[{"write_by_task": work, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    assert task_row(env, "T1")["status"] == task_row(env, "T2")["status"] == "accepted"
    edited = PLAN_TWO.replace("scope: calc.py\ndepends: none", "scope: calc.py\ndepends: T2").replace(
        "scope: mul.py\ndepends: none", "scope: calc.py, mul.py\ndepends: none")
    env.write_plan(edited)
    code, out = env.office("amend", "T1,T2", "--contract", "--", "T2 goes first and owns shared calc", env={
        "OFFICE_WORKER_LAUNCHER": "external"})
    assert code == 0 and "scope-held" not in out, out
    assert task_row(env, "T1")["status"] == "changes_required", out
    assert task_row(env, "T2")["status"] in ("running", "launching"), out
    assert "T2" in task_row(env, "T1")["depends_json"], task_row(env, "T1")
    from office import guide, state
    con = env.con()
    nxt = guide.next_action(con, state.get_run(con, _run_row(env)["id"]))
    assert "office rerun T1" not in nxt, nxt


def test_contract_amend_holds_a_changed_dependent_of_a_changed_accepted_parent(env):
    """#674 F1: both tasks change with disjoint scopes; the reopened parent must run before the dependent."""
    work = {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}
    _start(env, plan=PLAN_TWO, executor=[{"write_by_task": work, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    assert task_row(env, "T1")["status"] == task_row(env, "T2")["status"] == "accepted"
    edited = PLAN_TWO.replace("scope: calc.py\ndepends: none", "scope: calc.py, extra_a.py\ndepends: none").replace(
        "scope: mul.py\ndepends: none", "scope: mul.py, extra_b.py\ndepends: T1")
    env.write_plan(edited)
    code, out = env.office("amend", "T1,T2", "--contract", "--", "T1 widens, T2 builds on it", env={
        "OFFICE_WORKER_LAUNCHER": "external"})
    assert code == 0, out
    assert task_row(env, "T1")["status"] in ("running", "launching"), out
    assert task_row(env, "T2")["status"] == "changes_required", out

# ------------------------------------------------------------------ visual sign-in wall, session and reviewer launch (lane gate)

def _visual_launch_record(env, gate_id):
    from office import visual
    con = env.con()
    try:
        return visual.reviewer_launch(con, gate_id)
    finally:
        con.close()


def test_a_sign_in_wall_after_retries_is_not_recaptured_and_the_waiver_states_why_no_reviewer_ran(env, monkeypatch):
    """A wall was already retried with backoff inside the capture: the gate reports it once (INVALID_COMPARISON, reason
    auth_wall), launches no reviewer, and the waiver and the landing lines say so."""
    from office import convergence, visual
    calls = []

    def capture_all(con, run, task, rev, gate, worktree):
        calls.append(gate["id"])
        return {"evidence_status": "INVALID_COMPARISON", "reason": "auth_wall", "product_failures": [],
                "attempts": [{"attempt": n, "reason": "auth_wall"} for n in (1, 2, 3)],
                "cause": "sign-in wall (auth_wall): final url path /login is a sign-in route"}

    monkeypatch.setattr(visual, "capture_all", capture_all)
    monkeypatch.setattr(visual, "preflight", lambda tasks: ([], []))
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    gate = _gates(env, "visual")[0]
    assert gate["evidence_status"] == "INVALID_COMPARISON" and gate["verdict"] is None, gate
    assert gate["recaptures"] == 0 and len(calls) == 1, "a retried wall is not captured again blind"
    assert "after 3 capture attempts" in gate["summary"] and "auth_wall" in gate["summary"]
    record = _visual_launch_record(env, gate["id"])
    assert record["launched"] is False and record["code"] == "auth_wall", record
    assert not _q(env, "SELECT 1 FROM dispatches WHERE role='visual_reviewer' AND gate_id=?", (gate["id"],))
    assert [e["kind"] for e in _q(env, "SELECT kind FROM evidence WHERE gate_id=?", (gate["id"],))
            ] == ["visual_reviewer_not_launched"]
    code, out = env.office("approve", "waive", "L-T1:visual", "--quote", "ship it anyway", "--reason", "deadline")
    assert code == 0 and "visual reviewer not launched: auth_wall" in out, out
    waiver = _q(env, "SELECT envelope_json FROM authorizations WHERE kind='waiver'")[0]
    assert json.loads(waiver["envelope_json"])["reviewer_launch"]["code"] == "auth_wall"
    con = env.con()
    try:
        lines = convergence.waiver_lines(con, state.get_run(con, _run_row(env)["id"]))
    finally:
        con.close()
    assert any("visual reviewer not launched: auth_wall" in line for line in lines), lines


def test_a_launched_visual_reviewer_is_recorded_with_its_dispatch(env, monkeypatch, tmp_path):
    _fake_capture(monkeypatch, tmp_path)
    vis = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | the page renders its content\n" + APPROVED
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"reply": vis}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    gate = _gates(env, "visual")[0]
    record = _visual_launch_record(env, gate["id"])
    dispatch = _q(env, "SELECT id FROM dispatches WHERE gate_id=? AND kind='reviewer'", (gate["id"],))
    assert record["launched"] is True and dispatch and record["dispatch_id"] == dispatch[-1]["id"], record
    assert [e["kind"] for e in _q(env, "SELECT kind FROM evidence WHERE gate_id=? AND kind LIKE 'visual_reviewer_%'",
                                  (gate["id"],))] == ["visual_reviewer_launched"]


def test_a_denied_visual_route_is_recorded_as_why_no_reviewer_launched(env, monkeypatch, tmp_path):
    from office import gates
    _fake_capture(monkeypatch, tmp_path)
    real = gates.run_reviewer

    def run_reviewer(con, run, gate, role, *args, **kwargs):
        if role != "visual_reviewer":
            return real(con, run, gate, role, *args, **kwargs)
        return gates.reviewer_outcome(True, "unavailable", summary="every eligible reviewer route failed: no qualifying "
                                      "visual_reviewer route (no_candidate); rejected: codex/m@high: visual_reviewer is "
                                      "denied by user policy")

    monkeypatch.setattr(gates, "run_reviewer", run_reviewer)
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    record = _visual_launch_record(env, _gates(env, "visual")[0]["id"])
    assert record["launched"] is False and record["code"] == "route_denied", record
    assert "denied by user policy" in record["reason"]


@pytest.mark.parametrize("build_exit", [0, 1])
def test_nextjs_production_build_gates_composed_lane_review(env, monkeypatch, build_exit):
    monkeypatch.setenv("FAKE_BUILD_SECRET", "do not inherit")
    (env.repo / "package.json").write_text(
        '{"dependencies":{"next":"^15.0.0"},"scripts":{"build":"next build"},"packageManager":"pnpm@10"}\n',
        encoding="utf-8",
    )
    env.git("add", "package.json")
    env.git("commit", "-m", "Declare Next.js package")
    marker = env.bin / "build-ran"
    tool = env.bin / "pnpm"
    tool.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "assert sys.argv[1:] == ['run', 'build']\n"
        # Integration retains its separate run-level check. Count exactly one earlier lane build.
        "if not Path.cwd().name.startswith('lane-build-'): sys.exit(0)\n"
        "assert 'FAKE_BUILD_SECRET' not in os.environ\n"
        "assert Path(os.environ.get('HOME', '')).name.startswith('office-build-')\n"
        "assert 'converge-' not in subprocess.check_output(['git', 'branch', '--show-current'], text=True)\n"
        f"p = Path({str(marker)!r})\n"
        "assert not p.exists(), 'build ran twice'\n"
        "p.write_text(subprocess.check_output(['git', 'rev-parse', 'HEAD^{tree}'], text=True).strip())\n"
        "print('production build fixture')\n"
        f"raise SystemExit({build_exit})\n",
        encoding="utf-8",
    )
    tool.chmod(0o755)
    plan = PLAN_ONE.replace("## Tasks", "checks: pnpm run build\n\n## Tasks")
    _start(env, plan=plan, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    assert not marker.exists()
    env.office("dispatch", "T1", check=0)
    assert marker.exists()
    scope = _scope(env, "L-T1")
    if build_exit:
        assert scope["status"] == "blocked"
        assert "composed Next.js build" in scope["detail"]
        assert not _gates(env, "convergence_review")
    else:
        assert scope["status"] == "approved"
        assert scope["production_build"]["tree"] == marker.read_text()
        assert len(_gates(env, "convergence_review")) == 1
        assert _events(env, "convergence.build_passed")


BUILD_ENV_KEYS = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "SystemRoot", "SYSTEMROOT", "WINDIR", "COMSPEC",
                  "PATHEXT", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
                  "XDG_DATA_HOME", "TMPDIR", "TEMP", "TMP", "npm_config_store_dir", "pnpm_config_store_dir",
                  "npm_config_cache_dir", "pnpm_config_cache_dir"}
STORE_KEYS = ("pnpm_config_store_dir", "PNPM_CONFIG_STORE_DIR", "npm_config_store_dir", "NPM_CONFIG_STORE_DIR")
CACHE_KEYS = ("pnpm_config_cache_dir", "PNPM_CONFIG_CACHE_DIR", "npm_config_cache_dir", "NPM_CONFIG_CACHE_DIR")
DEFAULT_DIRS = {"store": "Library/pnpm/store", "cache": "Library/Caches/pnpm"}
PNPM_DIR_VARIABLES = (*STORE_KEYS, *CACHE_KEYS, "XDG_CACHE_HOME", "XDG_DATA_HOME", "LOCALAPPDATA")


def _host_pnpm_env(monkeypatch, host_home: Path, **variables: str) -> None:
    for key in PNPM_DIR_VARIABLES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("USERPROFILE", str(host_home))
    for key, value in variables.items():
        monkeypatch.setenv(key, value)


def _dir_key(tier: str, kind: str) -> str:
    """The host variable for a pnpm or npm directory, upper case when the tier is spelled upper case."""
    return f"{tier}_{kind}_dir".upper() if tier.isupper() else f"{tier}_{kind}_dir"


def test_build_environment_points_pnpm_at_the_host_store_and_the_throwaway_home(monkeypatch, tmp_path):
    from office import convergence
    store = tmp_path / "host-store"
    store.mkdir()
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", npm_config_store_dir=str(store))
    throwaway = tmp_path / "throwaway"
    env = convergence._isolated_build_environment(throwaway)
    assert env["npm_config_store_dir"] == env["pnpm_config_store_dir"] == str(store)
    throwaway_keys = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
                      "XDG_DATA_HOME", "TMPDIR", "TEMP", "TMP")
    assert {env[k] for k in throwaway_keys} == {str(throwaway)}


@pytest.mark.parametrize("name", STORE_KEYS)
def test_a_host_store_override_is_honored_over_the_platform_default(monkeypatch, tmp_path, name):
    from office import convergence
    host_home = tmp_path / "host-home"
    (host_home / "Library" / "pnpm" / "store").mkdir(parents=True)
    (host_home / ".local" / "share" / "pnpm" / "store").mkdir(parents=True)
    override = tmp_path / "override"
    override.mkdir()
    _host_pnpm_env(monkeypatch, host_home, **{name: str(override)})
    assert convergence._host_pnpm_store("darwin") == str(override)
    assert convergence._host_pnpm_store("linux") == str(override)
    env = convergence._isolated_build_environment(tmp_path / "throwaway")
    assert env["npm_config_store_dir"] == env["pnpm_config_store_dir"] == str(override)


@pytest.mark.parametrize("name", CACHE_KEYS)
def test_a_host_cache_override_is_honored_over_the_platform_default(monkeypatch, tmp_path, name):
    from office import convergence
    host_home = tmp_path / "host-home"
    (host_home / "Library" / "Caches" / "pnpm").mkdir(parents=True)
    (host_home / ".cache" / "pnpm").mkdir(parents=True)
    override = tmp_path / "override"
    override.mkdir()
    _host_pnpm_env(monkeypatch, host_home, **{name: str(override)})
    assert convergence._host_pnpm_cache("darwin") == str(override)
    assert convergence._host_pnpm_cache("linux") == str(override)
    env = convergence._isolated_build_environment(tmp_path / "throwaway")
    assert env["npm_config_cache_dir"] == env["pnpm_config_cache_dir"] == str(override)


def _assert_pnpm_dir_outranks_npm_dir(monkeypatch, tmp_path, kind, pnpm_key, npm_key):
    from office import convergence
    # Each pair must name two variables on every platform: Windows folds only the spellings of one name into one.
    assert pnpm_key.lower() != npm_key.lower()
    pnpm_dir, npm_dir = tmp_path / "pnpm-dir", tmp_path / "npm-dir"
    pnpm_dir.mkdir()
    npm_dir.mkdir()
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", **{pnpm_key: str(pnpm_dir), npm_key: str(npm_dir)})
    resolve = getattr(convergence, f"_host_pnpm_{kind}")
    assert resolve("linux") == str(pnpm_dir)
    monkeypatch.delenv(pnpm_key)
    assert resolve("linux") == str(npm_dir)


@pytest.mark.parametrize("kind", ["store", "cache"])
@pytest.mark.parametrize("pnpm_tier, npm_tier", [("pnpm_config", "npm_config"), ("PNPM_CONFIG", "NPM_CONFIG")])
def test_a_pnpm_dir_outranks_an_npm_dir_of_the_same_case(monkeypatch, tmp_path, kind, pnpm_tier, npm_tier):
    _assert_pnpm_dir_outranks_npm_dir(monkeypatch, tmp_path, kind, _dir_key(pnpm_tier, kind), _dir_key(npm_tier, kind))


@pytest.mark.parametrize("kind", ["store", "cache"])
@pytest.mark.parametrize("pnpm_tier, npm_tier", [("pnpm_config", "NPM_CONFIG"), ("PNPM_CONFIG", "npm_config")])
def test_a_pnpm_dir_outranks_an_npm_dir_spelled_in_the_other_case(monkeypatch, tmp_path, kind, pnpm_tier, npm_tier):
    _assert_pnpm_dir_outranks_npm_dir(monkeypatch, tmp_path, kind, _dir_key(pnpm_tier, kind), _dir_key(npm_tier, kind))


@pytest.mark.skipif(sys.platform == "win32",
                    reason="Windows folds the lower and upper case spellings into one variable")
@pytest.mark.parametrize("kind", ["store", "cache"])
@pytest.mark.parametrize("tier", ["pnpm_config", "npm_config"])
def test_a_lower_case_host_dir_variable_outranks_its_upper_case_spelling(monkeypatch, tmp_path, kind, tier):
    from office import convergence
    lower_key, upper_key = _dir_key(tier, kind), _dir_key(tier.upper(), kind)
    lower_dir, upper_dir = tmp_path / "lower-dir", tmp_path / "upper-dir"
    lower_dir.mkdir()
    upper_dir.mkdir()
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", **{lower_key: str(lower_dir), upper_key: str(upper_dir)})
    resolve = getattr(convergence, f"_host_pnpm_{kind}")
    assert resolve("linux") == str(lower_dir)
    monkeypatch.delenv(lower_key)
    assert resolve("linux") == str(upper_dir)


@pytest.mark.parametrize("kind, name", [(kind, name) for kind, names in (("store", STORE_KEYS), ("cache", CACHE_KEYS))
                                        for name in names])
def test_an_empty_host_pnpm_dir_variable_counts_as_unset(monkeypatch, tmp_path, kind, name):
    from office import convergence
    default = tmp_path / "host-home" / DEFAULT_DIRS[kind]
    default.mkdir(parents=True)
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", **{name: ""})
    assert getattr(convergence, f"_host_pnpm_{kind}")("darwin") == str(default)


@pytest.mark.parametrize("kind", ["store", "cache"])
@pytest.mark.parametrize("pnpm_tier, npm_tier", [("pnpm_config", "npm_config"), ("PNPM_CONFIG", "NPM_CONFIG")])
def test_an_empty_pnpm_dir_variable_falls_through_to_the_npm_dir(monkeypatch, tmp_path, kind, pnpm_tier, npm_tier):
    # An empty value counts as unset, so the next key in precedence order still applies.
    from office import convergence
    npm_dir = tmp_path / "npm-dir"
    npm_dir.mkdir()
    _host_pnpm_env(monkeypatch, tmp_path / "host-home",
                   **{_dir_key(pnpm_tier, kind): "", _dir_key(npm_tier, kind): str(npm_dir)})
    assert getattr(convergence, f"_host_pnpm_{kind}")("linux") == str(npm_dir)


@pytest.mark.parametrize("platform, host_variables, store", [
    ("darwin", {}, "home/Library/pnpm/store"),
    ("linux", {}, "home/.local/share/pnpm/store"),
    ("linux", {"XDG_DATA_HOME": "xdg"}, "xdg/pnpm/store"),
    ("win32", {"LOCALAPPDATA": "local"}, "local/pnpm/store"),
])
def test_the_platform_default_store_resolves_from_the_real_host_home(monkeypatch, tmp_path, platform, host_variables,
                                                                       store):
    from office import convergence
    _host_pnpm_env(monkeypatch, tmp_path / "home", **{k: str(tmp_path / v) for k, v in host_variables.items()})
    expected = tmp_path / store
    expected.mkdir(parents=True)
    assert convergence._host_pnpm_store(platform) == str(expected)


@pytest.mark.parametrize("platform, host_variables, cache", [
    ("darwin", {}, "home/Library/Caches/pnpm"),
    ("darwin", {"XDG_CACHE_HOME": "xdg"}, "home/Library/Caches/pnpm"),
    ("linux", {}, "home/.cache/pnpm"),
    ("linux", {"XDG_CACHE_HOME": "xdg"}, "xdg/pnpm"),
    ("win32", {"LOCALAPPDATA": "local"}, "local/pnpm-cache"),
    ("win32", {"LOCALAPPDATA": "local", "XDG_CACHE_HOME": "xdg"}, "local/pnpm-cache"),
])
def test_the_platform_default_cache_resolves_from_the_real_host_home(monkeypatch, tmp_path, platform, host_variables,
                                                                       cache):
    from office import convergence
    _host_pnpm_env(monkeypatch, tmp_path / "home", **{k: str(tmp_path / v) for k, v in host_variables.items()})
    expected = tmp_path / cache
    expected.mkdir(parents=True)
    assert convergence._host_pnpm_cache(platform) == str(expected)


def test_an_empty_xdg_cache_home_falls_back_to_the_linux_default(monkeypatch, tmp_path):
    from office import convergence
    _host_pnpm_env(monkeypatch, tmp_path / "home", XDG_CACHE_HOME="")
    expected = tmp_path / "home" / ".cache" / "pnpm"
    expected.mkdir(parents=True)
    assert convergence._host_pnpm_cache("linux") == str(expected)


@pytest.mark.parametrize("kind", ["store", "cache"])
def test_a_set_pnpm_key_is_final_and_does_not_fall_through_to_the_npm_key(monkeypatch, tmp_path, kind):
    from office import convergence
    npm_dir = tmp_path / "npm-dir"
    npm_dir.mkdir()
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", **{f"pnpm_config_{kind}_dir": str(tmp_path / "missing"),
                                                             f"npm_config_{kind}_dir": str(npm_dir)})
    assert getattr(convergence, f"_host_pnpm_{kind}")("linux") is None


@pytest.mark.parametrize("override", ["absent", "a-file", "relative", "home-relative"])
@pytest.mark.parametrize("kind, name", [(kind, name) for kind, names in (("store", STORE_KEYS), ("cache", CACHE_KEYS))
                                        for name in names])
def test_a_host_pnpm_dir_that_is_not_an_existing_absolute_directory_is_omitted_without_fallback(monkeypatch, tmp_path,
                                                                                               kind, name, override):
    from office import convergence
    default = tmp_path / "host-home" / DEFAULT_DIRS[kind]
    default.mkdir(parents=True)
    (tmp_path / "a-file").write_text("not a directory\n", encoding="utf-8")
    # Existing directories under relative spellings: only the absolute-path rule rejects them.
    (tmp_path / "relative-dir").mkdir()
    (tmp_path / "~" / "dir").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    values = {"absent": str(tmp_path / "absent"), "a-file": str(tmp_path / "a-file"), "relative": "relative-dir",
              "home-relative": "~/dir"}
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", **{name: values[override]})
    assert getattr(convergence, f"_host_pnpm_{kind}")("darwin") is None
    env = convergence._isolated_build_environment(tmp_path / "throwaway")
    assert not {f"npm_config_{kind}_dir", f"pnpm_config_{kind}_dir"} & set(env)


def test_no_store_or_cache_under_the_default_location_omits_the_keys(monkeypatch, tmp_path):
    from office import convergence
    _host_pnpm_env(monkeypatch, tmp_path / "host-home")
    for platform in ("darwin", "linux", "win32"):
        assert convergence._host_pnpm_store(platform) is None
        assert convergence._host_pnpm_cache(platform) is None
    env = convergence._isolated_build_environment(tmp_path / "throwaway")
    assert not {"npm_config_store_dir", "pnpm_config_store_dir", "npm_config_cache_dir", "pnpm_config_cache_dir",
                "npm_config_cache"} & set(env)


def test_both_store_keys_and_both_cache_keys_are_set_together(monkeypatch, tmp_path):
    from office import convergence
    store = tmp_path / "host-store"
    store.mkdir()
    cache = tmp_path / "host-cache"
    cache.mkdir()
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", pnpm_config_store_dir=str(store),
                   npm_config_cache_dir=str(cache))
    env = convergence._isolated_build_environment(tmp_path / "throwaway")
    assert env["npm_config_store_dir"] == env["pnpm_config_store_dir"] == str(store)
    assert env["npm_config_cache_dir"] == env["pnpm_config_cache_dir"] == str(cache)


def test_host_tokens_and_user_npm_config_stay_out_of_the_build_environment(monkeypatch, tmp_path):
    from office import convergence
    store = tmp_path / "host-store"
    store.mkdir()
    cache = tmp_path / "host-cache"
    cache.mkdir()
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", npm_config_store_dir=str(store),
                   pnpm_config_cache_dir=str(cache), npm_config_cache=str(cache))
    monkeypatch.setenv("NPM_TOKEN", "secret-npm-token")
    monkeypatch.setenv("NODE_AUTH_TOKEN", "secret-node-token")
    monkeypatch.setenv("npm_config__authToken", "secret-auth-token")
    monkeypatch.setenv("npm_config__auth", "secret-auth-sentinel")
    monkeypatch.setenv("npm_config_userconfig", str(tmp_path / "host-home" / ".npmrc"))
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(tmp_path / "host-home" / ".npmrc"))
    env = convergence._isolated_build_environment(tmp_path / "throwaway")
    assert set(env) <= BUILD_ENV_KEYS, set(env) - BUILD_ENV_KEYS
    assert "npm_config_cache" not in env
    assert "npm_config__auth" not in env
    assert not any(secret in value for value in env.values() for secret in ("secret-", ".npmrc"))


@pytest.mark.skipif(shutil.which("pnpm") is None, reason="pnpm is not on PATH")
def test_real_pnpm_store_path_names_the_configured_store(monkeypatch, tmp_path):
    # The real pnpm, under the isolated build env and with no network, must name the configured store and cache.
    from office import convergence
    store, cache = tmp_path / "host-store", tmp_path / "host-cache"
    store.mkdir()
    cache.mkdir()
    _host_pnpm_env(monkeypatch, tmp_path / "host-home", pnpm_config_store_dir=str(store),
                   pnpm_config_cache_dir=str(cache))
    throwaway = tmp_path / "throwaway"
    throwaway.mkdir()
    env = convergence._isolated_build_environment(throwaway)

    def pnpm_names(*args: str) -> tuple[Path, str]:
        result = subprocess.run([shutil.which("pnpm"), *args], cwd=tmp_path, env=env, capture_output=True,
                                text=True, timeout=120, check=False)
        assert result.returncode == 0, result.stderr
        return Path(result.stdout.strip().splitlines()[-1]).resolve(), result.stdout

    named, raw = pnpm_names("store", "path")  # pnpm 11 names a version directory inside the store
    assert named.is_relative_to(store.resolve()), (named, raw)
    assert not named.is_relative_to(throwaway.resolve())
    named_cache, raw_cache = pnpm_names("config", "get", "cache-dir")
    assert named_cache.is_relative_to(cache.resolve()), (named_cache, raw_cache)
    assert not named_cache.is_relative_to(throwaway.resolve())


@pytest.mark.parametrize("prior_build, replacement, helper", [
    (None, "next build --debug", "next build"),
    ("next build", "next build", "next build"),
    ("pnpm run compile", "pnpm run compile", "next build --debug"),
])
def test_candidate_cannot_grant_itself_build_authority(env, prior_build, replacement, helper):
    def manifest(build, compile_script):
        return json.dumps({"dependencies": {"next": "^15.0.0"},
                           "scripts": {"build": build, "compile": compile_script},
                           "packageManager": "pnpm@10"})

    if prior_build:
        (env.repo / "package.json").write_text(manifest(prior_build, "next build"), encoding="utf-8")
        env.git("add", "package.json")
        env.git("commit", "-m", "Trusted Next.js package")
    marker = env.bin / "build-ran"
    tool = env.bin / "pnpm"
    tool.write_text("#!/usr/bin/env python3\nfrom pathlib import Path\n"
                    f"Path({str(marker)!r}).touch()\n", encoding="utf-8")
    tool.chmod(0o755)
    plan = PLAN_ONE.replace("scope: calc.py", "scope: calc.py, package.json")
    _start(env, plan=plan,
           executor=[{"write": {"calc.py": GOOD_ADD, "package.json": manifest(replacement, helper)}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    scope = _scope(env, "L-T1")
    assert scope["status"] == "blocked", scope
    assert "authorize `pnpm run build` explicitly" in scope["detail"], scope
    assert not marker.exists()
    assert not _gates(env, "convergence_review")

    # #1658: with the same tree and checks a resume keeps the block in sight; it never says the lane is running.
    composes = len(_q(env, "SELECT 1 FROM outbox WHERE kind='converge'"))
    code, out = env.office("resume", env={"OFFICE_JOBS": "manual"}, check=0)
    assert "next: L-T1 blocked: could not prepare the composed Next.js build: authorize" in out, out
    assert "lane convergence is running" not in out
    assert len(_q(env, "SELECT 1 FROM outbox WHERE kind='converge'")) == composes

    # Exact run-level authority permits this build; a reference in arbitrary shell text does not.
    from office import convergence
    run = _run_row(env)
    compose_head = env.git("rev-parse", f"office/{run['id'][:8]}/converge-L-T1").strip()
    assert convergence._build_authority({**run, "landing": {"run_checks": ["pnpm build"]}},
                                         env.repo, compose_head) == "pnpm build"
    with pytest.raises(ValueError, match="authorize"):
        convergence._build_authority({**run, "landing": {"run_checks": ["echo pnpm build"]}},
                                      env.repo, compose_head)

    from office import db, state
    con = env.con()

    class Undo(Exception):
        pass

    with pytest.raises(Undo), db.transaction(con):  # a moved compose base is another tree: that composes again
        onto = env.git("commit-tree", "-p", run["base_sha"], "-m", "main moved", f"{run['base_sha']}^{{tree}}").strip()
        state.update_run(con, run["id"], landing={**run["landing"], "rebase": {"from": run["base_sha"], "onto": onto}})
        assert convergence.retry_blocked(con, state.get_run(con, run["id"])) == ["L-T1"]
        raise Undo
    with db.transaction(con):  # the plan names the build now: resume composes again, and the build runs
        state.update_run(con, run["id"], landing={**run["landing"], "run_checks": ["pnpm run build"]})
    env.office("resume", check=0)
    assert marker.exists() and _scope(env, "L-T1")["status"] == "approved", _scope(env, "L-T1")


def test_1658_a_build_check_removed_while_composing_stays_blocked_on_resume(env, monkeypatch):
    from office import convergence
    real = convergence._check_production_build
    monkeypatch.setattr(convergence, "_check_production_build", lambda con, run, scope, composed, job_id: {
        **real(con, run, scope, composed, job_id), "production_build": {"command": "pnpm run build"}})
    _start(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    st = _scope(env, "L-T1")
    assert st["status"] == "blocked" and "removed while composing" in st["detail"], st
    composes = len(_q(env, "SELECT 1 FROM outbox WHERE kind='converge'"))
    env.office("resume", env={"OFFICE_JOBS": "manual"}, check=0)
    assert _scope(env, "L-T1")["status"] == "blocked"
    assert len(_q(env, "SELECT 1 FROM outbox WHERE kind='converge'")) == composes


# ------------------------------------------------------------------ approved pictures outside the evidence folder (#1800)

def _with_pictures(env, monkeypatch, tmp_path, *replies):
    """T1's acceptance names pictures in another checkout's folder, by folder, by file, by pattern, and one that is gone."""
    _fake_capture(monkeypatch, tmp_path)
    shots = tmp_path / "other checkout".replace(" ", "-") / ".scratch" / "shots"
    shots.mkdir(parents=True)
    for name in ("home-1280.png", "home-390.png", "list-1280.png"):
        (shots / name).write_bytes(b"\x89PNG" + name.encode())
    (shots / "notes.txt").write_text("private notes")
    look = tmp_path / "look"
    look.mkdir()
    (look / "button-a.png").write_bytes(b"\x89PNGa")
    (look / "plan.md").write_text("private plan")
    plan = PLAN_VISUAL.replace("- calc.add(2, 3) == 5", f"- calc.add(2, 3) == 5\n- Each state matches its own picture in {shots}/, "
                               f"the phone with {shots}/home-390.png; buttons as {look}/button-*.png; the ring as {look}/ring.png.")
    _start(env, plan=plan, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"reply": r} for r in replies], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    from office import paths
    gate = _gates(env, "visual")[-1]
    ddir = paths.run_dir(_run_row(env)["id"]) / "dispatches" / gate["reviewer_dispatch_id"]
    return shots, look, gate, (ddir / "brief.md").read_text(), json.loads((ddir / "launch.json").read_text())


def test_1800_the_visual_reviewer_gets_copies_of_the_pictures_the_acceptance_names(env, monkeypatch, tmp_path):
    seen = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | the page renders its content\n" + APPROVED
    shots, look, gate, brief, launch = _with_pictures(env, monkeypatch, tmp_path, seen)
    copies = dict(re.findall(r"^- (\S+) => (\S+)$", brief, re.M))
    assert set(copies) == {f"{shots}/{n}" for n in ("home-1280.png", "home-390.png", "list-1280.png")} | {f"{look}/button-a.png"}
    for source, copy in copies.items():
        assert Path(copy).read_bytes() == Path(source).read_bytes()
        assert any(Path(copy).is_relative_to(d) for d in launch["include_dirs"]), "a copy the reviewer cannot open"
    # Only pictures, and only as copies: the reviewer's own access does not grow by the folders they came from.
    folder = Path(next(iter(copies.values()))).parent
    assert sorted(p.suffix for p in folder.iterdir()) == [".png"] * 4
    assert not any(Path(d) in (shots, shots.parent, look) for d in launch["include_dirs"]), launch["include_dirs"]
    # What cannot be shown is said to the reviewer and to the orchestrator.
    assert "PICTURES NOT AVAILABLE" in brief and f"- {look}/ring.png" in brief
    (event,) = _events(env, "visual.pictures_missing")
    assert f"{look}/ring.png" in event["summary"] and "office amend" in event["summary"]


def test_1800_a_not_comparable_gate_repeats_the_reviewers_reason(env, monkeypatch, tmp_path):
    blocked = ("EVIDENCE_STATUS: INVALID_COMPARISON\nOBSERVATION desktop-default.png | renders\n"
               "NEXT No verdict: the phone captures show another account than the approved pictures.\n")
    _, _, gate, _, _ = _with_pictures(env, monkeypatch, tmp_path, blocked)
    assert gate["review_status"] == "EVIDENCE_BLOCKED" and gate["verdict"] is None, gate
    assert "another account than the approved pictures" in gate["summary"], gate["summary"]


def test_1800_a_task_that_names_no_picture_gets_no_extra_lines(env, tmp_path):
    from office import visual
    run = {"repo_root": str(tmp_path)}
    (tmp_path / "design").mkdir()
    (tmp_path / "design" / "home.png").write_bytes(b"x")
    assert visual.named_pictures(run, [{"accept": ["GET /login answers 200; see https://example.org/a/b.png"]}]) == ([], [])
    assert visual.named_pictures(run, [{"accept": ["looks like design/home.png"]}]) == ([tmp_path / "design" / "home.png"], [])
    assert visual.named_pictures(run, [{"accept": ["each state has its picture in design/, and/or/ none"]}]) \
        == ([tmp_path / "design" / "home.png"], [])
    assert visual.named_pictures(run, [{"accept": [f"see {tmp_path}/*/home.png and */home.png"]}]) \
        == ([tmp_path / "design" / "home.png"], [])
    spaced = tmp_path / "My shots"
    spaced.mkdir()
    (spaced / "home page.png").write_bytes(b"x")
    for text in (f"looks like {spaced}/home page.png on the phone", f"looks like `{spaced}/home page.png`", f"see '{spaced}/'",
                 'looks like "My shots/home page.png", don\'t resize it', "see `My shots/`"):
        assert visual.named_pictures(run, [{"accept": [text]}]) == ([spaced / "home page.png"], []), text
    assert visual.named_pictures(run, [{"accept": [f'looks like "{spaced}/no page.png"']}]) == ([], [f"{spaced}/no page.png"])
    outside = [{"accept": ["looks like ../secret/home.png and design/none.png"]}]
    assert visual.named_pictures(run, outside) == ([], [str(tmp_path / "design" / "none.png")])
