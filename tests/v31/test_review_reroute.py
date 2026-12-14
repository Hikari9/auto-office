"""Review-only recovery (T8): a review that returned no verdict (UNAVAILABLE, ATTENTION, INVALID_RESULT)
re-runs only the review of the same immutable revision. No executor starts, no substantive round is spent,
a pinned reviewer stays pinned unless `office review --as` re-pins it, and the orchestrator's own review
is recorded degraded and non-independent, never as a waiver.

v3.1 tests pin the v3.1 review contract (task reviews); the rest run the default convergence-v1 (lane reviews).
Reviewers are scripted fake harnesses run in process; no real agent runs.
"""
from __future__ import annotations

import json
import re

import pytest

from conftest import GOOD_ADD, approved_run, task_row
from test_convergence_contract import (APPROVED, PLAN_VISUAL, _fake_capture, _gates, _q, _scope, _start, _status, finding,
                                       recheck)

PASS = "VERDICT: PASS"
EXECUTOR = [{"write": {"calc.py": GOOD_ADD}, "submit": True}]
GARBAGE = {"reply": "looks fine to me"}  # headless and unreadable: ATTENTION (v3.1) / INVALID_RESULT (convergence)


def _executor_calls(env):
    return [c for c in env.calls() if c["role"] == "executor"]


def _reviewer(env):
    """A reviewer route that is not the producer's model family (a pin may also be the producer's)."""
    producer = env.con().execute("SELECT d.model FROM revisions r JOIN dispatches d ON d.id=r.dispatch_id").fetchone()[0]
    return "codex/gpt-6-luna@xhigh" if "claude" in producer else "claude/claude-opus-5-5@high"


def _blocked(env, review):
    if {_blocked_garbage: GARBAGE, _blocked_unavailable: UNAVAILABLE}.get(env.restored_from) != review:
        approved_run(env, executor=EXECUTOR, code_reviewer=[review])
        env.office("dispatch", "T1", check=0)
    t = task_row(env)
    assert t["status"] == "blocked", t
    return t


UNAVAILABLE = {"reply": "", "exit": 1}


def _blocked_garbage(env):
    """Builder for `@pytest.mark.dispatched("_blocked_garbage")`: T1 blocked on an unparseable review."""
    _blocked(env, GARBAGE)


def _blocked_unavailable(env):
    """Builder for `@pytest.mark.dispatched("_blocked_unavailable")`: T1 blocked on an UNAVAILABLE review."""
    _blocked(env, UNAVAILABLE)


def _lane_unavailable(env):
    """Builder for `@pytest.mark.dispatched("_lane_unavailable")`: T1 accepted, its lane review UNAVAILABLE."""
    if env.restored_from is not _lane_unavailable:
        _start(env, executor=EXECUTOR, convergence_reviewer=[{"exit": 1}])
        env.office("dispatch", "T1", check=0)


def _lane_garbage(env):
    """Builder for `@pytest.mark.dispatched("_lane_garbage")`: T1 accepted, its lane review unparseable."""
    if env.restored_from is not _lane_garbage:
        _start(env, executor=EXECUTOR, convergence_reviewer=[GARBAGE])
        env.office("dispatch", "T1", check=0)


def _triples(env, role="code_reviewer"):
    """The route of every reviewer dispatch, in launch order, without the harness build number (codex@1/...)."""
    return [re.sub(r"^(\w+)@\d+/", r"\1/", r["triple"])
            for r in _q(env, "SELECT triple FROM dispatches WHERE role=? ORDER BY started_at", (role,))]


def _last_triple(env, role="code_reviewer"):
    return _q(env, "SELECT triple FROM dispatches WHERE role=? ORDER BY started_at DESC LIMIT 1", (role,))[0]["triple"]


def _pin(env, tid="T1"):
    raw = task_row(env, tid)["review_override_json"]
    return json.loads(raw) if raw else None


# ------------------------------------------------------------------ v3.1 task reviews


# ------------------------------------------------------------------ v3.1: the orchestrator's own review


