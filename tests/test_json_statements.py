"""Office's own statements that compare a JSON value, run for their answer on SQLite and on Postgres (#1716).

No other test reached these three under --backend postgres."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from office import db, dispatch, root_wake, watchdog  # noqa: E402

RUN = {"id": "run-a"}


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("AUTO_OFFICE_RUNS_DB", raising=False)
    connection = db.connect(tmp_path / "data" / "runs.db")
    yield connection
    connection.close()


def test_a_review_episode_is_recorded_once_per_episode_key(con):
    episodes = [{"kind": "review.stalled", "episode": "gate-1", "text": "stalled", "next": "office status"},
                {"kind": "review.stalled", "episode": "gate-2", "text": "stalled", "next": "office status"}]
    with db.transaction(con, RUN["id"]):
        watchdog.record_review_episodes(con, RUN, episodes[:1])
        assert watchdog.unrecorded(con, RUN, episodes) == episodes[1:]
        watchdog.record_review_episodes(con, RUN, episodes)
    assert watchdog.unrecorded(con, RUN, episodes) == []
    assert con.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='review.stalled'",
                       (RUN["id"],)).fetchone()[0] == 2


def test_a_reinstall_mark_is_found_by_its_token_among_unreadable_payloads(con):
    with db.transaction(con, RUN["id"]):
        for payload in ("not json", None, json.dumps({"mark": "seen"}), json.dumps({"other": "seen-elsewhere"})):
            con.execute("INSERT INTO events(run_id, kind, audience, summary, payload_json, office_version, created_at) "
                        "VALUES(?, 'office.reinstalled', 'log', 's', ?, 'v', 'now')", (RUN["id"], payload))
    assert root_wake._recorded(con, RUN["id"], "seen") is True
    assert root_wake._recorded(con, RUN["id"], "seen-elsewhere") is False
    assert root_wake._recorded(con, "run-b", "seen") is False


def test_fencing_integration_takes_its_jobs_and_no_other_reviewers(con):
    with db.transaction(con, RUN["id"]):
        for gate, subject in (("g-integration", "integration"), ("g-task", "task")):
            con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, created_at) "
                        "VALUES(?, ?, ?, 'review', 'k', 'running', 'now')", (gate, RUN["id"], subject))
        for job, kind, payload in (("j-integrate", "integrate", {}),
                                   ("j-integration-review", "review_supervise", {"gate_id": "g-integration"}),
                                   ("j-task-review", "review_supervise", {"gate_id": "g-task"})):
            con.execute("INSERT INTO outbox(id, run_id, kind, dedup_key, payload_json, office_version, status, "
                        "created_at) VALUES(?, ?, ?, ?, ?, 'v', 'queued', 'now')",
                        (job, RUN["id"], kind, job, json.dumps(payload)))
    fenced, unstopped = dispatch._fence_integrate_jobs(con, RUN, "test")
    assert sorted(fenced) == ["j-integrate", "j-integration-review"] and unstopped == []
    status = {row["id"]: row["status"] for row in con.execute("SELECT id, status FROM outbox")}
    assert status == {"j-integrate": "failed", "j-integration-review": "failed", "j-task-review": "queued"}
