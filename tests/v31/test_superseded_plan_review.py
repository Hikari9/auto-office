"""A plan revision ends the reviews of the revisions before it (convergence contract).

An XL run's initial review is a chain of independent audits and then the lead. Each stage used to launch the next even
after a newer revision had its own review, so five quick revisions ran five whole chains side by side. Jobs run by hand
here, one at a time, through the real job and gate code, with the scripted fake harnesses.
"""
from __future__ import annotations

from conftest import PLAN_ONE
from office import contract

MANUAL = {"OFFICE_JOBS": "manual"}
APPROVED = "VERDICT: APPROVED\nNEXT proceed"
OPEN = ("queued", "running")


def _q(env, sql, args=()):
    con = env.con()
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def _o(env, *args):
    return env.office(*args, check=0, env=MANUAL)[1]


def _submit(env, gear):
    env.trust()
    _o(env, "start", "fixture goal", "--gear", gear, "--planner", "inline")
    env.write_plan(PLAN_ONE)
    _o(env, "submit")


def _revise(env, n, *flags):
    env.write_plan(PLAN_ONE.replace("- calc.add(2, 3) == 5\n", f"- calc.add(2, 3) == 5\n- calc.add(0, {n}) == {n}\n"))
    return _o(env, "amend", "T1", *flags, "--", "revision")


def _run_jobs(env, monkeypatch, until=None):
    """Run queued jobs one at a time, all of them or until `until()` holds."""
    from office import jobs
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    run_id = _q(env, "SELECT id FROM runs")[0]["id"]
    con = env.con()
    try:
        for _ in range(60):
            if until and until():
                return
            if not jobs.run_pending(con, run_id, limit=1):
                break
    finally:
        con.close()
    assert until is None or until(), "the jobs ended before the awaited state"


def _reviewers(env):
    return _q(env, "SELECT d.*, g.plan_version, g.kind AS gate_kind FROM dispatches d JOIN gates g ON g.id=d.gate_id "
                   "WHERE d.role='plan_reviewer' ORDER BY d.started_at")


def _leads(env):
    return {g["plan_version"]: g for g in _q(env, "SELECT * FROM gates WHERE kind='plan_review'")}


def _open_gates(env):
    return [g["id"] for g in _q(env, "SELECT * FROM gates") if g["status"] in OPEN and g["kind"] in ("plan_review", "goldfish_audit")]


def _approved_on(env, version):
    lead = _leads(env)[version]
    assert (lead["status"], lead["verdict"], lead["review_status"]) == ("done", "APPROVED", contract.COMPLETED)
    from office import state
    pr = state.get_run(env.con(), lead["run_id"])["plan_review"]
    assert pr["ended"] and pr["status"] == "approved" and pr["ended_reason"] == f"APPROVED on p{version}"


def test_a_new_revision_stops_the_audit_chain_of_the_one_before(env, monkeypatch):
    env.script(plan_reviewer=[{"reply": APPROVED}])
    _submit(env, "XL")
    _run_jobs(env, monkeypatch, until=lambda: len(_reviewers(env)) == 1)
    _revise(env, 1, "--contract")
    assert _leads(env)[1]["status"] == "stale" and "p2" in _leads(env)[1]["stale_reason"]
    _run_jobs(env, monkeypatch)
    assert [r["plan_version"] for r in _reviewers(env)] == [1, 2, 2, 2, 2], "p1 launches no reviewer after p2 is submitted"
    assert _open_gates(env) == []
    _approved_on(env, 2)


def test_queued_reviews_of_older_revisions_never_launch(env, monkeypatch):
    env.script(plan_reviewer=[{"reply": APPROVED}])
    _submit(env, "XL")
    _revise(env, 1, "--contract")
    _revise(env, 2, "--contract")
    assert {v: g["status"] for v, g in _leads(env).items()} == {1: "stale", 2: "stale", 3: "queued"}
    _run_jobs(env, monkeypatch)
    assert [r["plan_version"] for r in _reviewers(env)] == [3, 3, 3, 3]
    _approved_on(env, 3)


def test_a_chain_left_open_by_an_older_release_stops_at_its_next_job(env, monkeypatch):
    env.script(plan_reviewer=[{"reply": APPROVED}])
    _submit(env, "XL")
    _run_jobs(env, monkeypatch, until=lambda: len(_reviewers(env)) == 1)
    _revise(env, 1, "--contract")
    con = env.con()
    con.execute("UPDATE gates SET status='queued', stale_reason=NULL, finished_at=NULL WHERE kind='plan_review' AND plan_version=1")
    con.commit()
    con.close()
    _run_jobs(env, monkeypatch)
    assert [r["plan_version"] for r in _reviewers(env)] == [1, 2, 2, 2, 2]
    assert _open_gates(env) == []


