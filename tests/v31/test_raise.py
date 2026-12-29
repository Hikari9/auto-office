"""#472: `office raise` is an executor's non-terminal escalation, independent of `office submit`."""
from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from conftest import GOOD_ADD, approved_run, self_reviewed, task_row
from test_herdr_agent_launch import BUSY, EMPTY, _calls
from test_office_prompt import _herdr_worker

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}
ASK = "Should the parser also accept tabs? Two ways: A) strict, B) lenient."


def _worker(env, tid="T1"):
    con = env.con()
    t = task_row(env, tid)
    d = dict(con.execute("SELECT * FROM dispatches WHERE id=?", (t["current_dispatch_id"],)).fetchone())
    return {"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"], "OFFICE_TASK_ID": tid,
            "OFFICE_ROLE": "executor", "OFFICE_JOBS": "manual"}, Path(d["worktree"])


def _live(env):
    """An external (headless) T1 executor: live until it submits."""
    approved_run(env, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    return _worker(env)


def _events(env, kind):
    return [dict(r) for r in env.con().execute("SELECT * FROM events WHERE kind=? ORDER BY seq", (kind,))]


@pytest.mark.approved
def test_raise_blocks_the_task_records_the_event_and_wakes_wait_once(env):
    wenv, wt = _live(env)
    env.office("status", check=0)  # read earlier events
    code, out = env.office("raise", "--", ASK, cwd=wt, env=wenv)
    assert code == 0 and "question raised" in out and "orchestrator was woken" in out, out
    row = task_row(env)
    assert row["status"] == "blocked" and row["pause_reason"].startswith("raised question: Should the parser"), row
    [ev] = _events(env, "task.raised")
    p = json.loads(ev["payload_json"])
    assert ev["task_id"] == "T1" and ev["dispatch_id"] == wenv["OFFICE_DISPATCH_ID"], ev
    assert p["kind"] == "question" and p["text"] == ASK and "dedup" in p and "block_id" in p
    code, out = env.office("wait", "--timeout", "3", "--poll", "0.2", env=EXTERNAL)
    assert code == 5, out
    line = next(ln for ln in out.splitlines() if ln.startswith("question:"))
    assert "T1" in line and "raised question" in line and "Should the parser also accept tabs" in line, line
    assert 'office answer T1 -- "<text>"' in line, line
    # reported once: the next wait is not an agent question again, and status keeps listing it
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert code != 5, out
    code, out = env.office("status", env=EXTERNAL)
    assert "question: T1" in out and "raised question" in out, out


@pytest.mark.approved
def test_the_same_raise_again_records_nothing_new(env):
    wenv, wt = _live(env)
    env.office("raise", "--", ASK, cwd=wt, env=wenv, check=0)
    for again in (ASK, "  " + ASK.upper() + "\n"):
        code, out = env.office("raise", "--", again, cwd=wt, env=wenv)
        assert code == 0 and "already raised" in out and "still waiting" in out, out
    assert len(_events(env, "task.raised")) == 1
    # another kind, or another text, is a new raise
    env.office("raise", "--kind", "blocker", "--", ASK, cwd=wt, env=wenv, check=0)
    env.office("raise", "--", "Which tab width?", cwd=wt, env=wenv, check=0)
    assert len(_events(env, "task.raised")) == 3


@pytest.mark.approved
def test_a_headless_worker_gets_the_answer_queued_and_the_task_unblocks(env):
    wenv, wt = _live(env)
    env.office("raise", "--", ASK, cwd=wt, env=wenv, check=0)
    code, out = env.office("answer", "T1", "--", "B: lenient", env=EXTERNAL)
    assert code == 0 and "queued" in out and "next office command" in out, out
    row = task_row(env)
    assert row["status"] == "running" and row["pause_reason"] is None, row
    code, out = env.office("status", cwd=wt, env=wenv)  # the worker's next command carries the answer
    assert "ORCHESTRATOR MESSAGE" in out and "B: lenient" in out and "ANSWER to your raised question" in out, out
    code, out = env.office("status", env=EXTERNAL)
    assert "question: T1" not in out, out
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert code != 5, out
    # the worker may resubmit; a repeat of the answered raise only reports the answer
    code, out = env.office("raise", "--", ASK, cwd=wt, env=wenv)
    assert "already raised" in out and "answered: B: lenient" in out, out
    assert len(_events(env, "task.raised")) == 1


@pytest.mark.approved
def test_a_pane_worker_is_prompted_with_the_answer(env, monkeypatch):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY, BUSY])
    wenv, wt = _worker(env)
    env.office("raise", "--kind", "blocker", "--", "the staging DB is down", cwd=wt, env=wenv, check=0)
    code, out = env.office("answer", "T1", "--", "use the local sqlite file", env=EXTERNAL)
    assert code == 0 and "raise answered" in out and "landed" in out, out
    prompt = next(c for c in _calls(state_file) if c[:2] == ["agent", "prompt"])
    assert "use the local sqlite file" in prompt[3] and "raised blocker" in prompt[3], prompt
    assert task_row(env)["status"] == "running"
    [ev] = _events(env, "task.raise_answered")
    assert json.loads(ev["payload_json"])["delivery"] == "prompt"