# ------------------------------------------------------------------ convergence-v1 lane reviews

@pytest.mark.parametrize("review, status", [({"exit": 1}, "UNAVAILABLE"), (GARBAGE, "INVALID_RESULT")])
def test_lane_review_only_reruns_the_lane_review_on_the_named_route(env, review, status):
    _start(env, executor=EXECUTOR, convergence_reviewer=[review])
    env.office("dispatch", "T1", check=0)
    assert _gates(env, "convergence_review")[0]["review_status"] == status
    executors = _executor_calls(env)
    reviewer = _reviewer(env)
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    code, out = env.office("review", "L-T1", "--as", reviewer)
    assert code == 0 and "no executor launched" in out and "no round spent" in out and reviewer in out, out
    gates = _gates(env, "convergence_review")
    assert [(g["round"], g["review_status"]) for g in gates] == [(1, status), (1, "COMPLETED")], gates
    assert gates[1]["verdict"] == "APPROVED" and _scope(env, "L-T1")["status"] == "approved"
    assert _executor_calls(env) == executors
    assert _pin(env)["as"] == reviewer and _triples(env)[-1] == reviewer


@pytest.mark.dispatched("_lane_unavailable")
def test_lane_review_only_without_as_excludes_the_routes_already_tried(env):
    _lane_unavailable(env)
    tried = {r["triple"] for r in _q(env, "SELECT triple FROM dispatches WHERE role='code_reviewer'")}
    assert tried
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    code, out = env.office("review", "L-T1:convergence")
    assert code == 0 and "next fallback reviewer route" in out, out
    payloads = [json.loads(r["payload_json"]) for r in _q(env, "SELECT payload_json FROM outbox WHERE kind='convergence_review'")]
    assert set(payloads[-1]["exclude_routes"]) == tried, payloads
    assert _pin(env) is None
    assert _last_triple(env) not in tried and _scope(env, "L-T1")["status"] == "approved", _triples(env)


@pytest.mark.dispatched("_lane_unavailable")
def test_lane_review_only_keeps_a_pinned_reviewer_until_as_re_pins_it(env):
    _lane_unavailable(env)
    first = _reviewer(env)
    con = env.con()
    con.execute("UPDATE tasks SET review_override_json=? WHERE id='T1'",
                (json.dumps({"as": first, "cli": None, "external": False, "by": "user"}),))
    con.commit()
    env.script(convergence_reviewer=[GARBAGE])
    code, out = env.office("review", "L-T1")
    assert code == 0 and "pinned by the user and kept" in out, out
    assert _pin(env)["as"] == first and _triples(env)[-1] == first
    assert "exclude_routes" not in json.loads(
        _q(env, "SELECT payload_json FROM outbox WHERE kind='convergence_review'")[-1]["payload_json"])
    other = "claude/claude-opus-5-5@high" if first.startswith("codex") else "codex/gpt-6-luna@xhigh"
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    env.office("review", "L-T1", "--as", other, check=0)
    assert _pin(env)["as"] == other and _triples(env)[-1] == other and _scope(env, "L-T1")["status"] == "approved"


@pytest.mark.dispatched("_lane_garbage")
def test_lane_review_only_spends_no_round_when_the_rerun_is_a_recheck(env):
    _lane_garbage(env)
    env.script(convergence_reviewer=[{"reply": recheck(finding("F1"))}])
    env.office("review", "L-T1", "--as", _reviewer(env), check=0)
    gates = _gates(env, "convergence_review")
    assert [(g["round"], g["review_status"]) for g in gates] == [(1, "INVALID_RESULT"), (1, "COMPLETED")], gates
    assert int(_scope(env, "L-T1")["round"]) == 2


