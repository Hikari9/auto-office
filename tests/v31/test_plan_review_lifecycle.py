"""Plan review reviews the initial plan only (#418).

The initial cycle may iterate through RECHECK rounds up to its cap (3, or the
user's `office start --plan-review-rounds N`). Once it closes (APPROVED, the cap
spent, or waived), no amendment, resume or late result reopens it; only the
user's explicit `office review plan --quote ...` opens another, bounded cycle.

Jobs run manually here, so every plan-review round stays queued until the test
records its result through `plans.ingest_plan_review`: what queues a reviewer
is observed directly. No agent runs, except the dedicated-planner test, which
uses the scripted in-process fakes.
"""
from __future__ import annotations

import json

import pytest

from conftest import PLAN_ONE, PLAN_TWO

MANUAL = {"OFFICE_JOBS": "manual"}
GEAR = "L"
APPROVED = "VERDICT: APPROVED\nNEXT proceed"


def recheck(code="P1", where="T1", what="the contract is unclear"):
    return f"VERDICT: RECHECK\nFINDING {code} | medium | blocking | {where} | {what} | fix it\nNEXT revise"


def _o(env, *args, check=None, extra_env=None):
    return env.office(*args, check=check, env={**MANUAL, **(extra_env or {})})


def _q(env, sql, args=()):
    con = env.con()
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def _run(env):
    row = _q(env, "SELECT * FROM runs ORDER BY created_at DESC LIMIT 1")[0]
    for k in ("gates", "plan_review"):
        row[k] = json.loads(row[f"{k}_json"] or "{}")
    return row


def _plan_gates(env):
    return _q(env, "SELECT * FROM gates WHERE kind='plan_review' ORDER BY created_at")


def _queued(env):
    return [g for g in _plan_gates(env) if g["status"] in ("queued", "running")]


def _events(env, kind):
    return _q(env, "SELECT * FROM events WHERE kind=? ORDER BY seq", (kind,))


def _start(env, plan=PLAN_ONE, extra=()):
    env.trust()
    _o(env, "start", "fixture goal", "--gear", GEAR, "--planner", "inline", *extra, check=0)
    env.write_plan(plan)
    _o(env, "submit", check=0)


def _ingest(env, reply: str | None = None, *, status: str = "COMPLETED", gate_id: str | None = None):
    """Record one plan-review result on the newest open round (or `gate_id`), as the job would."""
    from office import db, plans, review_parse, state
    con = env.con()
    try:
        run = state.get_run(con, _run(env)["id"])
        gid = gate_id or [g for g in plans.plan_gates(con, run["id"]) if g["status"] in ("queued", "running")][-1]["id"]
        parsed = review_parse.parse(reply, plan_review=True, contract="convergence-v1") if reply else None
        outcome = {"status": status, "verdict": parsed.verdict if parsed else None, "parsed": parsed,
                   "route": "fake/reviewer", "dispatch_id": None, "summary": (reply or status)[:80]}
        with db.transaction(con):
            plans.ingest_plan_review(con, run, gid, outcome)
    finally:
        con.close()


def _revise(env, plan: str, scope="plan", contract=True, check=0):
    env.write_plan(plan)
    args = ["amend", scope] + (["--contract"] if contract else []) + ["--", "revision"]
    return _o(env, *args, check=check)


def _approved_run(env, plan=PLAN_TWO):
    _start(env, plan=plan)
    _ingest(env, APPROVED)
    _o(env, "approve", "plan", "--quote", "go", check=0)
    pr = _run(env)["plan_review"]
    assert pr["ended"] and pr["status"] == "approved", pr
    assert len(_plan_gates(env)) == 1


# ------------------------------------------------------------------ the initial cycle