@pytest.mark.approved
def test_1759_an_answer_claude_took_and_still_shows_closes_the_raise(env, monkeypatch):
    rule, text = "─" * 40, "use the local sqlite file for every test"
    idle = f"⏺ Waiting for an answer.\n{rule}\n❯\n{rule}\n  ? for shortcuts"
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[idle, idle.replace(rule, f"❯ {text}\n⏺ Done.\n{rule}", 1)])
    wenv, wt = _worker(env)
    env.office("raise", "--kind", "blocker", "--", "the staging DB is down", cwd=wt, env=wenv, check=0)
    code, out = env.office("answer", "T1", "--", text, env=EXTERNAL)
    assert code == 0 and "raise answered" in out and "landed" in out, out
    assert len([c for c in _calls(state_file) if c[:2] == ["agent", "prompt"]]) == 1
    assert task_row(env)["status"] == "running" and len(_events(env, "task.raise_answered")) == 1


@pytest.mark.approved
def test_a_raise_survives_resume(env):
    wenv, wt = _live(env)
    env.office("raise", "--", ASK, cwd=wt, env=wenv, check=0)
    code, out = env.office("resume", env=EXTERNAL)
    assert code == 0, out
    row = task_row(env)
    assert row["status"] == "blocked" and row["pause_reason"].startswith("raised question"), row
    code, out = env.office("status", env=EXTERNAL)
    assert "question: T1" in out and "Should the parser" in out, out
    code, out = env.office("answer", "T1", "--", "A", env=EXTERNAL)
    assert code == 0 and task_row(env)["status"] == "running", out


@pytest.mark.approved
def test_a_revoked_or_superseded_dispatch_cannot_raise_and_its_raise_closes(env):
    wenv, wt = _live(env)
    env.office("raise", "--", ASK, cwd=wt, env=wenv, check=0)
    env.office("revoke", "T1", check=0)
    code, out = env.office("raise", "--", "a different question", cwd=wt, env=wenv)
    assert code == 4 and "lease" in out, out
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert code != 5 and "question: T1" not in out, out  # closed, not reported as a question
    [closed] = _events(env, "task.raise_closed")
    assert json.loads(closed["payload_json"])["reason"] == "revoked"
    assert len(_events(env, "task.raised")) == 1
    # a newer dispatch owns the task: the old session's raise is refused as superseded
    con = env.con()
    con.execute("UPDATE tasks SET current_dispatch_id='Dnewer' WHERE id='T1'")
    con.commit()
    code, out = env.office("raise", "--", "yet another", cwd=wt, env=wenv)
    assert code == 4 and "newer dispatch" in out, out


