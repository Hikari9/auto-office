"""#1438: an orchestrator whose model and effort are accepted planners plans every revision and amendment inline.

Run 854bfb2c started on 3.34.1 with `--planner dedicated --quote` and no `--orchestrator`, so intake checked nothing,
froze a dedicated planner, and every later contract amendment queued a separate planner pane although the
orchestrator (claude/claude-opus-5-5@medium) is an accepted planner. Revisions now re-check eligibility.
"""
from __future__ import annotations

import json

import pytest

from conftest import PLAN_TWO, start_inline
from office import amend, dispatch, guide, planner_eligibility, plans, state
from office.state import Usage

MANUAL = {"OFFICE_JOBS": "manual"}
ELIGIBLE = "claude/claude-opus-5-5@medium"
INELIGIBLE = "claude/claude-opus-5-5@low"


def _dedicated_run(env):
    """A dedicated-planner run with an approved-shape plan p1, started without declaring the orchestrator."""
    env.trust()
    env.script(planner=[{"plan": PLAN_TWO, "submit": True}], plan_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("start", "fixture goal", "--gear", "L", "--planner", "dedicated", "--quote", "use a dedicated planner", check=0)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    return con, state.get_run(con, run_id)


def _record(con, run, orchestrator, *, planner="dedicated"):
    """Write the eligibility record intake would have kept for this orchestrator, as a run started with it."""
    record = planner_eligibility.check(state.pinned_config(run), run["gear"], orchestrator)
    gates = {**run["gates"], "planner_eligibility": {**record, "planner": planner, "quote": "use a dedicated planner"}}
    state.update_run(con, run["id"], gates=gates)
    con.commit()
    return state.get_run(con, run["id"])


def _planners(con):
    return con.execute("SELECT COUNT(*) FROM dispatches WHERE role='planner'").fetchone()[0]


def _events(con, run_id, kind):
    return [r[0] for r in con.execute("SELECT summary FROM events WHERE run_id=? AND kind=?", (run_id, kind))]


def test_eligible_orchestrator_amendment_plans_inline_and_dispatches_no_planner(env):
    con, run = _dedicated_run(env)
    run = _record(con, run, ELIGIBLE)
    before = _planners(con)
    code, out = env.office("amend", "T1", "--contract", "--", "Q8 answered: rename and drop Desk", env=MANUAL)
    assert code == 0, out
    assert _planners(con) == before, "an eligible orchestrator never gets a separate planner for a revision"
    assert "no planner dispatched" in out and f".office/plans/{run['id'][:8]}/PLAN.md" in out.split("next:")[-1], out
    fresh = state.get_run(con, run["id"])
    assert fresh["planner_mode"] == "inline"
    assert fresh["gates"]["planner_eligibility"]["planner"] == "inline"
    assert any("accepted planner" in s for s in _events(con, run["id"], "plan.revision_inline"))
    draft = env.repo / ".office" / "plans" / run["id"][:8] / "PLAN.md"
    assert draft.read_text() == state.current_plan(con, run["id"])["body"], "the draft is seeded from the current plan"

    # The orchestrator edits the draft; the amendment records it as the contract revision, still with no planner.
    draft.write_text(PLAN_TWO.replace("scope: calc.py", "scope: calc.py, calc_helpers.py"))
    code, out = env.office("amend", "T1", "--contract", "--", "Q8 answered: rename and drop Desk", env=MANUAL)
    assert code == 0 and "contract" in out, out
    assert _planners(con) == before
    assert state.get_run(con, run["id"])["plan_version"] == run["plan_version"] + 1
    assert con.execute("SELECT created_by FROM plans WHERE run_id=? ORDER BY version DESC LIMIT 1",
                       (run["id"],)).fetchone()[0] == "orchestrator-as-planner"
    assert guide.next_action(con, state.get_run(con, run["id"])).count("have the planner") == 0


def test_run_started_with_the_orchestrator_route_as_its_planner_amends_inline_without_a_planner(env):
    """The recorded planner is the orchestrator's own route (declared at start, listed, planner inline)."""
    env.trust()
    env.script(plan_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    start_inline(env, plan=PLAN_TWO, gear="L", extra=("--orchestrator", ELIGIBLE))
    con = env.con()
    run_id = con.execute("SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    run = state.get_run(con, run_id)
    pe = run["gates"]["planner_eligibility"]
    assert run["planner_mode"] == "inline" and pe["planner"] == "inline"
    assert pe["declared"] is True and pe["listed"] is True and pe["orchestrator"] == ELIGIBLE
    assert _planners(con) == 0
    code, out = env.office("amend", "T1", "--contract", "--", "Q8 answered: rename and drop Desk", env=MANUAL)
    assert code != 0 and "plan-not-edited" in out, out
    assert _planners(con) == 0, "an orchestrator that is the recorded planner never gets a separate planner"
    assert f".office/plans/{run_id[:8]}/PLAN.md" in out.split("next:")[-1], out
    draft = env.repo / ".office" / "plans" / run_id[:8] / "PLAN.md"
    draft.write_text(PLAN_TWO.replace("scope: calc.py", "scope: calc.py, calc_helpers.py"))
    code, out = env.office("amend", "T1", "--contract", "--", "Q8 answered: rename and drop Desk", env=MANUAL)
    assert code == 0 and "contract" in out, out
    assert _planners(con) == 0
    assert state.get_run(con, run_id)["plan_version"] == run["plan_version"] + 1
    fresh = state.get_run(con, run_id)
    assert fresh["planner_mode"] == "inline" and fresh["gates"]["planner_eligibility"]["planner"] == "inline"
    assert "have the planner" not in guide.next_action(con, fresh)
    assert not _events(con, run_id, "plan.revision_inline"), "no dedicated-to-inline handoff: it was inline already"


def test_undeclared_run_takes_the_orchestrator_at_amendment_time(env):
    con, run = _dedicated_run(env)
    assert run["gates"]["planner_eligibility"]["declared"] is False
    before = _planners(con)
    result = amend.amend(con, run, "T1", "answers", contract=True, cwd=env.repo, orchestrator=ELIGIBLE)
    assert _planners(con) == before and "no planner dispatched" in " ".join(result.lines), result
    assert f".office/plans/{run['id'][:8]}/PLAN.md" in result.next
    fresh = state.get_run(con, run["id"])
    pe = fresh["gates"]["planner_eligibility"]
    assert fresh["planner_mode"] == "inline" and pe["declared"] is True and pe["listed"] is True
    assert pe["declared_at"] == "revision" and pe["quote"] == "use a dedicated planner"
    assert _events(con, run["id"], "plan.orchestrator_declared")


def test_cli_amend_orchestrator_option_plans_an_undeclared_dedicated_run_inline(env):
    """L-planner F1: the CLI path, not only amend.amend, takes --orchestrator on a run started without one."""
    con, run = _dedicated_run(env)
    assert run["planner_mode"] == "dedicated" and run["gates"]["planner_eligibility"]["declared"] is False
    before = _planners(con)
    code, out = env.office("amend", "T1", "--contract", "--orchestrator", ELIGIBLE, "--", "Q8 answered: rename",
                           env=MANUAL)
    assert code == 0, out
    assert _planners(con) == before, "an eligible orchestrator declared at the CLI gets no separate planner"
    assert "no planner dispatched" in out and f".office/plans/{run['id'][:8]}/PLAN.md" in out.split("next:")[-1], out
    fresh = state.get_run(con, run["id"])
    pe = fresh["gates"]["planner_eligibility"]
    assert fresh["planner_mode"] == "inline" and pe["declared"] is True and pe["listed"] is True
    assert _events(con, run["id"], "plan.orchestrator_declared")


def test_cli_amend_bad_orchestrator_option_is_a_usage_error_and_changes_nothing(env):
    con, run = _dedicated_run(env)
    before = _planners(con)
    code, out = env.office("amend", "T1", "--contract", "--orchestrator", "not-a-route", "--", "x", env=MANUAL)
    assert code != 0 and "orchestrator" in out, out
    assert _planners(con) == before and state.get_run(con, run["id"])["planner_mode"] == "dedicated"


def test_ineligible_orchestrator_with_intake_consent_keeps_the_dedicated_planner(env):
    con, run = _dedicated_run(env)
    run = _record(con, run, INELIGIBLE)
    assert run["gates"]["planner_eligibility"]["listed"] is False
    before = _planners(con)
    code, out = env.office("amend", "T1", "--contract", "--", "needs a revision", env=MANUAL)
    assert code == 0 and "planner" in out, out
    assert _planners(con) == before + 1, "an unlisted orchestrator with consent still gets the dedicated planner"
    assert state.get_run(con, run["id"])["planner_mode"] == "dedicated"
    assert "no planner is dispatched" not in guide.next_action(con, state.get_run(con, run["id"]))


def test_a_run_pinned_before_the_eligibility_record_keeps_its_pinned_behaviour(env):
    con, run = _dedicated_run(env)
    gates = {k: v for k, v in run["gates"].items() if k != "planner_eligibility"}
    state.update_run(con, run["id"], gates=gates)
    con.commit()
    run = state.get_run(con, run["id"])
    assert planner_eligibility.revision_mode(run) == ("dedicated", None)
    before = _planners(con)
    code, out = env.office("amend", "T1", "--contract", "--", "needs a revision", env=MANUAL)
    assert code == 0, out
    assert _planners(con) == before + 1 and state.get_run(con, run["id"])["planner_mode"] == "dedicated"
    assert planner_eligibility.UNDECLARED_REVISION_NOTICE not in out


def test_undeclared_dedicated_run_still_plans_with_a_notice_that_eligibility_was_not_checked(env):
    con, run = _dedicated_run(env)
    before = _planners(con)
    code, out = env.office("amend", "T1", "--contract", "--", "needs a revision", env=MANUAL)
    assert code == 0 and _planners(con) == before + 1, out
    assert "never declared its orchestrator" in out, out


def test_bad_orchestrator_at_amendment_is_a_usage_error_and_changes_nothing(env):
    con, run = _dedicated_run(env)
    before = _planners(con)
    with pytest.raises(Usage) as err:
        amend.amend(con, run, "T1", "x", contract=True, cwd=env.repo, orchestrator="not-a-route")
    assert err.value.category == "bad-orchestrator"
    assert _planners(con) == before and state.get_run(con, run["id"])["planner_mode"] == "dedicated"


def test_queue_choke_point_refuses_a_planner_for_a_revision_by_an_eligible_orchestrator(env):
    con, run = _dedicated_run(env)
    run = _record(con, run, ELIGIBLE)
    before = _planners(con)
    with pytest.raises(Exception) as err:
        with dispatch.db.transaction(con):
            dispatch.create_planner_task(con, run, contract_request="A9: revise")
    assert getattr(err.value, "category", None) == "planner-eligible", err.value
    assert _planners(con) == before


def test_revision_pending_when_a_planner_ends_goes_to_the_eligible_orchestrator_not_a_follow_up_planner(env, tmp_path,
                                                                                                          monkeypatch):
    con, run = _dedicated_run(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    env.office("amend", "T1", "--contract", "--", "early request", env=MANUAL, check=0)
    did = state.get_task(con, run["id"], "P1")["current_dispatch_id"]
    packet = dispatch.build_packet(con, run, state.get_dispatch(con, did), "planner", {})
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet))
    con.execute("UPDATE dispatches SET packet_path=? WHERE id=?", (str(packet_path), did))
    con.commit()
    # The orchestrator declares itself while that planner is still open: it owns the revision it was briefed with.
    result = amend.amend(con, state.get_run(con, run["id"]), "T2", "late request", contract=True, cwd=env.repo,
                         orchestrator=ELIGIBLE)
    assert state.get_run(con, run["id"])["planner_mode"] == "dedicated", result
    planners_before_finish = _planners(con)
    draft = tmp_path / "PLAN.md"
    draft.write_text(PLAN_TWO.replace("scope: calc.py", "scope: calc.py, calc_helpers.py"))
    plans.submit_plan(con, state.get_run(con, run["id"]), draft, submitter=did, dispatch_id=did)
    dispatch._finish(did, 0, None, "success", 0)
    con2 = env.con()
    assert con2.execute("SELECT COUNT(*) FROM dispatches WHERE role='planner'").fetchone()[0] == planners_before_finish
    fresh = state.get_run(con2, run["id"])
    assert fresh["planner_mode"] == "inline"
    pending = _events(con2, run["id"], "plan.revision_pending_inline")
    assert pending and f".office/plans/{run['id'][:8]}/PLAN.md" in pending[-1], pending
    nxt = guide.next_action(con2, fresh)
    assert "no planner is dispatched" in nxt and f".office/plans/{run['id'][:8]}/PLAN.md" in nxt, nxt

def test_a_dedicated_planner_picked_at_start_keeps_revising_after_1459():
    """#1459: a dedicated planner Office picked at start for size resumes for amendments, so an eligible
    orchestrator does not take its revisions over. A user's --planner dedicated and runs started before the pick
    was recorded keep #1438's inline handoff."""
    from office import planner_eligibility

    record = {"declared": True, "listed": True, "matched": "claude/claude-opus-5-5@medium",
              "orchestrator": "claude/claude-opus-5-5@medium"}
    office_pick = {"planner_mode": "dedicated",
                   "gates": {"planner_eligibility": {**record, "planner_choice_by": "office", "planner_choice_reason": "x"}}}
    assert planner_eligibility.revision_mode(office_pick) == ("dedicated", None)
    user_pick = {"planner_mode": "dedicated", "gates": {"planner_eligibility": {
        **record, "planner_choice_by": "user", "planner_choice_reason": "--planner dedicated"}}}
    assert planner_eligibility.revision_mode(user_pick)[0] == "inline"
    legacy = {"planner_mode": "dedicated", "gates": {"planner_eligibility": record}}
    assert planner_eligibility.revision_mode(legacy)[0] == "inline"


def test_declaring_the_orchestrator_keeps_the_planner_pick_recorded_at_start(monkeypatch):
    """A run that started undeclared but with an Office-picked dedicated planner (#1459) keeps that pick when an
    amendment declares the orchestrator, so its dedicated planner still resumes instead of handing over inline."""
    from office import planner_eligibility, state

    run = {"id": "r1", "gear": "XL", "planner_mode": "dedicated",
           "gates": {"planner_eligibility": {"declared": False, "planner": "dedicated", "planner_choice_by": "office",
                                             "planner_choice_reason": "size XL plans with a dedicated planner"}}}
    saved = {}
    monkeypatch.setattr(state, "pinned_config", lambda r: {})
    monkeypatch.setattr(planner_eligibility, "check", lambda config, gear, orch: {
        "declared": True, "listed": True, "matched": orch, "orchestrator": orch,
        "harness": "claude", "model": "claude-opus-5-5", "effort": "medium"})
    monkeypatch.setattr(state, "update_run", lambda con, rid, **kw: saved.update(kw))
    monkeypatch.setattr(state, "emit", lambda *a, **k: None)
    monkeypatch.setattr(state, "get_run", lambda con, rid: {**run, "gates": saved["gates"]})
    declared = planner_eligibility.declare(None, run, "claude/claude-opus-5-5@medium")
    record = declared["gates"]["planner_eligibility"]
    assert record["planner_choice_by"] == "office"
    assert planner_eligibility.revision_mode(declared) == ("dedicated", None)