def test_initial_review_iterates_through_recheck_then_closes_on_approved(env):
    """1, 2: the funded initial review queues; a RECHECK revision queues the next round."""
    _start(env)
    gates = _queued(env)
    assert len(gates) == 1 and gates[0]["round"] == 1 and gates[0]["cycle"] == 1
    assert _run(env)["plan_review"]["lifecycle"] == "initial"
    _ingest(env, recheck())
    assert _run(env)["plan_review"]["status"] == "recheck"
    _revise(env, PLAN_ONE.replace("- calc.add(2, 3) == 5", "- calc.add(2, 3) == 5\n- calc.add(0, 0) == 0"),
            scope="T1")
    gates = _queued(env)
    assert len(gates) == 1 and gates[0]["round"] == 2 and gates[0]["plan_version"] == 2
    _ingest(env, APPROVED)
    pr = _run(env)["plan_review"]
    assert pr["ended"] and pr["status"] == "approved"
    assert pr["history"] == [{**pr["history"][0], "cycle": 1, "lifecycle": "initial", "outcome": "approved",
                              "rounds": 2, "max_rounds": 3}]


def test_default_cap_is_three_substantive_rounds_and_runtime_failures_spend_none(env):
    """3, 4, 5: UNAVAILABLE and INVALID_RESULT spend no round; the third RECHECK closes the
    cycle unapproved, for the orchestrator; no fourth reviewer is queued."""
    _start(env)
    _ingest(env, status="UNAVAILABLE")
    assert _run(env)["plan_review"]["status"] == "unavailable"
    _o(env, "resume", check=0)
    assert [g["round"] for g in _queued(env)] == [1], "the retry is still round 1"
    _ingest(env, recheck())
    _revise(env, PLAN_ONE.replace("- add() returns the sum", "- add() returns the sum (rev 1)"))
    _ingest(env, status="INVALID_RESULT")
    assert _run(env)["plan_review"]["status"] == "attention"
    _o(env, "resume", check=0)
    assert [g["round"] for g in _queued(env)] == [2], "an unreadable reply spent no round"
    _ingest(env, recheck())
    _revise(env, PLAN_ONE.replace("- add() returns the sum", "- add() returns the sum (rev 2)"))
    assert [g["round"] for g in _queued(env)] == [3]
    _ingest(env, recheck())
    pr = _run(env)["plan_review"]
    assert pr["ended"] and pr["status"] == "budget_exhausted_orchestrator_owned", pr
    completed = [g for g in _plan_gates(env) if g["review_status"] == "COMPLETED"]
    assert [g["round"] for g in completed] == [1, 2, 3] and all(g["verdict"] == "RECHECK" for g in completed)
    assert pr["outstanding"]["remaining"][0]["code"] == "P1"
    assert len(_events(env, "plan.budget_exhausted")) == 1
    _revise(env, PLAN_ONE.replace("- add() returns the sum", "- add() returns the sum (rev 9)"))
    assert not _queued(env), "no fourth reviewer"
    assert not _q(env, "SELECT 1 FROM authorizations WHERE target LIKE 'plan:%'"), "no user decision was needed"


def test_orchestrator_dispositions_release_the_findings_it_owns(env):
    """Issue #418 contract 3: at the cap the orchestrator records a disposition per finding;
    the RECHECK verdict stands and no APPROVED receipt appears."""
    _start(env, plan=PLAN_TWO, extra=("--plan-review-rounds", "1"))
    _ingest(env, recheck(where="T2"))
    _o(env, "approve", "plan", "--quote", "go", check=0)
    code, out = _o(env, "dispatch", "T2")
    assert code == 4 and "plan-recheck" in out, out
    code, data = env.ojson("status", env=MANUAL)
    assert "office disposition plan:" in data["next"], data["next"]
    _o(env, "disposition", "plan:P1", "dismissed", "--", "T2 contract is explicit enough; accepted", check=0)
    row = _q(env, "SELECT * FROM findings WHERE code='P1'")[0]
    assert row["disposition"] == "dismissed" and row["disposition_by"] == "orchestrator" and row["blocking"] == 1
    _o(env, "dispatch", "T2", check=0)
    assert [g["verdict"] for g in _plan_gates(env)] == ["RECHECK"]
    assert _run(env)["plan_review"]["status"] == "budget_exhausted_orchestrator_owned"