@pytest.mark.approved
def test_a_scope_request_after_a_refused_submit_needs_an_amendment_not_an_answer(env):
    wenv, wt = _live(env)
    (wt / "calc.py").write_text(GOOD_ADD)
    self_reviewed(wt, "calc.py")
    (wt / "README.md").write_text("changed\n")
    env.git("add", "-N", "README.md", cwd=wt)
    code, out = env.office("submit", cwd=wt, env=wenv)
    assert code == 4 and "outside its scope" in out, out
    code, out = env.office("raise", "--kind", "scope-request", "--", "docs need the flag", cwd=wt, env=wenv)
    assert code == 2 and "--path" in out, out  # a scope request names its paths
    code, out = env.office("raise", "--kind", "scope-request", "--path", "README.md", "--", "docs need the flag",
                           cwd=wt, env=wenv)
    assert code == 0, out
    assert task_row(env)["pause_reason"].startswith("scope requested: README.md"), task_row(env)
    code, out = env.office("wait", "--timeout", "3", "--poll", "0.2", env=EXTERNAL)
    assert code == 5 and "office amend T1 --contract" in out and "paths: README.md" in out, out
    [ev] = _events(env, "task.raised")
    assert "README.md" in json.loads(ev["payload_json"])["diff"]
    code, out = env.office("answer", "T1", "--", "no: revert README.md", env=EXTERNAL)
    assert code == 0 and "did not change its contract" in out, out
    # the answer changed nothing: the file is still outside the scope and the submit is still refused
    code, out = env.office("submit", cwd=wt, env=wenv)
    assert code == 4 and "outside its scope" in out, out


@pytest.mark.approved
def test_raise_needs_an_executor_text_and_a_known_kind(env):
    wenv, wt = _live(env)
    assert env.office("raise", cwd=wt, env=wenv)[0] == 2
    assert env.office("raise", "--kind", "nonsense", "--", "x", cwd=wt, env=wenv)[0] == 2
    code, out = env.office("raise", "--", "why", env=EXTERNAL)
    assert code != 0 and "executor" in out, out
    code, out = env.office("raise", "--help")
    assert code == 0 and "scope-request" in out and "office submit" in out, out


RAISE_ACTION = {"office": [["raise", "--kind", "question", "--", ASK]]}


def _dispatches(env):
    return [dict(r) for r in env.con().execute("SELECT * FROM dispatches WHERE task_id='T1' AND role='executor' ORDER BY started_at")]


@pytest.mark.approved
def test_a_worker_that_raised_and_exited_is_not_relaunched_or_reported_as_ended(env):
    # fake_agent's `office` action: a scripted executor runs `office raise` itself, then its process ends.
    approved_run(env, executor=[RAISE_ACTION] * 4)
    env.office("dispatch", "T1", check=0)
    assert len(_dispatches(env)) == 1  # no relaunch of the same brief
    row = task_row(env)
    assert row["status"] == "blocked" and row["pause_reason"].startswith("raised question"), row
    assert not _events(env, "task.relaunch") and not _events(env, "task.blocked")  # never "ended without submitting"
    code, out = env.office("wait", "--timeout", "3", "--poll", "0.2")
    assert code == 5 and "raised question" in out and 'office answer T1 -- "<text>"' in out, out
    assert "without submitting" not in out, out


