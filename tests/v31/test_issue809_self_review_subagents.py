"""#809 R10: per-gear self-review subagent funding before the convergence review.

XS none (the executor's inline four-lens self-check); S and M one four-lens subagent; L and XL up to four
specialists. Each is a separate reviewer session on the accepted revision. A report is reused for the same
revision, commit and rubric. A missing, invalid or wrong-commit report blocks convergence and spends no round.

#1233: a new run funds these audits on XL only (`review.self_review_audit_gears`). These tests exercise the audit
machinery on S, M and L runs, so their config funds every gear, as a run started before #1233 does.
"""
import json
import os
from pathlib import Path

import pytest
import yaml

from conftest import GOOD_ADD
from test_convergence_contract import APPROVED, _gates, _q, _roles, _start

from office import contract, gates, paths, self_review_subagents as srs, state


def fund_every_gear() -> None:
    """Fund the per-task audit on S, M, L and XL in the test env's user config (merged with what is there)."""
    path = Path(os.environ["OFFICE_USER_CONFIG"])
    cfg = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
    cfg.setdefault("review", {})[srs.AUDIT_GEARS_KEY] = list(srs.FUNDED_GEARS)
    path.write_text(yaml.safe_dump(cfg))


@pytest.fixture(autouse=True)
def _in_process_routing(request):
    """These tests patch `gates.run_reviewer`, which only reaches work that runs in this process (#841)."""
    if "env" in request.fixturenames:
        request.getfixturevalue("env").hide_agy = True
        fund_every_gear()


EXECUTOR = [{"write": {"calc.py": GOOD_ADD}, "submit": True}]
RUN = {"gates": {"gear_model_version": "run-gear-1"}, "risk": {"classification": "low"}}


def _run(gear, **risk):
    return {**RUN, "gear": gear, "risk": {**RUN["risk"], **risk}}


# ------------------------------------------------------------------ the funding table

@pytest.mark.parametrize("gear, expected", [
    ("XS", ()), ("S", ("four-lens",)), ("M", ("four-lens",)),
    ("L", ("edge-cases", "test-strength")), ("XL", ("edge-cases", "test-strength")),
])
def test_gear_funds_the_specified_subagents(gear, expected):
    assert srs.rubrics(_run(gear), {"scope": ["calc.py"]}) == expected


def test_l_and_xl_add_specialists_for_what_the_task_touches_up_to_four():
    task = {"scope": ["scripts/auth.sh"]}
    for gear in ("L", "XL"):
        picked = srs.rubrics(_run(gear), task)
        assert set(picked) == {"security", "platform", "edge-cases", "test-strength"} and len(picked) == 4
    assert srs.rubrics(_run("L", classification="elevated"), {"scope": ["calc.py"]}) == (
        "security", "edge-cases", "test-strength")
    assert srs.rubrics(_run("XL"), {"scope": ["pyproject.toml"]}) == ("edge-cases", "platform", "test-strength")


@pytest.mark.parametrize("run", [
    {"gear": "S", "gates": {"gear_model_version": "legacy-pinned"}},
    {"gear": None, "gates": {}},
])
def test_legacy_pinned_runs_keep_their_contract(run):
    assert srs.rubrics(run, {"scope": ["calc.py"]}) == ()
    assert srs.audit_scope(None, run, [], None, "abc")["reports"] == []


# ------------------------------------------------------------------ through the convergence gate

def _s_run(env, gear="S", **script):
    script.setdefault("code_reviewer", [{"reply": APPROVED}])
    script.setdefault("convergence_reviewer", [{"reply": APPROVED}])
    _start(env, gear=gear, executor=EXECUTOR, **({"plan_reviewer": [{"reply": APPROVED}]} if gear in ("L", "XL") else {}),
           **script)
    env.office("dispatch", "T1", check=0)


def _subagent_gates(env):
    return _gates(env, "self_review_subagent")


