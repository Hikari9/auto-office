"""#1516: every reviewer brief carries a per-dispatch nonce. The reviewer acknowledges it by writing it to ack.txt or,
when it cannot write files, printing it alone as its first output line. A reviewer whose launch does not acknowledge in
the canary window is a failed launch: it is stopped, its pane closed, its route recorded as failed for the gate and the
next route runs, with no re-prompt. One code path for every launch form (interactive pane, pane-hosted supervisor,
headless, sync, hc, external), never keyed on the harness.

Unit tier on a scratch database plus scripted end-to-end lane reviews; no real agent runs.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from office import dispatch, gates
from test_reviewer_async_launch import scratch  # noqa: F401  (scratch is a fixture)

# (launcher, launch.json) per launch form; the ack file is the only channel of the forms with no captured output.
FORMS = {
    "pane-agent": ("herdr", {}),
    "pane-supervisor": ("herdr", {"supervisor": "pane"}),
    "headless": ("process", {}),
    "sync": ("sync", {}),
    "hc": ("hc", {"supervisor": "pane"}),
    "external": ("external", {"external": True}),
}
OUTPUT_FORMS = ("pane-supervisor", "headless", "sync", "hc")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _dispatch(con, did, *, harness, launcher="herdr", status="running", ended=False, gate="G1", ddir=None):
    con.execute("INSERT INTO dispatches(id, run_id, gate_id, kind, role, triple, harness, launcher, pane_id, status, "
                "ended_at, route_json, started_at, launched_at, log_path) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (did, "R1", gate, "reviewer", "code_reviewer", f"{harness}@1/m@high", harness, launcher, "w1:p1", status,
                 "2026-01-01T00:00:01+00:00" if ended else None, "{}", "2026-01-01T00:00:00+00:00", _now(),
                 str(ddir / "output.log") if ddir else None))


@pytest.fixture
def canary(scratch, monkeypatch):  # noqa: F811
    con, run, tmp = scratch
    ddir = tmp / "D1"
    ddir.mkdir()
    brief = gates.canary_brief(ddir, "ROLE independent code reviewer\nthe rest of the brief")
    nonce = json.loads((ddir / gates.CANARY_RECORD).read_text())["nonce"]
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0.3")
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_POLL", "0.05")
    closed, stopped = [], []
    monkeypatch.setattr(dispatch, "reclaim_pane", lambda run_, did, **kw: closed.append(did) or "closed")
    monkeypatch.setattr(dispatch, "stop_dispatch", lambda run_, d, **kw: stopped.append(d["id"]) or True)
    return con, run, ddir, brief, nonce, closed, stopped


def _form(con, ddir, form, harness="claude", **kw):
    launcher, spec = FORMS[form]
    (ddir / "launch.json").write_text(json.dumps(spec))
    _dispatch(con, "D1", harness=harness, launcher=launcher, ddir=ddir, **kw)


def test_the_brief_keeps_its_role_line_first_and_asks_for_the_nonce_by_file_or_output(canary):
    con, run, ddir, brief, nonce, *_ = canary
    first, second, third = brief.splitlines()[:3]
    assert first == "ROLE independent code reviewer"
    assert nonce in second and str(ddir / gates.CANARY_ACK) in second and "before anything else" in second
    assert "first line of your output" in third
    assert brief.rstrip().endswith("the rest of the brief")
    other = gates.canary_brief(ddir.parent, "ROLE x")
    assert json.loads((ddir.parent / gates.CANARY_RECORD).read_text())["nonce"] not in brief, "one nonce per dispatch"
    assert other.startswith("ROLE x\n")


@pytest.mark.parametrize("form", list(FORMS))
@pytest.mark.parametrize("harness", ["claude", "agy"])
def test_an_ack_file_with_the_nonce_passes_in_every_launch_form(canary, form, harness):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _form(con, ddir, form, harness)
    (ddir / gates.CANARY_ACK).write_text(nonce + "\n")
    assert gates.await_canary(con, run, "D1", ddir) is None
    assert not closed and not stopped and not (ddir / gates.CANARY_FAILED).exists()


@pytest.mark.parametrize("form", OUTPUT_FORMS)
@pytest.mark.parametrize("where", ["output.log", "supervisor.log", "last-message.txt"])
def test_the_nonce_printed_in_the_launchs_own_output_passes(canary, form, where):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _form(con, ddir, form, "claude")
    (ddir / where).write_text(f"{nonce}\nreading the diff\n")
    assert gates.await_canary(con, run, "D1", ddir) is None and not stopped


@pytest.mark.parametrize("form", OUTPUT_FORMS)
def test_an_output_that_only_echoes_the_brief_is_no_ack(canary, form):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _form(con, ddir, form)
    (ddir / "output.log").write_text(brief)  # the nonce mid-line, as the brief states it
    assert gates.await_canary(con, run, "D1", ddir) and stopped == ["D1"]


@pytest.mark.parametrize("form", list(FORMS))
def test_a_nonempty_reply_file_without_the_nonce_is_no_ack(canary, form):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _form(con, ddir, form)
    (ddir / "reply.txt").write_text("VERDICT: APPROVED\nNEXT proceed\n")
    assert gates.await_canary(con, run, "D1", ddir) and stopped == ["D1"]


def test_the_nonce_alone_on_a_line_of_the_reply_file_is_an_ack(canary):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _form(con, ddir, "pane-agent")
    (ddir / "reply.txt").write_text(f"{nonce}\nVERDICT: APPROVED\n")
    assert gates.await_canary(con, run, "D1", ddir) is None and not stopped


@pytest.mark.parametrize("form", list(FORMS))
@pytest.mark.parametrize("harness", ["claude", "codex"])  # profiles whose reviewer writes to its dispatch dir
def test_no_ack_in_the_window_fails_the_launch_stops_it_and_closes_its_pane_in_every_form(canary, form, harness):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _form(con, ddir, form, harness)
    (ddir / gates.CANARY_ACK).write_text("not the nonce")
    reason = gates.await_canary(con, run, "D1", ddir)
    assert reason and "canary: reviewer never acknowledged its brief" in reason and "within 0.3s" in reason
    assert stopped == ["D1"] and closed == ["D1"]
    row = con.execute("SELECT status, terminal_classification, ended_at FROM dispatches WHERE id='D1'").fetchone()
    assert row["ended_at"] and row["terminal_classification"] == "canary"
    assert (ddir / gates.CANARY_FAILED).read_text() == reason
    (event,) = con.execute("SELECT summary FROM events WHERE kind='review.canary_failed'").fetchall()
    assert "next reviewer route runs" in event["summary"]
    assert gates.await_canary(con, run, "D1", ddir) == reason, "a retried settle reads the first verdict"


# ------------------------------------------------------------------ a launch that cannot ack early is never cut off


def _read_only_profile(monkeypatch, **prof):
    from office import adapters
    fake = {"office_profiles": {"reviewer": {"argv": ["--mode", "plan"], "output": "stdout", **prof}}}
    monkeypatch.setattr(adapters, "load_all", lambda: {"ro": fake})


def test_the_read_only_bound_is_configurable(canary, monkeypatch):
    con, run, ddir, *_ = canary
    _read_only_profile(monkeypatch)
    _form(con, ddir, "headless", "ro")
    d = dict(con.execute("SELECT * FROM dispatches WHERE id='D1'").fetchone())
    monkeypatch.delenv("OFFICE_REVIEW_CANARY_READONLY_SECONDS", raising=False)
    assert gates.canary_deadline_seconds({**run, "gates": {"review_canary_readonly_seconds": 1200}}, d, ddir) == 1200
    assert gates.canary_deadline_seconds(run, d, ddir) == gates.REVIEW_CANARY_READONLY_SECONDS
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0")
    assert gates.canary_deadline_seconds(run, d, ddir) == 0, "an off canary is off for every form"


@pytest.mark.parametrize("harness, early", [("claude", True), ("codex", True), ("agy", False), ("pi", False)])
def test_ack_early_is_read_from_the_launch_profiles_write_grant(canary, harness, early):
    con, run, ddir, *_ = canary
    (ddir / "launch.json").write_text(json.dumps({"kind": "reviewer"}))
    assert gates.acks_early({"harness": harness, "launcher": "process"}, ddir) is early
    assert gates.acks_early({"harness": harness, "launcher": "external"}, ddir), "a person can always write the ack"


def test_a_profile_may_declare_its_dispatch_dir_write_itself(canary, monkeypatch):
    from office import adapters
    con, run, ddir, *_ = canary
    (ddir / "launch.json").write_text(json.dumps({"kind": "reviewer"}))
    fake = {"office_profiles": {"reviewer": {"argv": ["--yolo"], "dispatch_dir_write": True,
                                             "interactive": {"argv": ["{write_allow}"], "dispatch_dir_write": False}}}}
    monkeypatch.setattr(adapters, "load_all", lambda: {"x": fake})
    assert gates.acks_early({"harness": "x", "launcher": "process"}, ddir) is True
    assert gates.acks_early({"harness": "x", "launcher": "herdr"}, ddir) is False


@pytest.mark.parametrize("form", list(FORMS))
@pytest.mark.parametrize("harness", ["claude", "agy"])
def test_every_ended_launch_is_judged_on_its_nonce(canary, form, harness):
    con, run, ddir, brief, nonce, closed, stopped = canary
    _form(con, ddir, form, harness, status="exited", ended=True)
    d = dict(con.execute("SELECT * FROM dispatches WHERE id='D1'").fetchone())
    (ddir / "reply.txt").write_text("VERDICT: APPROVED\n")
    (ddir / "output.log").write_text("VERDICT: APPROVED\n")
    assert "ended with no nonce" in gates.unacked_at_end(run, d, ddir), "a verdict alone is no acknowledgement"
    (ddir / gates.CANARY_ACK).write_text(nonce)
    assert gates.unacked_at_end(run, d, ddir) is None


@pytest.mark.parametrize("reply", ["looks fine to me", "VERDICT: APPROVED\nNEXT proceed"])
def test_an_ended_reviewer_with_no_nonce_falls_back_with_no_reprompt_even_with_a_valid_verdict(env, monkeypatch, reply):
    from test_convergence_contract import APPROVED, _start
    from test_review_reroute import EXECUTOR, _q
    env.hide_agy = True
    reprompts = []
    real = gates._reprompt_until_valid
    monkeypatch.setattr(gates, "_reprompt_until_valid", lambda *a, **k: reprompts.append(a[2]["id"]) or real(*a, **k))
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": reply, "ack": False}, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    reviewers = _q(env, "SELECT id, triple, route_json FROM dispatches WHERE role='code_reviewer' ORDER BY started_at")
    assert len(reviewers) == 2 and reviewers[0]["triple"] != reviewers[1]["triple"], reviewers
    assert not reprompts and not _q(env, "SELECT 1 FROM events WHERE kind='review.reprompt'")
    failure = json.loads(reviewers[0]["route_json"])["review_attempt"]["failure"]
    assert failure["class"] == "launch" and "ended with no nonce" in failure["reason"]
    assert _q(env, "SELECT 1 FROM events WHERE kind='review.canary_failed' AND dispatch_id=?", (reviewers[0]["id"],))
    assert _q(env, "SELECT review_status FROM gates WHERE kind='convergence_review'")[-1]["review_status"] == "COMPLETED"


def test_an_external_reviewers_window_starts_when_office_records_its_launch(canary):
    import time
    con, run, ddir, brief, nonce, closed, stopped = canary
    rec = json.loads((ddir / gates.CANARY_RECORD).read_text())
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({**rec, "launched_at": time.time() - 3600}))
    _form(con, ddir, "external")  # recorded as started just now: an hour-old brief does not count against it
    started = time.time()
    reason = gates.await_canary(con, run, "D1", ddir)
    assert reason and "its recorded start" in reason and time.time() - started >= 0.2
    start = gates._canary_start({"launcher": "external", "launched_at": None}, rec)
    assert start is None, "no window runs before Office records the external launch"


def test_a_session_that_ended_first_is_left_to_the_settle_at_once(canary, monkeypatch):
    """Nothing is left to stop: the settle reads what the session left (an empty reply is itself a failed launch)."""
    import time
    con, run, ddir, *_ , closed, stopped = canary
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "60")
    _form(con, ddir, "headless", status="exited", ended=True)
    started = time.time()
    assert gates.await_canary(con, run, "D1", ddir) is None and time.time() - started < 5
    assert not closed and not stopped and not (ddir / gates.CANARY_FAILED).exists()


def test_the_canary_window_is_configurable_and_zero_turns_it_off(canary, monkeypatch):
    con, run, ddir, *_ , closed, stopped = canary
    monkeypatch.delenv("OFFICE_REVIEW_CANARY_SECONDS")
    assert gates.review_canary_seconds({}) == 180
    assert gates.review_canary_seconds({"gates": {"review_canary_seconds": 30}}) == 30
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0")
    _form(con, ddir, "pane-agent")
    assert gates.await_canary(con, run, "D1", ddir) is None and not closed


def test_a_revoked_reviewer_is_not_a_canary_failure(canary):
    con, run, ddir, *_ , closed, stopped = canary
    _form(con, ddir, "pane-agent", status="cancelled", ended=True)
    assert gates.await_canary(con, run, "D1", ddir) is None and not closed


def test_the_nonce_line_is_no_part_of_the_reply(canary):
    con, run, ddir, brief, nonce, *_ = canary
    assert gates._strip_canary(f"{nonce}\nVERDICT: APPROVED\n", ddir) == "VERDICT: APPROVED"
    assert gates._strip_canary(f"`{nonce}`", ddir).strip() == "", "an ack alone is an empty reply"
    assert gates._strip_canary("VERDICT: APPROVED", ddir) == "VERDICT: APPROVED"


# ------------------------------------------------------------------ end to end: a lane review per launch form

def _as_live_form(monkeypatch, form, *, ack=None):
    """The scripted reviewer runs in this process and has ended by the time the canary runs. Stand the first reviewer
    in for a live session of `form`: reopen its row under that launcher while the real canary runs on it. `ack`
    acknowledges first ("output": the nonce alone in its output log; "file": the ack file); the row's real end is
    put back once the canary passes."""
    from office import dispatch as dispatch_mod
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0.3")
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_POLL", "0.05")
    monkeypatch.setattr(dispatch_mod, "stop_dispatch", lambda run, d, **kw: True)
    first = []
    real = gates.await_canary
    launcher, spec = FORMS[form]

    def live(con, run, dispatch_id, ddir):
        first.append(dispatch_id)
        if first[0] != dispatch_id:
            return real(con, run, dispatch_id, ddir)
        row = dict(con.execute("SELECT status, ended_at, terminal_classification, launcher, log_path FROM dispatches "
                               "WHERE id=?", (dispatch_id,)).fetchone())
        nonce = json.loads((ddir / gates.CANARY_RECORD).read_text())["nonce"]
        if ack == "output":
            with open(row["log_path"] or ddir / "output.log", "a") as fh:
                fh.write(f"{nonce}\n")
        elif ack == "file":
            (ddir / gates.CANARY_ACK).write_text(nonce)
        (ddir / "launch.json").write_text(json.dumps({**gates._launch_spec(ddir), **spec}))
        with con:
            con.execute("UPDATE dispatches SET status='running', ended_at=NULL, terminal_classification=NULL, launcher=?, "
                        "launched_at=? WHERE id=?", (launcher, _now(), dispatch_id))
        reason = real(con, run, dispatch_id, ddir)
        if reason is None:
            with con:
                con.execute("UPDATE dispatches SET status=?, ended_at=?, terminal_classification=?, launcher=? WHERE id=?",
                            (row["status"], row["ended_at"], row["terminal_classification"], row["launcher"], dispatch_id))
        return reason

    monkeypatch.setattr(gates, "await_canary", live)
    return first


@pytest.mark.parametrize("form", list(FORMS))
def test_a_reviewer_that_never_acknowledged_falls_back_to_the_next_route_with_no_reprompt(env, monkeypatch, form):
    from test_convergence_contract import APPROVED, _start
    from test_review_reroute import EXECUTOR, _q
    env.hide_agy = True  # the patches reach only review jobs that run in this process
    _as_live_form(monkeypatch, form)
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED, "ack": False}, {"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    reviewers = _q(env, "SELECT id, triple FROM dispatches WHERE role='code_reviewer' ORDER BY started_at")
    assert len(reviewers) == 2 and reviewers[0]["triple"] != reviewers[1]["triple"], reviewers
    assert not _q(env, "SELECT 1 FROM events WHERE kind='review.reprompt'")
    (failed,) = _q(env, "SELECT * FROM events WHERE kind='review.canary_failed'")
    assert failed["dispatch_id"] == reviewers[0]["id"]
    meta = json.loads(_q(env, "SELECT route_json FROM dispatches WHERE id=?", (reviewers[0]["id"],))[0]["route_json"])
    assert meta["review_attempt"]["failure"]["class"] == "launch"
    assert "canary" in meta["review_attempt"]["failure"]["reason"]
    assert _q(env, "SELECT review_status FROM gates WHERE kind='convergence_review'")[-1]["review_status"] == "COMPLETED"


@pytest.mark.parametrize("form, ack", [*((f, "output") for f in OUTPUT_FORMS), ("pane-agent", "file"), ("external", "file")])
def test_a_reviewer_that_acknowledged_runs_on_with_no_canary_failure(env, monkeypatch, form, ack):
    from test_convergence_contract import APPROVED, _start
    from test_review_reroute import EXECUTOR, _q
    env.hide_agy = True
    _as_live_form(monkeypatch, form, ack=ack)
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    assert not _q(env, "SELECT 1 FROM events WHERE kind='review.canary_failed'")
    reviewers = _q(env, "SELECT id, route_json FROM dispatches WHERE role='code_reviewer' ORDER BY started_at")
    assert len(reviewers) == 1, "the acknowledged reviewer settled the review on its own route"
    assert _q(env, "SELECT review_status FROM gates WHERE kind='convergence_review'")[-1]["review_status"] == "COMPLETED"


# ------------------------------------------------------------------ F7: a failed stop never leaves launch() blocked


# ------------------------------------------------------------------ F10: one nonce-line predicate


class TestCanaryWindow:
    """The canary window (#1516 F2, F7, F10): a read-only launch is bounded by its review's hard timeout and never by
    180 s, a failed stop never leaves launch() blocked, and the ack line is the line the settle strips."""

    @pytest.mark.parametrize("harness, form", [("agy", "headless"), ("agy", "pane-supervisor"), ("agy", "sync"),
                                               ("pi", "headless"), ("opencode", "headless")])
    def test_a_read_only_output_only_launch_still_working_past_180s_is_not_stopped(self, canary, harness, form,
                                                                                  monkeypatch):
        import time
        con, run, ddir, brief, nonce, closed, stopped = canary
        _form(con, ddir, form, harness)
        d = dict(con.execute("SELECT * FROM dispatches WHERE id='D1'").fetchone())
        assert not gates.acks_early(d, ddir)
        bound = gates.canary_deadline_seconds(run, d, ddir)
        assert bound >= 30 * 60, "bounded by the review's own hard timeout, never by the 180 s window"
        # The session ends (its buffered output lands) while the canary still waits on it, well past 0.3 s.
        import threading
        threading.Timer(0.6, lambda: (ddir / "output.log").write_text(f"{nonce}\nVERDICT: APPROVED\n")).start()
        assert gates.await_canary(con, run, "D1", ddir) is None
        assert not stopped and not closed and not (ddir / gates.CANARY_FAILED).exists()
        row = con.execute("SELECT status, ended_at FROM dispatches WHERE id='D1'").fetchone()
        assert row["status"] == "running" and not row["ended_at"]

    @pytest.mark.parametrize("bound", [{"max_minutes": 0.01}, {}])
    def test_a_read_only_launch_past_its_bound_with_no_nonce_is_stopped(self, canary, monkeypatch, bound):
        """The read-only bound is the profile's hard timeout (max_minutes), else gates.review_canary_readonly_seconds."""
        con, run, ddir, brief, nonce, closed, stopped = canary
        _read_only_profile(monkeypatch, **bound)
        monkeypatch.setenv("OFFICE_REVIEW_CANARY_READONLY_SECONDS", "0.6")
        _form(con, ddir, "headless", "ro")
        d = dict(con.execute("SELECT * FROM dispatches WHERE id='D1'").fetchone())
        assert gates.canary_deadline_seconds(run, d, ddir) == 0.6
        reason = gates.await_canary(con, run, "D1", ddir)
        assert reason and "within 0.6s" in reason and stopped == ["D1"]
        assert con.execute("SELECT terminal_classification FROM dispatches WHERE id='D1'").fetchone()[0] == "canary"

    def test_a_canary_failure_whose_stop_raises_still_ends_the_dispatch_and_the_supervisor_wait_is_bounded(
            self, canary, monkeypatch):
        import subprocess
        import time
        con, run, ddir, brief, nonce, closed, stopped = canary
        _form(con, ddir, "headless")
        monkeypatch.setattr(dispatch, "stop_dispatch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop failed")))
        reason = gates.await_canary(con, run, "D1", ddir)
        assert reason and "never acknowledged its brief" in reason
        row = con.execute("SELECT ended_at, terminal_classification FROM dispatches WHERE id='D1'").fetchone()
        assert row["ended_at"] and row["terminal_classification"] == "canary" and closed == ["D1"]
        # The supervisor process the failed stop left running: launch() waits a bounded grace, then kills it.
        monkeypatch.setattr(dispatch, "CANARY_STOP_GRACE", 0.3)
        proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
        try:
            started = time.time()
            dispatch._wait_supervisor(proc, lambda: reason)
            assert time.time() - started < 10 and proc.poll() is not None, "no unbounded proc.wait()"
        finally:
            if proc.poll() is None:
                proc.kill()

    @pytest.mark.parametrize("line", ["{n}", "  {n}  ", "`{n}`", "**{n}**", "> {n}"])
    def test_a_line_the_canary_accepts_as_the_ack_is_the_line_the_settle_strips(self, canary, line):
        con, run, ddir, brief, nonce, closed, stopped = canary
        _form(con, ddir, "pane-agent")
        ack = line.format(n=nonce)
        (ddir / "reply.txt").write_text(f"{ack}\nVERDICT: APPROVED\n")
        d = dict(con.execute("SELECT * FROM dispatches WHERE id='D1'").fetchone())
        assert gates._canary_acked(d, ddir, nonce)
        assert gates._strip_canary((ddir / "reply.txt").read_text(), ddir) == "VERDICT: APPROVED"
        assert not gates._canary_acked(d, ddir, nonce + "x") and gates._is_nonce_line(ack, nonce)
        assert not gates._is_nonce_line(f"write {nonce} to ack.txt", nonce), "the brief's own mid-line nonce is no ack"