def test_user_round_override_is_pinned_and_survives_resume(env):
    """6: the user's cap is pinned in the run's gate policy and enforced after resume."""
    env.trust()
    code, out = _o(env, "start", "fixture goal", "--gear", GEAR, "--planner", "inline", "--plan-review-rounds", "0")
    assert code == 2 and "1 to 10" in out, out
    code, out = _o(env, "start", "fixture goal", "--gear", "S", "--planner", "inline",
                   "--plan-review-rounds", "2")
    assert code == 2 and "funds no plan review" in out, out
    _start(env, extra=("--plan-review-rounds", "2"))
    gates = _run(env)["gates"]
    assert gates["plan_review_max_rounds"] == 2 and gates["plan_review_rounds_by"] == "user"
    assert len(_events(env, "plan.review_rounds")) == 1
    _o(env, "resume", check=0)
    _ingest(env, recheck())
    _revise(env, PLAN_ONE.replace("- add() returns the sum", "- add() returns the sum (rev)"))
    _o(env, "resume", check=0)
    _ingest(env, recheck())
    pr = _run(env)["plan_review"]
    assert pr["status"] == "budget_exhausted_orchestrator_owned" and pr["history"][-1]["max_rounds"] == 2


# ------------------------------------------------------------------ no review after the cycle closes

PLAN_LANES = PLAN_TWO.replace("scope: calc.py\n", "scope: calc.py\nlane: core\n")
SEAM_EDITS = {
    "dependency": PLAN_TWO.replace("scope: mul.py\ndepends: none", "scope: mul.py\ndepends: T1"),
    "scope": PLAN_TWO.replace("scope: mul.py", "scope: mul.py, mul_helpers.py"),
    "interface": PLAN_TWO.replace("scope: mul.py\n", "scope: mul.py\ninterfaces: mul(a, b) -> int\n"),
    "acceptance": PLAN_TWO.replace("- mul.mul(2, 3) == 6", "- mul.mul(2, 3) == 6\n- mul.mul(0, 1) == 0"),
    "lane": PLAN_LANES,
    "converge": PLAN_TWO.replace("scope: mul.py\n", "scope: mul.py\nconverge: arithmetic\n").replace(
        "scope: calc.py\n", "scope: calc.py\nconverge: arithmetic\n"),
    "task added": PLAN_TWO + "\n### T3: Docs\nscope: DOCS.md\ndepends: none\nchecks: none\naccept:\n- documented\nvisual: none\ntask_size: M\ntask_size_rationale: fixture task sized M so the plan passes the unsized-task refusal\n",
    "task removed": PLAN_ONE,
}


def test_ordinary_amendment_after_approval_queues_no_plan_review(env):
    """7: an ordinary amendment after the initial review closes is never reviewed."""
    _approved_run(env)
    code, out = _o(env, "amend", "plan", "--", "reword the docstring", check=0)
    assert "rereview" not in out and len(_plan_gates(env)) == 1, out
    assert len(_events(env, "plan.review_closed")) == 1


@pytest.mark.parametrize("seam", sorted(SEAM_EDITS))
def test_contract_amendment_after_approval_queues_no_plan_review(env, seam):
    """8, 9, 10, 12: dependency, scope, interface, acceptance, lane, converge and task-topology
    changes after APPROVED get no plan reviewer, and still version the tasks they change."""
    _approved_run(env)
    code, out = _revise(env, SEAM_EDITS[seam])
    assert len(_plan_gates(env)) == 1 and not _queued(env), (seam, out)
    run = _run(env)
    assert run["plan_version"] == 2 and run["plan_review"]["status"] == "approved"
    assert not _events(env, "plan.rereview")
    tasks = {t["id"]: t for t in _q(env, "SELECT * FROM tasks")}
    if seam in ("dependency", "scope", "interface", "acceptance"):
        assert tasks["T2"]["contract_version"] == 2, "the amendment still versions T2's contract"
    if seam == "task removed":
        assert tasks["T2"]["status"] == "cancelled"
    if seam == "task added":
        assert tasks["T3"]["introduced_plan_version"] == 2