def test_an_s_run_launches_one_subagent_before_the_one_convergence_review(env):
    _s_run(env)
    (sub,) = _subagent_gates(env)
    assert sub["review_status"] == contract.COMPLETED and sub["verdict"] == "APPROVED" and sub["status"] == "done"
    roles = _roles(env)
    assert roles.count("code_reviewer") == 1 and roles.count("convergence_reviewer") == 1
    assert roles.index("code_reviewer") < roles.index("convergence_reviewer")
    (conv,) = _gates(env, "convergence_review")
    assert conv["verdict"] == "APPROVED" and conv["round"] == 1
    brief = (paths.run_dir(_q(env, "SELECT id FROM runs")[0]["id"]) / "dispatches" / conv["reviewer_dispatch_id"] / "brief.md").read_text()
    assert "PRE-CONVERGENCE SUBAGENT AUDITS" in brief and "four-lens" in brief
    sub_brief = (paths.run_dir(sub["run_id"]) / "dispatches" / sub["reviewer_dispatch_id"] / "brief.md").read_text()
    assert sub_brief.startswith("ROLE independent code reviewer (runtime self-review subagent")
    assert "is the commit under review" in sub_brief and sub["reviewer_dispatch_id"] != conv["reviewer_dispatch_id"]


def test_an_l_run_launches_one_combined_subagent_and_keeps_the_initial_plan_review(env):
    """#938: a new run funds one subagent per task at every funded gear, never specialists."""
    _s_run(env, gear="L")
    assert len(_subagent_gates(env)) == 1
    assert {g["input_key"].split(":")[2] for g in _subagent_gates(env)} == {"combined"}
    roles = _roles(env)
    assert roles.count("plan_reviewer") == 1 and roles.count("code_reviewer") == 1
    assert roles.count("convergence_reviewer") == 1


def test_a_failed_subagent_blocks_convergence_and_spends_no_round(env, monkeypatch):
    real = gates.run_reviewer

    def failing(con, run, gate, role, brief, **kw):
        if "runtime self-review subagent" in brief:
            return {"status": contract.UNAVAILABLE, "verdict": None, "parsed": None, "summary": "no route"}
        return real(con, run, gate, role, brief, **kw)

    monkeypatch.setattr(gates, "run_reviewer", failing)
    _s_run(env)
    (sub,) = _subagent_gates(env)
    assert sub["review_status"] == contract.EVIDENCE_BLOCKED
    (conv,) = _gates(env, "convergence_review")
    assert conv["review_status"] == contract.EVIDENCE_BLOCKED and conv["verdict"] is None
    assert "convergence_reviewer" not in _roles(env), "no convergence verdict without the funded subagent"
    assert _q(env, "SELECT COUNT(*) n FROM findings")[0]["n"] == 0


def test_scripted_routing_offers_no_agy_row_so_in_process_patches_reach_the_convergence_jobs(env):
    """An agy executor has a wall cap, so its fake worker runs as a real process and its `office submit` drains the
    convergence jobs there, past a monkeypatch of `gates.run_reviewer`. #809 made agy Gemini the preferred S
    route, so the test above failed whenever the routing-seed draw picked it (#841)."""
    from office import candidates
    offered = [r for r in candidates.catalog_rows() if r.get("invocation_harness") == "agy" and r.get("dispatchable")]
    assert offered == [], [(r.get("model_id"), r.get("effort")) for r in offered]


def test_a_subagent_report_about_another_commit_blocks_convergence(env):
    _s_run(env, code_reviewer=[{"reply": "REVIEWED_COMMIT deadbeefdeadbeef\nVERDICT: APPROVED\nNEXT proceed"}])
    (sub,) = _subagent_gates(env)
    assert sub["review_status"] == contract.EVIDENCE_BLOCKED and sub["verdict"] is None
    assert "convergence_reviewer" not in _roles(env)
    events = _q(env, "SELECT summary FROM events WHERE kind='self_review.subagent.blocked'")
    assert events and "is not the composed commit" in events[0]["summary"]