@pytest.mark.approved
def test_answering_an_ended_worker_records_it_and_the_rerun_brief_carries_it(env):
    approved_run(env, executor=[RAISE_ACTION, {"exit": 3}])
    env.office("dispatch", "T1", check=0)
    code, out = env.office("answer", "T1", "--", "B: lenient", check=0)
    assert "nothing was delivered" in out and "office rerun T1" in out, out
    row = task_row(env)
    assert row["status"] == "blocked" and "office rerun T1" in row["pause_reason"], row
    assert env.office("status")[1].count("question: T1") == 0  # answered: no longer waiting
    env.office("rerun", "T1", "--fresh", check=0)
    first, second = _dispatches(env)[:2]
    from office import paths
    brief = (paths.run_dir(first["run_id"]) / "dispatches" / second["id"] / "brief.md").read_text()
    assert "ANSWER to your raised question" in brief and "B: lenient" in brief, brief
    assert "does not change your contract" in brief
    # the raising dispatch is not a failed attempt: its crashed successors still get the full retry budget
    # (environment_retry_max = 2 relaunches after the first failure), so D1 + 3 failures
    assert len(_dispatches(env)) == 4, [d["id"] for d in _dispatches(env)]
    # the answer was in the first rerun's brief; the sessions after it do not repeat it
    third = _dispatches(env)[2]
    later = (paths.run_dir(first["run_id"]) / "dispatches" / third["id"] / "brief.md").read_text()
    assert "ANSWER to your raised" not in later, later


@pytest.mark.approved
def test_answering_when_the_row_reads_live_but_the_agent_is_gone_says_to_revoke_first(env, monkeypatch):
    _, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY], agent="gone")
    wenv, wt = _worker(env)
    env.office("raise", "--", ASK, cwd=wt, env=wenv, check=0)
    code, out = env.office("answer", "T1", "--", "A", env=EXTERNAL)
    assert code == 0 and "nothing was delivered" in out and "office revoke T1, then office rerun T1" in out, out
    assert "office revoke it, then office rerun T1" in task_row(env)["pause_reason"]


@pytest.mark.approved
def test_the_idle_executor_stall_does_not_fire_for_a_raised_task(env, monkeypatch):
    from office import guide, rerun
    _, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY])
    wenv, wt = _worker(env)
    monkeypatch.setenv("OFFICE_EXECUTOR_IDLE_STALL_S", "0")
    monkeypatch.setattr(rerun, "agent_activity", lambda d: {"alive": True, "busy": False, "hash": "h", "text": "> ", "status": "idle"})
    guide.stalls(con, run)  # first look records the idle start
    assert any("idle" in s for s in guide.stalls(con, run))
    env.office("raise", "--", ASK, cwd=wt, env=wenv, check=0)
    assert guide.stalls(con, run) == []


@pytest.mark.approved
def test_a_rejected_submit_then_raise_in_one_session(env):
    # README.md is tracked and outside scope: the submit is refused, and the same session raises instead of retrying.
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD, "README.md": "changed\n"}, "submit": True,
                                 "office_after": [["raise", "--kind", "blocker", "--", "README.md must change too"]]}] * 3)
    env.office("dispatch", "T1", check=0)
    assert _events(env, "submit.refused"), "the out-of-scope submit was refused"
    [raised] = _events(env, "task.raised")
    assert json.loads(raised["payload_json"])["kind"] == "blocker"
    row = task_row(env)
    assert row["status"] == "blocked" and row["pause_reason"].startswith("raised blocker"), row
    assert len(_dispatches(env)) == 1 and not _events(env, "task.relaunch")


@pytest.mark.approved
def test_a_headless_worker_that_ended_on_a_question_can_be_answered(env):
    # the ordinary ended-on-question case (no raise): `office answer` works without a pane
    from test_agent_questions import ENDED_ON_QUESTION
    approved_run(env, executor=[{"raw": ENDED_ON_QUESTION}] * 3)
    env.office("dispatch", "T1", check=0)
    code, out = env.office("status")
    assert "question: T1" in out and 'office answer T1 -- "<answer>"' in out, out
    code, out = env.office("answer", "T1", "--", "yes, add it")
    assert code == 0 and "answer recorded" in out and "office rerun T1" in out, out
    assert "question: T1" not in env.office("status")[1]
    env.office("rerun", "T1", "--fresh", check=0)
    from office import paths
    first, second = _dispatches(env)[:2]
    brief = (paths.run_dir(first["run_id"]) / "dispatches" / second["id"] / "brief.md").read_text()
    assert "yes, add it" in brief and "ANSWER to your raised question" in brief