def test_requirements_amendment_after_approval_needs_the_user_but_no_plan_review(env):
    """11, 13: requirements stay user-owned (quote, then authorization); the revised plan
    that follows is not reviewed again."""
    _approved_run(env)
    code, out = _o(env, "amend", "requirements", "--", "mul must handle negatives")
    assert code != 0 and "user-quote-required" in out, out
    _o(env, "amend", "requirements", "--quote", "handle negatives too", "--", "mul must handle negatives", check=0)
    code, out = _o(env, "dispatch", "T1")
    assert code == 4 and "authorization-required" in out, out
    _revise(env, PLAN_TWO.replace("- mul.mul(2, 3) == 6", "- mul.mul(2, 3) == 6\n- mul.mul(-2, 3) == -6"))
    assert len(_plan_gates(env)) == 1 and not _queued(env)
    code, out = _o(env, "amend", "plan", "--", "deploy to production after merge")
    assert code == 4 and "contract-level-change" in out, "authority changes are still refused as ordinary"
    _o(env, "approve", "plan", "--quote", "authorized", check=0)
    _o(env, "dispatch", "T1", check=0)


def test_dedicated_planner_revision_after_approval_is_not_reviewed(env):
    """The dedicated-planner path: a contract amendment goes to the planner, whose revised
    plan arrives through submit and is owned by it, not reviewed again."""
    env.trust()
    revised = PLAN_ONE.replace("scope: calc.py", "scope: calc.py, calc_helpers.py")
    env.script(planner=[{"plan": PLAN_ONE, "submit": True}, {"plan": revised, "submit": True}],
               plan_reviewer=[{"reply": APPROVED}])
    env.office("start", "add numbers", "--gear", "L", "--planner", "dedicated", "--quote", "use a dedicated planner", check=0)
    assert _run(env)["plan_review"]["status"] == "approved"
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("amend", "T1", "--contract", "--", "widen the envelope", check=0)
    run = _run(env)
    assert run["plan_version"] == 2, run["plan_version"]
    assert len(_plan_gates(env)) == 1
    assert [c["role"] for c in env.calls()] == ["planner", "plan_reviewer", "planner"]


# ------------------------------------------------------------------ explicit review, resume, late results

def test_user_requested_review_is_explicit_bounded_and_labelled(env):
    """14: only the user reopens plan review, as a new cycle recorded with their words."""
    _approved_run(env)
    code, out = _o(env, "review", "plan")
    assert code == 2 and "user-quote-required" in out, out
    code, out = _o(env, "review", "plan", "--quote", "x", extra_env={"OFFICE_DISPATCH_ID": "D1"})
    assert code != 0 and "worker-cannot-request-review" in out, out
    code, out = _o(env, "review", "plan", "--quote", "again please", "--rounds", "0")
    assert code == 2 and "1 to 10" in out, out
    _o(env, "review", "plan", "--quote", "please review the plan again", "--rounds", "2", check=0)
    pr = _run(env)["plan_review"]
    assert pr["lifecycle"] == "user-requested" and pr["max_rounds"] == 2 and pr["cycle"] == 2 and not pr["ended"]
    assert _q(env, "SELECT quote FROM authorizations WHERE target='plan:review'")[0]["quote"] == \
        "please review the plan again"
    gates = _queued(env)
    assert len(gates) == 1 and gates[0]["cycle"] == 2 and gates[0]["round"] == 1
    code, out = _o(env, "review", "plan", "--quote", "again")
    assert code == 4 and "plan-review-open" in out, out
    _ingest(env, recheck(where="T2"))
    _revise(env, PLAN_TWO.replace("- mul.mul(2, 3) == 6", "- mul.mul(2, 3) == 6\n- mul.mul(0, 1) == 0"))
    assert [g["round"] for g in _queued(env)] == [2], "RECHECK iterates inside the requested cycle"
    _ingest(env, recheck(where="T2"))
    pr = _run(env)["plan_review"]
    assert pr["ended"] and pr["status"] == "budget_exhausted_orchestrator_owned"
    assert [(h["lifecycle"], h["outcome"]) for h in pr["history"]] == [
        ("initial", "approved"), ("user-requested", "budget_exhausted_orchestrator_owned")]
    assert len(_events(env, "plan.review_requested")) == 1


