"""A Claude executor's auto-mode classifier denial becomes a blocked-by-classifier raise that wakes the orchestrator
through the office raise --kind blocker path (status blocker line, office wait exit 5), deduplicated."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import approved_run, task_row
from office import classifier_denials as cd, executor_context, state

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}
SESSION = "0b1c2d3e-aaaa-bbbb-cccc-1234567890ab"
DENIAL = ("Permission for this action was denied by the Claude Code auto mode classifier. Reason: [Merge Without Review]. "
          "If you have other tasks that don't depend on this action, continue working on those.")


def _events(env, kind):
    return [dict(r) for r in env.con().execute("SELECT * FROM events WHERE kind=? ORDER BY seq", (kind,))]


def _claude_executor(env):
    """A live external T1 executor recorded as a Claude session, with its transcript path."""
    approved_run(env, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    con = env.con()
    did = task_row(env)["current_dispatch_id"]
    con.execute("UPDATE dispatches SET harness='claude', session_id=? WHERE id=?", (SESSION, did))
    con.commit()
    transcript = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-w-T1" / f"{SESSION}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    return did, transcript


def _now(**delta):
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def _append(transcript: Path, tid: str, command: str, result: str = DENIAL, at: str | None = None):
    at = at or _now()
    rows = [{"type": "assistant", "timestamp": at, "message": {"content": [
                {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": command}}]}},
            {"type": "user", "timestamp": at, "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "content": result, "is_error": True}]}}]
    with transcript.open("a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))


@pytest.mark.approved
def test_a_classifier_denial_blocks_the_task_records_the_event_and_wakes_the_orchestrator(env):
    did, transcript = _claude_executor(env)
    env.office("status", check=0)  # read earlier events
    _append(transcript, "t1", "gh pr merge 12 --squash")
    assert cd.scan(did, cd.Cursor()) == 1
    row = task_row(env)
    assert row["status"] == "blocked" and row["pause_reason"].startswith("raised blocker: blocked-by-classifier"), row
    [ev] = _events(env, cd.EVENT)
    facts = json.loads(ev["payload_json"])
    assert ev["task_id"] == "T1" and ev["dispatch_id"] == did
    assert facts["outcome"] == "blocked-by-classifier" and facts["action"] == "Bash: gh pr merge 12 --squash"
    assert facts["reason"] == "Merge Without Review"
    [raised] = _events(env, "task.raised")
    p = json.loads(raised["payload_json"])
    assert p["kind"] == "blocker" and p["outcome"] == "blocked-by-classifier" and facts["raise"] == raised["seq"]
    code, out = env.office("wait", "--timeout", "3", "--poll", "0.2", env=EXTERNAL)
    assert code == 5, out
    line = next(ln for ln in out.splitlines() if ln.startswith("question:"))
    assert "T1" in line and "raised blocker" in line and "gh pr merge 12 --squash" in line, line
    assert "Merge Without Review" in line and 'office answer T1 -- "<text>"' in line, line
    code, out = env.office("status", env=EXTERNAL)
    assert "question: T1" in out and "blocked-by-classifier" in out, out


SECRET_COMMAND = ('curl -H "Authorization: Bearer abcdef123456789" "https://api.x.com/v1?token=s3cr3tvalue" '
                  'https://bob:hunter2@git.example.com/r.git')
SECRETS = ("abcdef123456789", "s3cr3tvalue", "hunter2", "bob:")


@pytest.mark.approved
def test_a_denied_commands_secrets_are_masked_in_the_raise_and_the_event(env):
    did, transcript = _claude_executor(env)
    _append(transcript, "t1", SECRET_COMMAND)
    assert cd.scan(did, cd.Cursor()) == 1
    stored = [e["summary"] + e["payload_json"] for kind in ("task.raised", cd.EVENT) for e in _events(env, kind)]
    assert len(stored) == 2 and all(cd.MASK in s for s in stored), stored
    assert not [s for s in SECRETS for text in stored if s in text], stored
    row = task_row(env)
    assert not [s for s in SECRETS if s in (row["pause_reason"] or "")], row["pause_reason"]


def _monitor(did, monkeypatch):
    """The executor monitor in a thread with no poll in reach: only its start and final scans can run."""
    import threading
    monkeypatch.setattr(executor_context, "POLL_SECONDS", 3600)
    monkeypatch.setattr(executor_context, "check", lambda dispatch_id: None)
    stop = threading.Event()
    worker = threading.Thread(target=executor_context.monitor, args=(did, stop), daemon=True)
    worker.start()
    return stop, worker


@pytest.mark.approved
def test_a_denial_written_before_the_monitor_starts_is_raised_at_once(env, monkeypatch):
    did, transcript = _claude_executor(env)
    _append(transcript, "t1", "gh pr merge 12 --squash")
    stop, worker = _monitor(did, monkeypatch)
    try:
        for _ in range(50):
            if _events(env, cd.EVENT):
                break
            worker.join(0.1)
        assert len(_events(env, cd.EVENT)) == 1 and worker.is_alive()  # raised before any poll or stop
    finally:
        stop.set()
        worker.join(5)


@pytest.mark.approved
def test_a_denial_written_just_before_the_executor_exits_is_raised(env, monkeypatch):
    did, transcript = _claude_executor(env)
    stop, worker = _monitor(did, monkeypatch)
    worker.join(0.5)  # the start scan has run and found nothing
    assert _events(env, cd.EVENT) == []
    _append(transcript, "t1", "gh pr merge 12 --squash")
    stop.set()  # the executor exited: the supervisor stops the monitor, then records the end
    worker.join(5)
    assert not worker.is_alive()
    assert len(_events(env, cd.EVENT)) == 1 and task_row(env)["status"] == "blocked"


@pytest.mark.approved
def test_repeated_identical_denials_notify_once_and_a_different_one_notifies_again(env):
    did, transcript = _claude_executor(env)
    _append(transcript, "t1", "gh pr merge 12 --squash")
    _append(transcript, "t2", "gh pr merge 12 --squash")
    assert cd.scan(did, cd.Cursor()) == 1
    _append(transcript, "t3", "gh pr merge 12 --squash")
    assert cd.scan(did, cd.Cursor()) == 0  # a restarted monitor rereads the whole transcript: still one raise
    assert len(_events(env, "task.raised")) == 1 and len(_events(env, cd.EVENT)) == 1
    _append(transcript, "t4", "git push --force origin main")
    assert cd.scan(did, cd.Cursor()) == 1
    assert len(_events(env, "task.raised")) == 2


@pytest.mark.approved
def test_the_same_denial_after_its_raise_was_answered_notifies_again_but_a_reread_does_not(env):
    did, transcript = _claude_executor(env)
    _append(transcript, "t1", "gh pr merge 12 --squash")
    cur = cd.Cursor()
    assert cd.scan(did, cur) == 1
    code, out = env.office("answer", "T1", "--", "approved: retry it once", env=EXTERNAL)
    assert code == 0 and task_row(env)["status"] == "running", out
    assert cd.scan(did, cd.Cursor()) == 0  # the answered denial, reread after a restart, is old news
    _append(transcript, "t2", "gh pr merge 12 --squash", at=_now(seconds=5))
    assert cd.scan(did, cur) == 1
    assert len(_events(env, "task.raised")) == 2 and task_row(env)["status"] == "blocked"


@pytest.mark.approved
def test_a_resumed_sessions_earlier_denials_are_not_raised(env):
    did, transcript = _claude_executor(env)
    _append(transcript, "t1", "gh pr merge 12 --squash", at=_now(days=-1))  # written by the session's previous dispatch
    assert cd.scan(did, cd.Cursor()) == 0
    assert _events(env, "task.raised") == []


@pytest.mark.approved
def test_a_denial_while_the_orchestrator_holds_the_task_is_raised_once_it_is_released(env):
    did, transcript = _claude_executor(env)
    con = env.con()
    run_id = task_row(env)["run_id"]
    con.execute("UPDATE tasks SET status='paused', pause_reason='orchestrator pause' WHERE run_id=? AND id='T1'", (run_id,))
    con.commit()
    _append(transcript, "t1", "gh pr merge 12 --squash")
    cur = cd.Cursor()
    assert cd.scan(did, cur) == 0 and len(cur.pending) == 1
    con.execute("UPDATE tasks SET status='running', pause_reason=NULL WHERE run_id=? AND id='T1'", (run_id,))
    con.commit()
    assert cd.scan(did, cur) == 1 and cur.pending == []


@pytest.mark.approved
def test_no_denial_and_a_non_claude_superseded_or_ended_executor_raise_nothing(env):
    did, transcript = _claude_executor(env)
    _append(transcript, "t1", "ls", result="a.txt")
    _append(transcript, "t2", "cat x", result="The server-side auto mode classifier gave no verdict for Bash: transient")
    assert cd.scan(did, cd.Cursor()) == 0
    con = env.con()
    d = state.get_dispatch(con, did)
    run = state.get_run(con, d["run_id"])
    denial = {"action": "Bash: gh pr merge 12", "reason": "Merge Without Review", "at": _now()}
    assert cd.record(con, run, {**d, "id": "D-other"}, denial) is False  # no longer the task's holder
    assert cd.record(con, run, {**d, "task_id": "T-missing"}, denial) is False
    _append(transcript, "t3", "gh pr merge 12 --squash")
    con.execute("UPDATE dispatches SET harness='codex' WHERE id=?", (did,))
    con.commit()
    assert cd.scan(did, cd.Cursor()) == 0
    env.office("revoke", "T1", check=0)
    con.execute("UPDATE dispatches SET harness='claude' WHERE id=?", (did,))
    con.commit()
    assert cd.scan(did, cd.Cursor()) == 0
    assert _events(env, "task.raised") == [] and _events(env, cd.EVENT) == []