def test_lane_review_only_refusals(env):
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    code, out = env.office("review", "L-T1", "--as", _reviewer(env))
    assert code == 4 and "nothing-to-review" in out, out  # approved: nothing returned no verdict
    code, out = env.office("review", "L-T9")
    assert code == 2 and "unknown-scope" in out, out
    code, out = env.office("review", "L-T1:bogus")
    assert code == 2 and "bad-review-target" in out, out
    code, out = env.office("review", "T1", "--as", _reviewer(env))
    assert code == 2 and "bad-review-target" in out and "L-" in out, out
    code, out = env.office("review", "L-T1", "--cli", "echo hi")
    assert code == 2 and "invalid-override" in out, out
    code, out = env.office("review", "L-T1", "--as", _reviewer(env), env={"OFFICE_DISPATCH_ID": "D123"})
    assert code == 4 and "worker-cannot-review" in out, out


@pytest.mark.dispatched("_lane_unavailable")
def test_lane_next_text_names_the_fallback_reviewer_and_the_orchestrator_before_any_waiver(env):
    _lane_unavailable(env)
    nxt = _status(env)["next"]
    assert nxt.index("office review L-T1:convergence [--as") < nxt.index("--report") < nxt.index("waiver"), nxt


# ------------------------------------------------------------------ guards, validation and double runs

MANUAL = {"OFFICE_JOBS": "manual"}  # queue the review, do not run it


@pytest.mark.dispatched("_lane_unavailable")
def test_the_same_lane_review_only_command_twice_queues_one_review(env):
    _lane_unavailable(env)
    code, out = env.office("review", "L-T1", "--as", _reviewer(env), env=MANUAL)
    assert code == 0, out
    code, out = env.office("review", "L-T1", "--as", _reviewer(env), env=MANUAL)
    assert code == 4 and "nothing-to-review" in out, out
    assert len(_gates(env, "convergence_review")) == 2


def test_a_task_id_under_convergence_points_to_its_lane(env):
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    report = env.tmp / "r.txt"
    report.write_text(APPROVED)
    code, out = env.office("review", "T1", "--report", str(report))
    assert code == 2 and "bad-review-target" in out and "L-T1:convergence --report" in out, out
    code, out = env.office("review", "l-t1", "--as", _reviewer(env))  # a lane id in any case is a lane
    assert code == 4 and "nothing-to-review" in out, out
    code, out = env.office("review", "T1:convergence")
    assert code == 2 and "bad-review-target" in out, out


@pytest.mark.parametrize("role_env", [{"OFFICE_ROLE": "reviewer"}, {"OFFICE_DISPATCH_ID": "D123"}])
@pytest.mark.dispatched("_lane_unavailable")
def test_a_reviewer_or_worker_session_cannot_review_a_lane_for_the_orchestrator(env, tmp_path, role_env):
    _lane_unavailable(env)
    report = tmp_path / "review.txt"
    report.write_text(APPROVED)
    code, out = env.office("review", "L-T1:convergence", "--report", str(report), env=role_env)
    assert code == 4 and "worker-cannot-review" in out, out
    assert _scope(env, "L-T1")["status"] == "unavailable"