def test_resume_and_a_late_result_cannot_reopen_a_closed_review(env):
    """15, 16: closing cancels a round still queued; its late result is kept, not applied;
    resume queues nothing; the stored verdicts are untouched."""
    _start(env, plan=PLAN_TWO)
    first = _queued(env)[0]["id"]
    con = env.con()
    with con:  # its reviewer has launched: only then can a late result arrive (a queued round ends with the revision)
        con.execute("UPDATE gates SET status='running' WHERE id=?", (first,))
    con.close()
    _o(env, "amend", "plan", "--", "reword the docstring", check=0)
    second = [g["id"] for g in _queued(env) if g["id"] != first]
    assert len(second) == 1, "the open cycle reviews the revision"
    _ingest(env, APPROVED, gate_id=first)
    gates = {g["id"]: g for g in _plan_gates(env)}
    assert gates[first]["status"] == "stale"
    assert gates[second[0]]["status"] == "queued", "current plan review stays active"
    _ingest(env, APPROVED, gate_id=second[0])
    assert len(_events(env, "plan.late_result")) == 1
    pr = _run(env)["plan_review"]
    assert pr["status"] == "approved" and pr["ended"]
    assert not _q(env, "SELECT 1 FROM findings WHERE gate_kind='plan_review' AND state='open'")
    con = env.con()
    with con:
        con.execute("UPDATE runs SET plan_review_json=?", (json.dumps({**pr, "status": "unavailable"}),))
    con.close()
    _o(env, "resume", check=0)
    assert not _queued(env), "resume cannot resurrect a closed review"
    after = {g["id"]: g for g in _plan_gates(env)}
    assert after[first]["status"] == "stale" and after[second[0]]["verdict"] == "APPROVED"


def test_a_33_run_mid_plan_decision_is_not_moved_to_34(env):
    """Compatibility: a 3.3 run waiting on an operator plan decision, or re-reviewing after
    APPROVED, finishes that on 3.3; a closed or initial review crosses as is."""
    from office import state, upgrade
    _start(env)
    con = env.con()
    try:
        run = state.get_run(con, _run(env)["id"])
        assert upgrade._plan_review_blocker(con, run, "3.4") is None, "an initial review crosses"
        run["plan_review"] = {**run["plan_review"], "status": "escalated"}
        assert "escalated" in upgrade._plan_review_blocker(con, run, "3.4")
        assert upgrade._plan_review_blocker(con, run, "3.3") is None
    finally:
        con.close()
    _ingest(env, APPROVED)
    con = env.con()
    try:
        run = state.get_run(con, _run(env)["id"])
        assert upgrade._plan_review_blocker(con, run, "3.4") is None, "a closed review crosses"
        run["plan_review"] = {**run["plan_review"], "ended": False, "status": "recheck"}
        assert "reopened after APPROVED" in upgrade._plan_review_blocker(con, run, "3.4")
    finally:
        con.close()


def test_unavailable_plan_review_attempts_spend_no_round(env):
    """An UNAVAILABLE or INVALID_RESULT attempt is runtime status: it adds no substantive round, and
    the retry is still the round it replaces."""
    from office import plans, state
    _start(env)
    for status in ("UNAVAILABLE", "INVALID_RESULT"):
        _ingest(env, status=status)
        con = env.con()
        try:
            assert plans.substantive_rounds(con, state.get_run(con, _run(env)["id"])) == 0, status
        finally:
            con.close()
        _o(env, "resume", check=0)
        assert [g["round"] for g in _queued(env)] == [1], f"the retry after {status} is still round 1"
    _ingest(env, recheck())
    con = env.con()
    try:
        assert plans.substantive_rounds(con, state.get_run(con, _run(env)["id"])) == 1
    finally:
        con.close()


# ------------------------------------------------------------------ re-pinning the plan reviewer (#790)

REPIN = "codex/gpt-6-luna@medium"


def _route_notices(env):
    return [json.loads(e["payload_json"]) for e in _events(env, "route.changed")
            if json.loads(e["payload_json"]).get("notice") == "review"]