@pytest.mark.approved
def test_a_dispatched_worker_cannot_answer(env):
    wenv, wt = _live(env)
    env.office("raise", "--", ASK, cwd=wt, env=wenv, check=0)
    for who in (wenv, {"OFFICE_ROLE": "executor"}):
        code, out = env.office("answer", "T1", "--", "self-approved", cwd=wt, env=who)
        assert code != 0 and "worker cannot answer" in out, out
    # nothing was written: the raise is still open and the task still blocked
    assert not _events(env, "task.raise_answered") and task_row(env)["status"] == "blocked"
    code, out = env.office("answer", "T1", "--", "A", env=EXTERNAL)
    assert code == 0 and task_row(env)["status"] == "running", out


def test_plan_format_names_the_visual_state_verbs():
    from office import briefs
    for word in ("click", "hover", "type", "wait", "scroll", "navigate <url>", "-> expect <selector>"):
        assert word in briefs.PLAN_FORMAT, word


@pytest.mark.approved
def test_a_contract_amendment_covering_the_scope_request_names_answer_not_amend_again(env):
    """#799: the amendment granted every requested path but its delivery to the worker was not confirmed, so the
    block stays. The guidance then says the scope is covered and that office answer resumes the worker,
    instead of telling the orchestrator to amend again or that the answer leaves the contract unchanged."""
    from conftest import PLAN_ONE
    wenv, wt = _live(env)
    code, out = env.office("raise", "--kind", "scope-request", "--path", "README.md", "--", "docs need the flag",
                           cwd=wt, env=wenv)
    assert code == 0, out
    env.office("wait", "--timeout", "2", "--poll", "0.2", env=EXTERNAL)  # the raise is reported once
    env.write_plan(PLAN_ONE.replace("scope: calc.py", "scope: calc.py, README.md"))
    code, out = env.office("amend", "T1", "--contract", "--", "add README.md", env=EXTERNAL)
    assert code == 0, out
    env.office("wait", "--timeout", "2", "--poll", "0.2", env=EXTERNAL)
    assert task_row(env)["status"] == "blocked", task_row(env)  # a headless worker gets no confirmed prompt
    code, out = env.office("status", env=EXTERNAL)
    assert "already covers these paths" in out and "scope changes only with" not in out, out
    code, out = env.office("answer", "T1", "--", "README.md is yours now", env=EXTERNAL)
    assert code == 0 and "already covers the requested paths" in out and "did not change its contract" not in out, out
    assert task_row(env)["status"] != "blocked", task_row(env)
    code, out = env.office("status", cwd=wt, env=wenv)  # the worker's next command carries the answer
    assert "already added README.md to your scope" in out, out


def test_the_undelivered_amendment_notice_names_answer_when_the_scope_covers_the_request(monkeypatch):
    from office import dispatch, raising
    emitted = []
    monkeypatch.setattr(dispatch.state, "get_task", lambda con, run_id, tid: {"current_dispatch_id": "D1",
                        "status": "blocked", "pause_reason": "x"})
    monkeypatch.setattr(dispatch.state, "emit", lambda con, run, kind, summary, **kw: emitted.append(summary))
    monkeypatch.setattr("office.submit.self_blocked", lambda task: True)
    monkeypatch.setattr("office.submit.block_id", lambda con, did: "B1")
    monkeypatch.setattr(raising, "open_raises", lambda con, run, dispatch_id=None: [{"kind": "scope-request"}])
    monkeypatch.setattr(raising, "scope_covers", lambda con, r: True)

    class Con:
        def execute(self, *a):
            class Row:
                def fetchone(self):
                    return {"amendment_id": "A6"}
            return Row()
    monkeypatch.setattr(dispatch.db, "transaction", lambda con, *a, **k: __import__("contextlib").nullcontext())
    dispatch._amendment_undelivered(Con(), {"id": "r"}, {"task_id": "T1", "block_id": "B1", "amendment_id": "A6"},
                                    {"id": "D1"})
    assert emitted and emitted[0].count("office answer T1") == 1 and "A6 added the requested paths" in emitted[0], emitted