def test_a_lane_review_only_on_the_named_route_never_resumes_the_earlier_reviewer(env):
    # Round 1 completed on route A; round 2's review returned no verdict. --as B must run on B, not resume A.
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(3)]
    _start(env, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": recheck(finding("F1"))}, {"exit": 1}])
    env.office("dispatch", "T1", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    assert [g["review_status"] for g in _gates(env, "convergence_review")][:1] == ["COMPLETED"]
    first = _triples(env)[0]
    other = "claude/claude-opus-5-5@high" if first.startswith("codex") else "codex/gpt-6-luna@xhigh"
    assert _gates(env, "convergence_review")[-1]["review_status"] == "UNAVAILABLE"
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    env.office("review", "L-T1", "--as", other, check=0)
    assert _triples(env)[-1] == other, _triples(env)


def test_a_visual_review_only_takes_the_next_fallback_route_without_a_user_pin(env, monkeypatch, tmp_path):
    # _fake_capture patches this process, and an agy executor's submit runs the visual job in a real one. Hide the
    # Gemini 4 Neon executor (an L/XL slate rung) but keep the other agy rows: the spare Flash vision route below needs them.
    from office import candidates
    seed_rows = candidates.catalog_rows
    monkeypatch.setattr(candidates, "catalog_rows", lambda: [
        {**r, "dispatchable": False} if r.get("model_id") == "gemini-4-neon" else r for r in seed_rows()])
    _fake_capture(monkeypatch, tmp_path)
    # The first round tries every eligible vision route but one. Flash was that spare route; it is retired by a
    # shipped deny (2026-11-19), so the user lifts it back to neutral to keep a next fallback to take.
    env.office("route", "neutral", "agy/gemini-3.8-flash", "--wildcard", "--role", "visual_reviewer")
    _start(env, plan=PLAN_VISUAL, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED}],
           visual_reviewer=[{"exit": 1}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    assert _gates(env, "visual")[0]["review_status"] == "UNAVAILABLE"
    # Review attempts only: a vision conformance probe (kind='conformance') is not a failed review of this revision.
    tried = {r["triple"] for r in _q(env, "SELECT triple FROM dispatches WHERE role='visual_reviewer' AND kind='reviewer'")}
    env.script(visual_reviewer=[{"reply": "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | the page renders its content\n" + APPROVED}])
    code, out = env.office("review", "L-T1:visual", env=MANUAL)
    assert code == 0 and "visual review re-run" in out and "next fallback reviewer route" in out, out
    assert _pin(env) is None
    payload = json.loads(_q(env, "SELECT payload_json FROM outbox WHERE kind='lane_visual'")[-1]["payload_json"])
    assert set(payload["exclude_routes"]) == tried and "review_override" not in payload
    assert [g["kind"] for g in _gates(env, "visual")] == ["visual", "visual"] and len(_gates(env, "convergence_review")) == 1
    env.office("resume", check=0)  # the queued re-run starts as the visual reviewer
    assert _scope(env, "L-T1")["status"] == "approved", _triples(env, "visual_reviewer")
    # Since #912 every eligible vision route qualifies, not just the first four. The Engineering Index scores and
    # Haiku 5.5 high's probe leave the failed round with 13 attempts and no untried route, so nothing qualifies away
    # from the tried set: the re-run goes back to the routing order (the routes tried before may have recovered) and runs.
    reran = [r["triple"] for r in _q(env, "SELECT triple FROM dispatches WHERE role='visual_reviewer' AND kind='reviewer' "
                                          "ORDER BY started_at")]
    assert len(reran) > len(tried) and reran[-1] in tried, reran


def test_a_declared_visual_reviewer_is_the_users_own_allow_and_runs_the_rerun(env, monkeypatch, tmp_path):
    env.hide_agy = True  # _fake_capture patches this process; an agy executor's submit would run the visual job elsewhere
    """A declared visual route needs only a vision launch profile (no routed capability proof): `--as` re-runs on it."""
    _fake_capture(monkeypatch, tmp_path)
    _start(env, plan=PLAN_VISUAL, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED}],
           visual_reviewer=[{"exit": 1}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    assert _gates(env, "visual")[0]["review_status"] == "UNAVAILABLE"
    code, out = env.office("review", "L-T1:visual", "--as", _reviewer(env))
    assert code == 0 and f"reviewer {_reviewer(env)}" in out, out
    assert _pin(env)["as"] == _reviewer(env)


BUILDER_ONLY = "kilo/some-model@high"  # a harness with no reviewer launch profile


def test_the_builder_only_example_has_no_reviewer_profile():
    """The three refusal tests below need a harness that cannot review; keep the example honest."""
    from office import adapters
    kilo = adapters.load_all()["kilo"]
    assert "reviewer" not in (kilo.get("office_profiles") or {}) and not kilo.get("reviewer_readonly_args")


@pytest.mark.dispatched("_lane_unavailable")
def test_a_lane_review_only_refuses_a_route_that_cannot_review_before_it_pins_anything(env):
    _lane_unavailable(env)
    code, out = env.office("review", "L-T1", "--as", BUILDER_ONLY)
    assert code == 4 and "capability-missing" in out, out
    assert _pin(env) is None and len(_gates(env, "convergence_review")) == 1


@pytest.mark.dispatched("_lane_unavailable")
def test_a_lane_id_in_any_case_records_the_orchestrators_review(env, tmp_path):
    _lane_unavailable(env)
    report = tmp_path / "r.txt"
    report.write_text(APPROVED)
    env.office("review", "l-t1:convergence", "--report", str(report), check=0)
    assert _scope(env, "L-T1")["status"] == "approved"


def _hint(env, gate_id):
    from office import gates
    con = env.con()
    try:
        return gates._review_only_hint(con, {"gate_id": gate_id})
    finally:
        con.close()


@pytest.mark.dispatched("_lane_garbage")
def test_the_reprompt_failure_hint_names_the_lane_gate_to_re_review(env):
    _lane_garbage(env)
    gid = _gates(env, "convergence_review")[0]["id"]
    assert _hint(env, gid).startswith("office review L-T1:convergence --as <harness>/<model>")


def _round_two_unavailable(env):
    """Round 1 completed (RECHECK) on route A; the round-2 review of the repaired lane returned no verdict."""
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(3)]
    _start(env, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": recheck(finding("F1"))}, {"exit": 1}])
    env.office("dispatch", "T1", check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    assert [g["review_status"] for g in _gates(env, "convergence_review")][0] == "COMPLETED"
    assert _gates(env, "convergence_review")[-1]["review_status"] == "UNAVAILABLE"


def _spy_resume(monkeypatch):
    from office import gates
    real, seen = gates.run_reviewer, []

    def spy(con, run, gate, role, brief, **kw):
        seen.append(kw.get("resume_from"))
        return real(con, run, gate, role, brief, **kw)

    monkeypatch.setattr(gates, "run_reviewer", spy)
    return seen


def test_a_lane_review_only_without_as_never_resumes_the_earlier_reviewer(env, monkeypatch):
    _round_two_unavailable(env)
    seen = _spy_resume(monkeypatch)
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    env.office("review", "L-T1", check=0)
    assert seen == [None], seen
    assert _scope(env, "L-T1")["status"] == "approved"


def test_a_pinned_reviewer_that_is_unchanged_keeps_resuming_its_session_across_rounds(env, monkeypatch):
    env.hide_agy = True  # the resume spy patches this process; an agy executor's submit would run the review elsewhere
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(3)]
    _start(env, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": recheck(finding("F1"))}])
    env.office("dispatch", "T1", "--review-as", _reviewer_name(), check=0)
    seen = _spy_resume(monkeypatch)
    env.office("rerun", "T1", "--fresh", check=0)
    assert seen and seen[-1] is not None, seen  # a normal pinned round resumes; only a review-only re-run does not


def test_a_re_pin_to_another_route_is_honored_over_resuming_the_earlier_reviewer(env):
    adds = [GOOD_ADD + f"# r{i}\n" for i in range(3)]
    _start(env, executor=[{"write": {"calc.py": a}, "submit": True} for a in adds],
           convergence_reviewer=[{"reply": recheck(finding("F1"))}, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    first = _triples(env)[0]
    other = "claude/claude-opus-5-5@high" if first.startswith("codex") else "codex/gpt-6-luna@xhigh"
    env.office("rerun", "T1", "--fresh", "--review-as", other, check=0)
    assert _triples(env)[-1] == other, _triples(env)


def test_a_pinned_lane_review_only_rerun_never_resumes_the_earlier_reviewer(env, monkeypatch):
    _round_two_unavailable(env)
    first = _triples(env)[0]
    con = env.con()
    con.execute("UPDATE tasks SET review_override_json=? WHERE id='T1'",
                (json.dumps({"as": first, "cli": None, "external": False, "by": "user"}),))
    con.commit()
    seen = _spy_resume(monkeypatch)
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    env.office("review", "L-T1", check=0)
    assert seen == [None], seen
    assert _pin(env)["as"] == first


@pytest.mark.dispatched("_lane_unavailable")
def test_a_lane_fallback_and_review_only_refuse_a_terminal_run(env, tmp_path):
    from office import convergence, gates, state
    _lane_unavailable(env)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    con.execute("UPDATE runs SET phase='abandoned'")
    con.commit()
    report = tmp_path / "r.txt"
    report.write_text(APPROVED)
    for call in (lambda: convergence.fallback_review(con, run, "L-T1:convergence", report, inspected=[]),
                 lambda: gates.review_only(con, run, "L-T1")):
        with pytest.raises(state.Refused) as err:
            call()
        assert err.value.category == "run-terminal"
    assert len(_gates(env, "convergence_review")) == 1 and _scope(env, "L-T1")["status"] == "unavailable"


def test_rerun_review_as_needs_a_mode_when_the_task_is_not_blocked_on_its_review(env):
    approved_run(env)
    code, out = env.office("rerun", "T1", "--review-as", _reviewer_name())
    assert code == 2 and "rerun-mode" in out, out
    assert _pin(env) is None and not _executor_calls(env)


def test_rerun_validates_the_review_route_before_it_pins_anything(env):
    approved_run(env)
    code, out = env.office("rerun", "T1", "--fresh", "--review-as", BUILDER_ONLY)
    assert code == 4 and "capability-missing" in out, out
    assert _pin(env) is None


def _reviewer_name():
    return "claude/claude-opus-5-5@high"


# ------------------------------------------------------------------ the re-prompt's pane identity fence

def _reprompt(env, monkeypatch, fence, *, in_fence=(), gate_id=None, pane_id="w1:p7", landed="landed"):
    from office import dispatch, gates, review_parse, state
    monkeypatch.setattr(gates, "_agent_alive", lambda name: True)
    sent = []
    monkeypatch.setattr(dispatch, "submit_prompt",
                        lambda name, text, *, pane=None, guard=None, max_enter_tries=None: sent.append((name, text, pane, bool(in_fence), max_enter_tries)) or landed)
    monkeypatch.setattr(dispatch, "fenced_pane", fence)
    monkeypatch.setenv("OFFICE_REVIEW_REPROMPT_WAIT", "0")
    monkeypatch.setenv("OFFICE_REVIEW_REPROMPT_POLL", "0")
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        run = {**run, "gates": {"review_reprompt_max": 1}}
        d = {"id": "D1", "launcher": "herdr", "pane_id": pane_id, "role": "code_reviewer", "task_id": "T1",
             "harness": "codex", "triple": "codex/test@high", "gate_id": gate_id}
        got = gates._reprompt_until_valid(con, run, d, env.tmp, env.tmp / "reply.txt", review_parse.parse(""),
                                          plan_review=False, visual=False)
        events = [r["summary"] for r in con.execute("SELECT summary FROM events WHERE kind='review.reprompt'")]
    finally:
        con.close()
    return sent, got, events


def test_the_review_reprompt_is_sent_only_inside_the_pane_identity_fence(env, monkeypatch):
    import contextlib
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED}])
    entered = []

    inside = []

    @contextlib.contextmanager
    def fence(run, d):
        entered.append(d["id"])
        inside.append(True)
        try:
            yield "FENCED:p9"
        finally:
            inside.clear()

    sent, _, events = _reprompt(env, monkeypatch, fence, in_fence=inside)
    assert entered == ["D1"] and len(sent) == 1 and sent[0][2] == "FENCED:p9" and sent[0][3] is True
    assert sent[0][4] == 1, "codex reviewer recovery must be bounded to 1 Enter"
    assert events and "re-prompted 1/1" in events[0]


def test_a_pane_that_is_not_the_reviewers_is_never_prompted(env, monkeypatch):
    import contextlib
    from office import dispatch
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED}])

    @contextlib.contextmanager
    def fence(run, d):
        raise dispatch.PaneMismatch("pane w1:p7 belongs to dispatch D9, not D1")
        yield

    sent, (_, _, reason), events = _reprompt(env, monkeypatch, fence)
    assert sent == []
    assert "belongs to dispatch D9" in reason and "Office did not re-prompt it" in reason and "office resume" in reason, reason
    assert events and "re-prompt refused" in events[0]