def test_review_plan_as_re_pins_and_re_runs_only_the_plan_review_without_spending_a_round(env):
    _start(env)
    _ingest(env, status="UNAVAILABLE")
    assert not _queued(env) and _run(env)["plan_review"]["status"] == "unavailable"
    code, out = _o(env, "review", "plan", "--as", REPIN)
    assert code == 0 and "no round is spent" in out and REPIN in out, out
    (gate,) = _queued(env)
    assert gate["round"] == 1 and gate["cycle"] == 1, "an attempt that had no verdict spent no round"
    pr = _run(env)["plan_review"]
    assert pr["review_override"]["as"] == REPIN and not pr["ended"]
    # An unquoted --as is the orchestrator's pin, not the user's (#1115).
    assert pr["review_override"]["by"] == "orchestrator"
    payload = json.loads(_q(env, "SELECT payload_json FROM outbox WHERE kind='plan_review' ORDER BY created_at DESC")[0]["payload_json"])
    # One pin mechanism (#1191 R8): the job carries only its gate; the pin is read from the plan-review record.
    assert payload["gate_id"] == gate["id"] and "review_override" not in payload
    assert not _q(env, "SELECT 1 FROM authorizations WHERE target='plan:review'"), "re-pinning is not another review"
    (notice,) = _route_notices(env)
    assert notice["after"] == REPIN and notice["kind"] == "repin" and notice["actor"] == "orchestrator"
    assert notice["stage"] == "plan_reviewer" and "re-pinned" in notice["reason"]
    code, status = _o(env, "status")
    assert REPIN in status and "review route change" in status, status
    code, route = _o(env, "inspect", "route")
    assert REPIN in route and "[repin]" in route, route
    code, route = _o(env, "inspect", "ROUTE")  # the verb is case-insensitive; the notices come with it
    assert REPIN in route and "[repin]" in route, route
    _ingest(env, APPROVED)
    assert [g["round"] for g in _plan_gates(env) if g["review_status"] == "COMPLETED"] == [1]


def test_review_plan_as_with_rounds_while_open_is_refused_not_silently_ignored(env):
    _start(env)
    _ingest(env, status="UNAVAILABLE")
    code, out = _o(env, "review", "plan", "--as", REPIN, "--rounds", "5")
    assert code == 2 and "rounds-with-open-review" in out and "cap of 3" in out, out
    assert not _queued(env) and "review_override" not in _run(env)["plan_review"]


def test_review_plan_as_after_a_verdict_queues_the_next_round_and_says_so(env):
    _start(env)
    _ingest(env, recheck())
    code, out = _o(env, "review", "plan", "--as", REPIN)
    assert code == 0 and "round 2/3" in out and "no round is spent" not in out, out
    assert [g["round"] for g in _queued(env)] == [2]


def test_review_plan_as_is_refused_while_a_round_is_still_running(env):
    _start(env)
    code, out = _o(env, "review", "plan", "--as", REPIN)
    assert code == 4 and "plan-review-running" in out, out
    assert len(_plan_gates(env)) == 1 and "review_override" not in _run(env)["plan_review"]


def _reviewer_on_open_round(env, *, ended: bool, status: str | None = None):
    """A reviewer dispatch on the open plan-review round: live, or already ended with no verdict."""
    (gate,) = _queued(env)
    con = env.con()
    try:
        with con:
            con.execute("INSERT INTO dispatches(id, run_id, gate_id, kind, role, triple, harness, status, ended_at, "
                        "terminal_classification, route_json, started_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("Dplan1", _run(env)["id"], gate["id"], "reviewer", "plan_reviewer", "claude@1/opus@low", "claude",
                         status or ("exited" if ended else "running"), "2026-01-01T00:00:01+00:00" if ended else None,
                         "success" if ended else None, "{}", "2026-01-01T00:00:00+00:00"))
    finally:
        con.close()
    return gate


def _reply_on_disk(env, text: str, *, submitted: bool):
    """The reply an ended reviewer left before its review_supervise job recorded it (#1516 F4), with the canary record
    its brief carried (nonce NONCE0123456789)."""
    from office import gates, paths, review_submit
    ddir = paths.run_dir(_run(env)["id"]) / "dispatches" / "Dplan1"
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({"nonce": "NONCE0123456789", "launched_at": 0}))
    (ddir / "reply.txt").write_text(text)
    if submitted:
        (ddir / review_submit.SUBMITTED_FILE).write_text("{}")
    return ddir