def test_a_running_lead_of_an_older_revision_is_archived_and_not_rerun(env, monkeypatch):
    """Its reviewer is left to finish, but when it fails the older revision gets no other route."""
    env.script(plan_reviewer=[{"exit": 1}, {"reply": APPROVED}])
    _submit(env, "L")
    _run_jobs(env, monkeypatch, until=lambda: len(_reviewers(env)) == 1)
    _revise(env, 1, "--contract")
    assert _leads(env)[1]["status"] == "running"
    _run_jobs(env, monkeypatch)
    assert [r["plan_version"] for r in _reviewers(env)] == [1, 2]
    assert _leads(env)[1]["status"] == "stale" and _open_gates(env) == []
    _approved_on(env, 2)


def test_a_revision_submitted_while_an_older_fallback_starts_stops_its_launch(env, monkeypatch):
    """The newer review is looked for again in the transaction that creates the dispatch, not only when the job starts."""
    from office import gates
    env.script(plan_reviewer=[{"exit": 1}, {"reply": APPROVED}])
    _submit(env, "L")
    _run_jobs(env, monkeypatch, until=lambda: _q(env, "SELECT 1 FROM outbox WHERE kind='review_fallback' AND status='queued'"))
    real, revised = gates.run_reviewer, []

    def revise_first(con, run, gate, *args, **kw):
        if not revised:  # the fallback job has passed its own check
            revised.append(gate["plan_version"])
            _revise(env, 1, "--contract")
        return real(con, run, gate, *args, **kw)

    monkeypatch.setattr(gates, "run_reviewer", revise_first)
    _run_jobs(env, monkeypatch)
    assert revised == [1]
    assert [r["plan_version"] for r in _reviewers(env)] == [1, 2]
    assert _leads(env)[1]["status"] == "stale" and _open_gates(env) == []
    _approved_on(env, 2)


def test_a_late_verdict_of_an_older_lead_is_archived_and_the_current_one_counts(env, monkeypatch):
    env.script(plan_reviewer=[{"reply": "VERDICT: RECHECK\nFINDING P1 | high | blocking | T1 | no contract | add one\nNEXT fix"},
                              {"reply": APPROVED}])
    _submit(env, "L")
    _run_jobs(env, monkeypatch, until=lambda: len(_reviewers(env)) == 1)
    _revise(env, 1, "--contract")
    _run_jobs(env, monkeypatch)
    old = _leads(env)[1]
    assert (old["status"], old["verdict"]) == ("stale", "RECHECK")
    assert _q(env, "SELECT * FROM findings WHERE state='open'") == []
    _approved_on(env, 2)


def test_an_older_lead_that_answers_mid_chain_does_not_turn_an_audit_into_the_verdict(env, monkeypatch):
    """p1's archived verdict ends the "initial review" while p2's audits run: p2's chain still ends in its own lead."""
    from office import jobs
    env.script(plan_reviewer=[{"reply": APPROVED}])
    _submit(env, "XL")
    _run_jobs(env, monkeypatch, until=lambda: len(_reviewers(env)) == 4)
    _revise(env, 1, "--contract")
    (job,) = _q(env, "SELECT id FROM outbox WHERE kind='plan_review' AND status='queued'")
    jobs.execute(env.con(), job["id"])  # p2's first audit launches before p1's lead is settled
    _run_jobs(env, monkeypatch)
    assert _leads(env)[1]["status"] == "stale" and _leads(env)[1]["verdict"] == "APPROVED"
    assert [r["plan_version"] for r in _reviewers(env)] == [1, 1, 1, 1, 2, 2, 2, 2]
    lead = next(r for r in _reviewers(env) if r["id"] == _leads(env)[2]["reviewer_dispatch_id"])
    assert lead["gate_kind"] == "plan_review" and _open_gates(env) == []
    _approved_on(env, 2)


def test_a_vetoed_revision_leaves_the_running_chain_to_finish(env, monkeypatch):
    """`office amend --no-review` queues no review, so nothing supersedes the one in flight."""
    env.script(plan_reviewer=[{"reply": APPROVED}])
    _submit(env, "XL")
    _run_jobs(env, monkeypatch, until=lambda: len(_reviewers(env)) == 1)
    _revise(env, 1, "--no-review", "--reason", "wording only")
    _run_jobs(env, monkeypatch)
    assert [r["plan_version"] for r in _reviewers(env)] == [1, 1, 1, 1]


def test_status_names_the_audit_that_is_running(env, monkeypatch):
    env.script(plan_reviewer=[{"reply": APPROVED}])
    _submit(env, "XL")
    _run_jobs(env, monkeypatch, until=lambda: len(_reviewers(env)) == 1)
    con = env.con()
    con.execute("UPDATE dispatches SET ended_at=NULL, status='running' WHERE role='plan_reviewer'")
    con.commit()
    con.close()
    out = _o(env, "status")
    assert f"running (p1 requirements audit, reviewer {_reviewers(env)[0]['id']}" in out
    assert "no reviewer running yet" not in out
