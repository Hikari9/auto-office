"""#1516: a reviewer that ended with no reply file and no reply text is a failed launch. Office sends the ended session
no re-prompt, drops its route for the gate and runs the next route; a reviewer that wrote an unreadable reply into a
live session is still re-prompted. Scripted fake harnesses; no real agent runs.
"""
from __future__ import annotations

import json

import pytest

from office import gates
from test_convergence_contract import APPROVED, _start
from test_review_reroute import EXECUTOR, _q
from tests import portable_db  # noqa: E402

EMPTY = {"reply": ""}


def _reviewers(env):
    return _q(env, "SELECT id, triple, harness, route_json FROM dispatches WHERE role='code_reviewer' ORDER BY started_at")


def test_an_ended_reviewer_with_an_empty_reply_is_not_reprompted_and_the_next_route_runs(env, monkeypatch):
    env.hide_agy = True  # the spy reaches only review jobs that run in this process
    reprompts = []
    real = gates._reprompt_until_valid
    monkeypatch.setattr(gates, "_reprompt_until_valid", lambda *a, **k: reprompts.append(a[2]["id"]) or real(*a, **k))
    _start(env, executor=EXECUTOR, convergence_reviewer=[EMPTY, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    first, second = _reviewers(env)[:2]
    assert first["triple"] != second["triple"]
    assert not reprompts and not _q(env, "SELECT 1 FROM events WHERE kind='review.reprompt'")
    failure = json.loads(first["route_json"])["review_attempt"]["failure"]
    assert failure["class"] == "silent" and "not re-prompted" in failure["reason"], failure
    assert first["triple"] in gates.route_exclusions([{"triple": first["triple"], "harness": first["harness"],
                                                       "failure": failure}]), "the route is dropped for the gate"
    (empty,) = _q(env, "SELECT * FROM events WHERE kind='review.empty_reply'")
    assert empty["dispatch_id"] == first["id"]
    gate = _q(env, "SELECT status, review_status FROM gates WHERE kind='convergence_review'")[-1]
    assert gate["status"] == "done" and gate["review_status"] == "COMPLETED", "the gate does not stay running"


def test_an_unparseable_reply_still_goes_to_the_reprompt_loop(env, monkeypatch):
    env.hide_agy = True
    reprompts = []
    real = gates._reprompt_until_valid
    monkeypatch.setattr(gates, "_reprompt_until_valid", lambda *a, **k: reprompts.append(a[2]["id"]) or real(*a, **k))
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": "looks fine to me"}, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    assert reprompts and reprompts[0] == _reviewers(env)[0]["id"]
    assert not _q(env, "SELECT 1 FROM events WHERE kind='review.empty_reply'")


# ------------------------------------------------------------------ the settle, unit tier

class _Parsed:
    valid, errors, verdict, coverage_only = False, ["no reply file"], None, False


@pytest.fixture
def settle(tmp_path, monkeypatch):
    """_settle_review for one ended pane reviewer with no reply, every outside effect recorded."""
    from office import contract, db, dispatch, state
    con = db.connect(tmp_path / "runs.db")
    portable_db.foreign_keys_off(con)
    ddir = tmp_path / "D1"
    ddir.mkdir()
    con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, created_at) VALUES('G1','R1','lane',"
                "'convergence_review','k','running','2026-01-01')")
    con.execute("INSERT INTO dispatches(id, run_id, gate_id, kind, role, triple, harness, launcher, pane_id, status, "
                "terminal_classification, ended_at, route_json, started_at) VALUES('D1','R1','G1','reviewer',"
                "'code_reviewer','codex@1/luna@high','codex','herdr','w1:p1','exited','success','2026-01-01','{}',"
                "'2026-01-01')")
    run = {"id": "R1", "office_version": "3.1", "repo_root": str(tmp_path)}
    seen = {"reprompt": 0, "reclaimed": []}
    monkeypatch.setattr(contract, "is_convergence", lambda run_: True)
    monkeypatch.setattr(gates, "_reprompt_until_valid", lambda *a, **k: seen.__setitem__("reprompt", seen["reprompt"] + 1)
                        or ("", _Parsed(), "attention"))
    monkeypatch.setattr(dispatch, "reclaim_pane", lambda run_, did, **kw: seen["reclaimed"].append(did) or "closed")
    monkeypatch.setattr(dispatch, "backfill_session", lambda *a, **k: None)
    monkeypatch.setattr(dispatch, "was_revoked", lambda *a, **k: False)
    monkeypatch.setattr(gates, "_note_headless_reviewer", lambda *a, **k: None)
    monkeypatch.setattr(gates, "_reviewer_pane_terminal_without_reply", lambda *a, **k: None)
    monkeypatch.setattr(gates, "_pane_quota_wall", lambda *a, **k: None)
    monkeypatch.setattr(gates, "_log_text", lambda *a, **k: "")
    monkeypatch.setattr(state, "get_run", lambda con_, rid: run)

    def go(*, pinned=False, attempts=()):
        a = gates._Attempt(run=run, gate={"id": "G1", "task_id": None, "scope": "L-T1"}, role="code_reviewer",
                           plan_review=False, visual=False, profile_kind="reviewer", screenshots=[],
                           triple="codex@1/luna@high", dispatch_id="D1", pinned=pinned, cooled_pin=None, failures=[],
                           attempts=list(attempts), producer=None, ddir=ddir, drop_cwd=tmp_path)
        return gates._settle_review(con, a, guard=None, before=None, snapshot=None)
    yield go, con, ddir, seen
    con.close()


def _failure(con):
    return json.loads(con.execute("SELECT route_json FROM dispatches WHERE id='D1'").fetchone()[0])["review_attempt"]["failure"]


def test_settle_records_a_route_failure_closes_the_pane_and_sends_no_reprompt(settle):
    go, con, ddir, seen = settle
    outcome, step = go()
    assert outcome is None and step["dispatch_id"] == "D1", "the next route runs"
    assert seen["reprompt"] == 0 and seen["reclaimed"] == ["D1"]
    assert _failure(con)["class"] == "silent" and not _failure(con).get("harness_wide"), "one silence drops one route"


def test_a_pinned_reviewer_that_ended_empty_ends_the_gate_unavailable_with_its_pin_failed(settle):
    go, con, ddir, seen = settle
    outcome, step = go(pinned=True)
    assert step is None and outcome.get("exhausted") and seen["reprompt"] == 0
    assert _failure(con)["class"] in gates.ROUTE_FAILURE_CLASSES, "_failed_pin drops the pin on the next attempt"


def test_a_pointer_that_never_landed_retries_the_same_route_once_only(settle):
    go, con, ddir, seen = settle
    (ddir / "launch.json").write_text(json.dumps({"retry_same_route": "held-pointer"}))
    outcome, step = go()
    assert step and "launch pointer never landed" in step["reason"] and _failure(con)["class"] == "pointer"
    con.execute("UPDATE dispatches SET route_json='{}' WHERE id='D1'")
    retried = [{"triple": "codex@1/luna@high", "failure": {"class": "pointer", "reason": "x"}}]
    outcome, step = go(attempts=retried)
    assert step and _failure(con)["class"] == "silent", "the second empty reply on that route falls back"
    assert seen["reprompt"] == 0


def test_a_canary_failure_left_by_the_supervise_job_is_a_launch_failure(settle):
    go, con, ddir, seen = settle
    (ddir / gates.CANARY_FAILED).write_text("codex@1/luna@high: canary: reviewer never acknowledged its brief (x)")
    outcome, step = go()
    assert step and "canary" in step["reason"] and _failure(con)["class"] == "launch"
    assert seen["reprompt"] == 0 and seen["reclaimed"] == ["D1"]
    assert not con.execute("SELECT 1 FROM events WHERE kind='review.empty_reply'").fetchone()


# ------------------------------------------------------------------ an attempt into a gate a re-pin superseded

def test_an_attempt_queued_before_a_re_pin_never_launches_or_reopens_the_superseded_gate(tmp_path, monkeypatch):
    from office import candidates, db, routing, state
    con = db.connect(tmp_path / "runs.db")
    portable_db.foreign_keys_off(con)
    con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, created_at) VALUES('G1','R1','plan',"
                "'plan_review','plan:1','stale','2026-01-01')")
    run = {"id": "R1", "gates": {}, "office_version": "3.1", "repo_root": str(tmp_path)}
    cand = {"harness": "codex", "adapter_id": "codex", "model_id": "m", "invocation_model_id": "m", "effort": "high"}
    monkeypatch.setattr(state, "get_run", lambda con_, rid: run)
    monkeypatch.setattr(gates, "reviewer_pin", lambda *a, **k: None)
    monkeypatch.setattr(gates, "stored_review_pin", lambda *a, **k: None)
    monkeypatch.setattr(gates, "_producer_route", lambda *a: None)
    monkeypatch.setattr(candidates, "route_role", lambda *a, **k: {
        "status": "selected", "candidate": cand, "selected": routing.candidate_id(cand), "selection_disclosure": {}})
    monkeypatch.setattr(gates, "_reviewer_dispatch", lambda *a, **k: pytest.fail("no reviewer launches into a closed gate"))
    gate = {"id": "G1", "task_id": None, "scope": None}
    try:
        outcome, step = gates._review_attempt(con, run, gate, "plan_reviewer", "ROLE x", cwd=tmp_path, plan_review=True,
                                              visual=False, images=None, include_dirs=None, exclude=None, kind=None,
                                              resume_from=None, prefer_not=None, epoch=0)
        assert outcome is None and step == {"closed": "stale"}
        assert con.execute("SELECT status FROM gates WHERE id='G1'").fetchone()[0] == "stale"
        concluded = gates._conclude_attempt(con, run, gate, {"kind": "plan_review", "payload": {}}, outcome, step)
        assert concluded["fallback_queued"] and concluded["skipped"] == "stale", "the caller ingests nothing"
    finally:
        con.close()