def test_review_plan_as_re_pins_when_the_ended_reviewers_reply_was_already_judged_a_failure(env):
    _start(env)
    old = _reviewer_on_open_round(env, ended=True)
    _reply_on_disk(env, APPROVED, submitted=True)
    con = env.con()
    try:
        with con:
            con.execute("UPDATE dispatches SET route_json=? WHERE id='Dplan1'", (json.dumps(
                {"review_attempt": {"failure": {"class": "launch", "reason": "canary: never acknowledged"}}}),))
    finally:
        con.close()
    code, out = _o(env, "review", "plan", "--as", REPIN)
    assert code == 0 and "no round is spent" in out, out
    assert {g["id"]: g for g in _plan_gates(env)}[old["id"]]["status"] == "stale"


def test_review_plan_as_re_pins_past_an_unreadable_reply_that_carries_no_verdict(env):
    _start(env)
    old = _reviewer_on_open_round(env, ended=True)
    _reply_on_disk(env, "looks fine to me", submitted=False)
    code, out = _o(env, "review", "plan", "--as", REPIN)
    assert code == 0, out
    assert {g["id"]: g for g in _plan_gates(env)}[old["id"]]["status"] == "stale"


def test_review_plan_as_is_refused_while_the_rounds_reviewer_is_live(env):
    _start(env)
    _reviewer_on_open_round(env, ended=False)
    code, out = _o(env, "review", "plan", "--as", REPIN)
    assert code == 4 and "plan-review-running" in out, out
    assert len(_plan_gates(env)) == 1 and "review_override" not in _run(env)["plan_review"]
    code, status = _o(env, "status")
    assert "review plan --as" not in status, status


@pytest.mark.parametrize("status", ["exited", "failed", "cancelled"])
def test_review_plan_as_re_pins_once_the_rounds_reviewer_ended_with_no_verdict(env, status):
    _start(env)
    old = _reviewer_on_open_round(env, ended=True, status=status)
    code, out = _o(env, "status")
    assert "ended with no verdict" in out and "office review plan --as <route>" in out, out
    code, out = _o(env, "review", "plan", "--as", REPIN)
    assert code == 0 and "no round is spent" in out, out
    gates = {g["id"]: g for g in _plan_gates(env)}
    assert gates[old["id"]]["status"] == "stale" and "Dplan1" in gates[old["id"]]["stale_reason"]
    (new,) = _queued(env)
    assert new["id"] != old["id"] and new["round"] == 1, "the superseded attempt spent no round"
    assert _run(env)["plan_review"]["review_override"]["as"] == REPIN
    (superseded,) = _events(env, "plan.review_superseded")
    assert old["id"] in superseded["summary"] and REPIN in superseded["summary"]


def test_review_plan_as_validates_the_route_before_pinning_anything(env):
    _start(env)
    _ingest(env, status="UNAVAILABLE")
    code, out = _o(env, "review", "plan", "--as", "nonesuch/model@high")
    assert code != 0 and not _queued(env) and "review_override" not in _run(env)["plan_review"], out


def test_review_plan_as_after_the_review_closed_still_needs_the_users_words(env):
    _approved_run(env)
    code, out = _o(env, "review", "plan", "--as", REPIN)
    assert code == 2 and "user-quote-required" in out, out
    _o(env, "review", "plan", "--as", REPIN, "--quote", "again, with this reviewer", check=0)
    assert _run(env)["plan_review"]["review_override"]["as"] == REPIN and len(_queued(env)) == 1


def test_review_plan_without_as_still_refuses_while_open(env):
    _start(env)
    _ingest(env, status="UNAVAILABLE")
    code, out = _o(env, "review", "plan", "--quote", "again")
    assert code == 4 and "plan-review-open" in out and not _queued(env), out