def test_a_subagent_report_with_no_commit_line_blocks_convergence(env):
    _s_run(env, code_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed", "stamp": False}])
    (sub,) = _subagent_gates(env)
    assert sub["review_status"] == contract.EVIDENCE_BLOCKED
    assert "convergence_reviewer" not in _roles(env)


# ------------------------------------------------------------------ reuse, driven directly

def _after_run(env):
    _s_run(env)
    con = env.con()
    run = state.get_run(con, _q(env, "SELECT id FROM runs")[0]["id"])
    tasks = [state.get_task(con, run["id"], "T1")]
    (sub,) = _subagent_gates(env)
    commit = sub["input_key"].split(":")[1]
    return con, run, tasks, commit


def _spy(env, run):
    calls = []

    def reviewer(con, run_, gate, role, brief, **kw):
        calls.append(brief)
        d = "Dspy" + str(len(calls))
        reply = paths.run_dir(run["id"]) / "dispatches" / d / "reply.txt"
        reply.parent.mkdir(parents=True, exist_ok=True)
        reply.write_text(f"REVIEWED_COMMIT {stated[0]}\nVERDICT: APPROVED\n")
        from office import review_parse
        return {"status": contract.COMPLETED, "dispatch_id": d,
                "parsed": review_parse.Parsed(verdict="APPROVED", contract=contract.CONVERGENCE)}

    stated = [""]
    return calls, reviewer, stated


def test_a_report_for_the_same_revision_commit_and_rubric_is_reused(env):
    con, run, tasks, commit = _after_run(env)
    calls, reviewer, stated = _spy(env, run)
    out = srs.audit_scope(con, run, tasks, env.repo, commit, reviewer=reviewer)
    assert out["status"] == contract.COMPLETED and calls == []
    assert [r["reused"] for r in out["reports"]] == [True]


def test_a_new_commit_is_reviewed_again(env):
    con, run, tasks, commit = _after_run(env)
    calls, reviewer, stated = _spy(env, run)
    other = "f" * 40
    stated[0] = other
    out = srs.audit_scope(con, run, tasks, env.repo, other, reviewer=reviewer)
    assert out["status"] == contract.COMPLETED and len(calls) == 1 and out["reports"][0]["reused"] is False
    assert len(_subagent_gates(env)) == 2


def test_a_direct_report_naming_another_commit_is_blocked(env):
    con, run, tasks, commit = _after_run(env)
    calls, reviewer, stated = _spy(env, run)
    stated[0] = "a" * 40
    out = srs.audit_scope(con, run, tasks, env.repo, "b" * 40, reviewer=reviewer)
    assert out["status"] == contract.EVIDENCE_BLOCKED and "not the composed commit" in out["reason"]


def test_a_task_with_no_accepted_revision_blocks(env):
    con, run, tasks, commit = _after_run(env)
    out = srs.audit_scope(con, run, [{**tasks[0], "accepted_revision_id": None}], env.repo, commit)
    assert out["status"] == contract.EVIDENCE_BLOCKED and "no accepted revision" in out["reason"]


def test_a_queued_self_review_gate_is_owned_by_its_lane_convergence_job(env):
    """#961: the convergence review job runs a self-review gate inline but names the lane gate in its payload, so a
    just-queued self-review gate read as 'no job is queued or running' and fired a false stall."""
    from conftest import approved_run
    from office import gates, state
    approved_run(env)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    con.execute("INSERT INTO gates(id, run_id, subject, task_id, kind, input_key, status, created_at) "
                "VALUES('Gsr1', ?, 'T1', 'T1', 'self_review_subagent', 'R1:c:combined:v', 'queued', '2026-01-01')",
                (run["id"],))
    con.commit()
    gate = dict(con.execute("SELECT * FROM gates WHERE id='Gsr1'").fetchone())
    assert gates.owner_state(con, run, gate)[0] == "none"
    con.execute("INSERT INTO outbox(id, run_id, kind, dedup_key, payload_json, office_version, status, attempts, "
                "max_attempts, created_at) VALUES('Jother', ?, 'convergence_review', 'k-o', ?, ?, 'queued', 0, 2, '2026-01-01')",
                (run["id"], json.dumps({"gate_id": "Gother", "scope": "L-T9"}), run["office_version"]))
    con.commit()
    assert gates.owner_state(con, run, gate)[0] == "none", "another lane's review job does not own it"
    con.execute("INSERT INTO outbox(id, run_id, kind, dedup_key, payload_json, office_version, status, attempts, "
                "max_attempts, created_at) VALUES('Jcv', ?, 'convergence_review', 'k-cv', ?, ?, 'queued', 0, 2, '2026-01-01')",
                (run["id"], json.dumps({"gate_id": "Glane", "scope": "L-T1"}), run["office_version"]))
    con.commit()
    assert gates.owner_state(con, run, gate)[0] == "queued"


# ------------------------------------------------------------------ the lane review answers the audits (#1789)

AUDIT = ("VERDICT: RECHECK\nFINDING F1 | medium | blocking | calc.py:1 | add drops the carry | keep it | owner: T1\n"
         "FINDING F2 | low | non-blocking | calc.py:2 | naming | rename | owner: T1\nNEXT fix F1")
REFUTES = "VERDICT: APPROVED\nRETRACT A101 | calc.py:2 adds both operands\nNEXT proceed"


def _audited_run(env, *replies):
    _s_run(env, gear="L", code_reviewer=[{"reply": AUDIT}], convergence_reviewer=[{"reply": r} for r in replies])


def _lane(env):
    return _gates(env, "convergence_review")[-1]


def _findings(env):
    return _q(env, "SELECT * FROM findings WHERE gate_kind='convergence_review' ORDER BY created_at")


def test_an_approval_silent_about_a_blocking_audit_finding_is_asked_again(env):
    _audited_run(env, APPROVED, REFUTES)
    assert _roles(env).count("convergence_reviewer") == 2
    gate = _lane(env)
    assert gate["verdict"] == "APPROVED" and gate["round"] == 1
    first, second = [(paths.run_dir(gate["run_id"]) / "dispatches" / d["id"] / "brief.md").read_text() for d in _q(
        env, "SELECT id FROM dispatches WHERE gate_id=? ORDER BY rowid", (gate["id"],))]
    assert "OPEN BLOCKING AUDIT FINDINGS" in first and "- A101 [medium, blocking] T1 calc.py:1 add drops the carry" in first
    assert "A102" not in first, "a non-blocking audit finding needs no answer"
    assert "CORRECTION: your APPROVED leaves these blocking audit findings unanswered" in second
    code, out = env.office("inspect", "convergence", check=0)
    assert "A101 T1 calc.py:1 add drops the carry (refuted by the lane reviewer: calc.py:2 adds both operands)" in out


def test_an_approval_that_never_answers_is_no_verdict_and_status_names_the_finding(env):
    _audited_run(env, APPROVED)
    assert _roles(env).count("convergence_reviewer") == 4  # the first ask plus review_reprompt_max (3) more
    gate = _lane(env)
    assert gate["review_status"] == contract.INVALID_RESULT and gate["verdict"] is None
    code, out = env.office("status", check=0)
    assert "A101" in out and "office review L-T1:convergence" in out, out
    report = env.tmp / "report.txt"
    report.write_text(APPROVED)
    code, out = env.office("review", "L-T1:convergence", "--report", str(report))
    assert code != 0 and "A101" in out
    report.write_text(REFUTES)
    env.office("review", "L-T1:convergence", "--report", str(report), check=0)
    assert _lane(env)["verdict"] == "APPROVED"


@pytest.mark.parametrize("retract", ["RETRACT A101", "RESOLVED A101"])
def test_a_retraction_without_evidence_is_no_answer(env, retract):
    _audited_run(env, f"VERDICT: APPROVED\n{retract}\nNEXT proceed", REFUTES)
    assert _roles(env).count("convergence_reviewer") == 2


def test_a_recheck_that_leaves_an_audit_finding_out_keeps_it_blocking(env):
    _audited_run(env, "VERDICT: RECHECK\nFINDING F1 | high | blocking | calc.py:1 | other | fix | owner: T1\nNEXT fix")
    rows = {f["code"]: f for f in _findings(env)}
    assert set(rows) == {"F1", "A101"} and rows["A101"]["blocking"] and rows["A101"]["task_id"] == "T1"
    assert _roles(env).count("convergence_reviewer") == 1
    event = _q(env, "SELECT payload_json FROM events WHERE kind='self_review.findings_answered'")[0]
    assert [a["how"] for a in json.loads(event["payload_json"])["answers"]] == ["added"]


def test_a_finding_confirmed_as_non_blocking_needs_a_disposition(env):
    _audited_run(env, "VERDICT: APPROVED\nFINDING A101 | medium | non-blocking | calc.py:1 | carry | keep it | owner: T1\nNEXT go")
    (f,) = _findings(env)
    assert f["code"] == "A101" and f["state"] == "nonblocking" and _lane(env)["verdict"] == "APPROVED"
    code, out = env.office("status", check=0)
    assert "L-T1:A101" in out