class TestSettleRejectsUnprovenLaunches:
    """The settle's launch-failure rules (#1516 F2, F5, F6, F8): no verdict without proof the reviewer took its brief,
    the held-pointer retry before any fallback, and a harness ruled out only for a wall or repeated silence."""

    @pytest.mark.parametrize("launcher, spec", [("herdr", {}), ("herdr", {"supervisor": "pane"}), ("process", {}),
                                               ("sync", {}), ("hc", {"supervisor": "pane"}), ("external", {"external": True})])
    def test_a_valid_verdict_without_the_nonce_is_a_failed_launch_in_every_form(self, settle, launcher, spec):
        go, con, ddir, seen = settle
        con.execute("UPDATE dispatches SET launcher=? WHERE id='D1'", (launcher,))
        (ddir / "launch.json").write_text(json.dumps(spec))
        (ddir / gates.CANARY_RECORD).write_text(json.dumps({"nonce": "0123456789abcdef", "launched_at": 0}))
        (ddir / "reply.txt").write_text("VERDICT: APPROVED\nNEXT proceed\n")
        outcome, step = go()
        assert outcome is None and step and "never acknowledged its brief" in step["reason"], (outcome, step)
        assert _failure(con)["class"] == "launch" and seen["reprompt"] == 0
        assert con.execute("SELECT 1 FROM events WHERE kind='review.canary_failed'").fetchone()
        con.execute("UPDATE dispatches SET route_json='{}' WHERE id='D1'")
        (ddir / "reply.txt").write_text("0123456789abcdef\nVERDICT: APPROVED\nNEXT proceed\n")
        outcome, step = go()
        assert step is None and outcome["verdict"] in ("APPROVED", "PASS"), "the nonce line acknowledges; the verdict stands"

    def test_a_valid_verdict_with_no_canary_record_is_a_failed_launch(self, settle):
        """F8: no canary.json means nothing proves the reviewer took its brief, so its verdict is not accepted."""
        go, con, ddir, seen = settle
        assert not (ddir / gates.CANARY_RECORD).exists()
        (ddir / "reply.txt").write_text("VERDICT: APPROVED\nNEXT proceed\n")
        outcome, step = go()
        assert outcome is None and step and "no startup-check record" in step["reason"], (outcome, step)
        assert _failure(con)["class"] == "launch" and seen["reprompt"] == 0

    def test_a_live_held_pointer_that_fails_its_canary_retries_the_same_route_once_then_falls_back(self, settle):
        """F5: a held-pointer launch still live when its canary expired gets the one #790 same-route retry (pointer class,
        no route failure counted) before the launch-class fallback."""
        go, con, ddir, seen = settle
        (ddir / "launch.json").write_text(json.dumps({"retry_same_route": "held-pointer"}))
        (ddir / gates.CANARY_FAILED).write_text("codex@1/luna@high: canary: reviewer never acknowledged its brief")
        outcome, step = go()
        assert outcome is None and step and "launch pointer never landed" in step["reason"]
        assert _failure(con)["class"] == "pointer" and gates.pointer_retried_on(
            [{"triple": "codex@1/luna@high", "failure": _failure(con)}], "codex@1/luna@high")
        con.execute("UPDATE dispatches SET route_json='{}' WHERE id='D1'")
        retried = [{"triple": "codex@1/luna@high", "failure": {"class": "pointer", "reason": "x"}}]
        outcome, step = go(attempts=retried)
        assert step and "never acknowledged its brief" in step["reason"] and _failure(con)["class"] == "launch"
        assert seen["reprompt"] == 0

    @pytest.mark.parametrize("case", ["single", "quota", "auth", "repeated"])
    def test_only_a_wall_or_repeated_silence_rules_out_the_whole_harness(self, settle, monkeypatch, case):
        """F6: a recognised quota or auth wall, or a second silent route on the same harness, excludes the harness; one
        empty session drops only its own route."""
        go, con, ddir, seen = settle
        log = {"quota": "You've hit your usage limit", "auth": "Not logged in. Please run /login"}.get(case, "")
        monkeypatch.setattr(gates, "_log_text", lambda *a, **k: log if k.get("pane") else "")
        if case in ("quota", "auth"):
            assert (gates._quota_signature if case == "quota" else gates._auth_signature)(log), "a recognised wall"
        earlier = [{"id": "D0", "triple": "codex@1/luna@medium", "harness": "codex",
                    "failure": {"class": "silent", "reason": "x"}}] if case == "repeated" else []
        outcome, step = go(attempts=earlier)
        failure = _failure(con)
        assert step and failure["class"] == "silent"
        excluded = gates.route_exclusions([{"triple": "codex@1/luna@high", "harness": "codex", "failure": failure}])
        assert bool(failure.get("harness_wide")) is (case != "single")
        assert ("harness:codex" in excluded) is (case != "single") and "codex@1/luna@high" in excluded