def test_the_pinned_plan_reviewer_is_the_route_the_review_runs_on(env):
    env.trust()
    env.script(planner=[{"plan": PLAN_ONE, "submit": True}], plan_reviewer=[{"exit": 1}])
    env.office("start", "add numbers", "--gear", "L", "--planner", "dedicated", "--quote", "use a dedicated planner", check=0)
    assert _run(env)["plan_review"]["status"] == "unavailable"
    fallbacks = [n for n in _route_notices(env) if n["kind"] == "reviewer-fallback"]
    assert fallbacks and fallbacks[0]["stage"] == "plan_reviewer" and fallbacks[0]["before"] != fallbacks[0]["after"]
    assert fallbacks[0]["reason"], "the notice says why the plan review left its route"
    assert fallbacks[0]["after"] in env.office("status")[1] and fallbacks[0]["after"] in env.office("inspect", "route")[1]
    env.script(plan_reviewer=[{"reply": APPROVED}])
    env.office("review", "plan", "--as", REPIN, check=0)
    assert _run(env)["plan_review"]["status"] == "approved"
    last = _q(env, "SELECT triple FROM dispatches WHERE role='plan_reviewer' ORDER BY started_at DESC LIMIT 1")[0]["triple"]
    assert last.split("/", 1)[1] == REPIN.split("/", 1)[1], last


def test_review_plan_cli_and_external_need_as(env):
    _start(env)
    _ingest(env, status="UNAVAILABLE")
    code, out = _o(env, "review", "plan", "--external")
    assert code == 2 and "invalid-override" in out and not _queued(env), out


class TestRepinKeepsOnlyAcknowledgedVerdicts:
    """A re-pin of an open plan review (#1516 F4, F9): it never supersedes a verdict an ended reviewer left unrecorded,
    and a verdict its reviewer never acknowledged is never kept."""

    @pytest.mark.parametrize("submitted", [True, False])
    def test_review_plan_as_keeps_a_verdict_the_ended_reviewer_left_before_it_was_recorded(self, env, submitted):
        _start(env)
        old = _reviewer_on_open_round(env, ended=True)
        ddir = _reply_on_disk(env, "NONCE0123456789\n" + APPROVED, submitted=submitted)
        code, out = _o(env, "review", "plan", "--as", REPIN)
        assert code == 4 and "plan-review-running" in out, out
        (gate,) = _queued(env)
        assert gate["id"] == old["id"] and gate["status"] != "stale", "the round holding the verdict is not superseded"
        assert "review_override" not in _run(env)["plan_review"] and not _events(env, "plan.review_superseded")
        code, status = _o(env, "status")
        assert "review plan --as" not in status, status
        # The same ended attempt with no reply left: nothing to keep, so the re-pin supersedes it at once.
        for name in ("reply.txt", "reply.submitted"):
            (ddir / name).unlink(missing_ok=True)
        code, out = _o(env, "review", "plan", "--as", REPIN)
        assert code == 0 and "no round is spent" in out, out
        assert {g["id"]: g for g in _plan_gates(env)}[old["id"]]["status"] == "stale"

    @pytest.mark.parametrize("submitted", [True, False])
    def test_review_plan_as_re_pins_past_a_verdict_its_reviewer_never_acknowledged(self, env, submitted):
        """F9: a valid verdict with no canary nonce is a failed launch at settle, so it is never kept and a re-pin goes
        through; with the canary off the same reply is kept."""
        _start(env)
        old = _reviewer_on_open_round(env, ended=True)
        _reply_on_disk(env, APPROVED, submitted=submitted)
        from office import plans
        con = env.con()
        try:
            gate, run = dict(old), _run(env)
            rows = con.execute("SELECT * FROM dispatches WHERE id='Dplan1'").fetchall()
            assert not plans._unsettled_reply(rows[0], gate, {**run, "gates": {"review_canary_seconds": 180}})
            assert plans._unsettled_reply(rows[0], gate, {**run, "gates": {"review_canary_seconds": 0}}), "canary off"
        finally:
            con.close()
        code, out = _o(env, "review", "plan", "--as", REPIN)
        assert code == 0 and "no round is spent" in out, out
        assert {g["id"]: g for g in _plan_gates(env)}[old["id"]]["status"] == "stale"