def _fenced(run, d):
    import contextlib

    @contextlib.contextmanager
    def fence():
        yield d["pane_id"]
    return fence()


@pytest.mark.dispatched("_lane_garbage")
def test_a_reprompt_that_stays_unsubmitted_names_the_review_only_command(env, monkeypatch):
    _lane_garbage(env)
    gid = _gates(env, "convergence_review")[0]["id"]
    sent, (_, _, reason), _ = _reprompt(env, monkeypatch, _fenced, gate_id=gid, landed="held")
    assert len(sent) == 1 and "typed but unsubmitted" in reason, reason
    assert sent[0][4] == 1, "codex reviewer recovery must be bounded to 1 Enter"
    assert "office review L-T1:convergence --as <harness>/<model>" in reason and "waive" not in reason, reason


@pytest.mark.dispatched("_lane_garbage")
def test_a_pane_mismatch_names_the_review_only_command_for_its_gate(env, monkeypatch):
    from office import dispatch
    _lane_garbage(env)
    gid = _gates(env, "convergence_review")[0]["id"]

    def refuse(run, d):
        raise dispatch.PaneMismatch("pane w1:p7 belongs to dispatch D9, not D1")

    sent, (_, _, reason), _ = _reprompt(env, monkeypatch, refuse, gate_id=gid)
    assert sent == [] and "office review L-T1:convergence --as <harness>/<model>" in reason, reason