def test_outside_defect_survives_submit_without_expanding_scope_and_holds_convergence(env):
    from test_convergence_contract import APPROVED, _gates, _run_row, _scope, _start
    from office import paths, raising

    _start(env, convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    wenv, wt = _worker(env)
    brief = (paths.run_dir(wenv["OFFICE_RUN_ID"]) / "dispatches"
             / wenv["OFFICE_DISPATCH_ID"] / "brief.md").read_text()
    assert brief.index("SELF-REVIEW before submitting") < brief.index("OUT-OF-SCOPE DEFECT (required")
    assert brief.index("OUT-OF-SCOPE DEFECT (required") < brief.index("WHEN DONE run: office preflight")
    assert "Prose alone does not record a defect." in brief
    assert "FINAL REPORT in your last message: each recorded out-of-scope defect:<id>" in brief
    command = next(line for line in brief.splitlines() if line.strip().startswith("office raise --kind out-of-scope-defect"))
    args = shlex.split(command.replace("<file>", "README.md")
                      .replace("<actual vs expected and evidence>", "the README documents the wrong default"))[1:]
    code, out = env.office(*args, cwd=wt, env=wenv)
    assert code == 0 and "before convergence" in out
    [raised] = _events(env, "task.raised")
    name = f"defect:{raised['seq']}"
    assert name in out and task_row(env)["status"] == "running"
    assert env.office(*args, cwd=wt, env=wenv)[0] == 0
    assert len(_events(env, "task.raised")) == 1
    code, out = env.office("raise", "--kind", raising.DEFECT, "--path", "calc.py", "--", "wrong import",
                           cwd=wt, env=wenv)
    assert code == 2 and "outside this task" in out
    assert env.office("answer", name, "--", "dismissed: nothing needed", cwd=wt, env=wenv)[0] == 4
    (wt / "calc.py").write_text(GOOD_ADD)
    self_reviewed(wt, "calc.py")
    env.office("submit", cwd=wt, env=wenv, check=0)
    code, out = env.office("wait", "--timeout", "3", "--poll", "0.2", env=EXTERNAL)
    assert code == 5 and name in out, out
    code, out = env.office("status", env=EXTERNAL)
    assert name in out and "before convergence" in out and "disposition required" in out, out
    assert not _gates(env, "convergence_review")
    [report] = raising.open_defects(env.con(), _run_row(env))
    assert report["files"] == ["README.md"]
    assert env.office("answer", name, "--", "Not sure", env=EXTERNAL)[0] == 2
    env.office("answer", name, "--", "follow-up: issue #42 owns the incorrect docs", check=0)
    assert not raising.open_defects(env.con(), _run_row(env))
    assert _gates(env, "convergence_review")[-1]["verdict"] == "APPROVED"
    assert _scope(env, "L-T1")["status"] == "approved"
    assert json.loads(task_row(env)["scope_json"]) == ["calc.py"]


def test_outside_defect_stays_open_after_reporter_is_revoked(env):
    from test_convergence_contract import _run_row, _start
    from office import raising

    _start(env)
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    wenv, wt = _worker(env)
    env.office("raise", "--kind", raising.DEFECT, "--path", "README.md", "--", "wrong default",
               cwd=wt, env=wenv, check=0)
    [raised] = _events(env, "task.raised")
    env.office("revoke", "T1", env=EXTERNAL, check=0)
    assert [r["seq"] for r in raising.open_defects(env.con(), _run_row(env))] == [raised["seq"]]
    env.office("answer", f"defect:{raised['seq']}", "--", "fixed: checked by independent owner", env=EXTERNAL, check=0)
    assert not raising.open_defects(env.con(), _run_row(env))
