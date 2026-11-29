"""A Claude executor's auto-mode classifier denial becomes a blocked-by-classifier raise that wakes the orchestrator
through the office raise --kind blocker path (status blocker line, office wait exit 5), deduplicated."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from conftest import approved_run, task_row
from office import classifier_denials as cd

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


def _append(transcript: Path, tid: str, command: str, result: str = DENIAL):
    rows = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": "Bash",
                                                           "input": {"command": command}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": result,
                                                      "is_error": True}]}}]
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
def test_no_denial_and_a_non_claude_or_ended_executor_raise_nothing(env):
    did, transcript = _claude_executor(env)
    _append(transcript, "t1", "ls", result="a.txt")
    _append(transcript, "t2", "cat x", result="The server-side auto mode classifier gave no verdict for Bash: transient")
    assert cd.scan(did, cd.Cursor()) == 0
    con = env.con()
    _append(transcript, "t3", "gh pr merge 12 --squash")
    con.execute("UPDATE dispatches SET harness='codex' WHERE id=?", (did,))
    con.commit()
    assert cd.scan(did, cd.Cursor()) == 0
    env.office("revoke", "T1", check=0)
    con.execute("UPDATE dispatches SET harness='claude' WHERE id=?", (did,))
    con.commit()
    assert cd.scan(did, cd.Cursor()) == 0
    assert _events(env, "task.raised") == [] and _events(env, cd.EVENT) == []