@pytest.mark.parametrize("snapshot", [
    ({}, {}),
    ({"agent": "claude"}, {}),
    ({"agent": {}}, {}),
    ({"agent": "claude"}, {"name": "someone-else", "pane_id": "w1:p7", "agent": "claude"}),
    ({"agent": "claude"}, {"name": "office-D1", "pane_id": "w1:p9", "agent": "claude"}),
], ids=["empty", "kind-only", "empty-agent", "other-name", "other-pane"])
def test_an_empty_or_partial_herdr_report_never_receives_the_review_reprompt(env, monkeypatch, snapshot):
    from office import dispatch
    monkeypatch.setattr(dispatch, "pane_snapshot", lambda *a, **k: snapshot)
    monkeypatch.setattr(dispatch, "herdr_agent_name", lambda _id: "office-D1")
    _start(env, executor=EXECUTOR, convergence_reviewer=[GARBAGE])
    env.office("dispatch", "T1", check=0)
    gid = _gates(env, "convergence_review")[0]["id"]
    sent, (_, _, reason), events = _reprompt(env, monkeypatch, dispatch.fenced_pane, gate_id=gid)
    assert sent == [] and "Office did not re-prompt it" in reason, reason
    assert "office review L-T1:convergence --as <harness>/<model>" in reason, reason
    assert events and "re-prompt refused" in events[0]


def test_a_reviewer_with_no_recorded_pane_is_not_prompted(env, monkeypatch):
    entered = []

    def fence(run, d):
        entered.append(d)
        return _fenced(run, d)

    _start(env, executor=EXECUTOR, convergence_reviewer=[GARBAGE])
    sent, _, _ = _reprompt(env, monkeypatch, fence, pane_id=None)
    assert sent == [] and entered == []


# ------------------------------------------------------------------ prefer_not gives way when it is the only route

LUNA = {"harness": "codex", "model_id": "luna", "effort": "high"}


def _only_code_reviewer(env, entry):
    """A user policy under which `entry` is the only code reviewer route: the strict seed is the whole review order (#837)."""
    (env.tmp / "user-config.yaml").write_text(json.dumps(
        {"roles": {"code_reviewer": {"preferred_seed": [entry]}},
         "routing": {"user_policy": {"strict_allow_roles": ["code_reviewer"]}}}))


def test_a_lane_review_only_gives_way_to_the_one_route_it_tried_and_pins_nothing(env):
    from office import candidates, state
    _only_code_reviewer(env, LUNA)
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"exit": 1}])
    env.office("dispatch", "T1", check=0)
    assert [(g["round"], g["review_status"]) for g in _gates(env, "convergence_review")] == [(1, "UNAVAILABLE")]
    executors = _executor_calls(env)
    tried_triples = {r["triple"] for r in _q(env, "SELECT triple FROM dispatches WHERE role='code_reviewer'")}
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        # the fixture: with the tried route out, no code reviewer route qualifies
        left = candidates.route_role(con, state.pinned_config(run), run, "code_reviewer", exclude=tried_triples,
                                     probe=False)
    finally:
        con.close()
    assert left.get("status") != "selected", left
    (tried,) = tried_triples
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    code, out = env.office("review", "L-T1:convergence", check=0)
    assert code == 0, out
    assert [g["review_status"] for g in _gates(env, "convergence_review")] == ["UNAVAILABLE", "COMPLETED"], out
    # the failed round re-dispatched once on a fresh chain, where the one route is eligible again (A7), then the re-run
    assert [r["triple"] for r in _q(env, "SELECT triple FROM dispatches WHERE role='code_reviewer' ORDER BY started_at")] \
        == [tried, tried, tried], ("the failed round ran its one route twice (the spent chain, then the redispatch's fresh "
                                   "chain), and the re-run starts on the route that round used")
    assert _executor_calls(env) == executors
    assert _scope(env, "L-T1")["status"] == "approved"
    assert _pin(env) is None
    payload = json.loads(_q(env, "SELECT payload_json FROM outbox WHERE kind='convergence_review' ORDER BY rowid")[-1]["payload_json"])
    assert payload["exclude_routes"] == [tried] and "review_override" not in payload, payload


# ------------------------------------------------------------------ #1139: EVIDENCE_BLOCKED by a reviewer or subagent failure

def test_lane_review_only_re_runs_a_lane_blocked_by_a_failed_subagent(env, monkeypatch):
    from office import contract, gates as gate_engine
    from test_issue809_self_review_subagents import _s_run, _subagent_gates, fund_every_gear
    fund_every_gear()
    real = gate_engine.run_reviewer
    broken = {"on": True}

    def failing(con, run, gate, role, brief, **kw):
        if broken["on"] and "runtime self-review subagent" in brief:
            return {"status": contract.UNAVAILABLE, "verdict": None, "parsed": None, "summary": "no route"}
        return real(con, run, gate, role, brief, **kw)

    monkeypatch.setattr(gate_engine, "run_reviewer", failing)
    _s_run(env)
    (conv,) = _gates(env, "convergence_review")
    assert conv["review_status"] == "EVIDENCE_BLOCKED", "the subagent failure blocked the lane"
    broken["on"] = False
    env.script(code_reviewer=[{"reply": APPROVED}], convergence_reviewer=[{"reply": APPROVED}])
    code, out = env.office("review", "L-T1")
    assert code == 0 and "review re-run" in out and "no round spent" in out, out
    last = _gates(env, "convergence_review")[-1]
    assert last["review_status"] == "COMPLETED", (last["summary"], [g["review_status"] for g in _subagent_gates(env)])
    assert _scope(env, "L-T1")["status"] == "approved"
    assert {g["review_status"] for g in _subagent_gates(env)} >= {"COMPLETED"}


def test_lane_review_only_refuses_an_evidence_block_that_is_no_reviewer_failure(env):
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    con = env.con()
    con.execute("UPDATE gates SET review_status='EVIDENCE_BLOCKED', verdict=NULL, summary='no accepted revision' "
                "WHERE kind='convergence_review'")
    con.commit()
    code, out = env.office("review", "L-T1")
    assert code == 4 and "nothing-to-review" in out, out
