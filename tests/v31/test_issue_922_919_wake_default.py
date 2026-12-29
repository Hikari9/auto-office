"""#922 and #919: root wake is armed by default, status reports wake, and review gates past a bound are classified.

Herdr agent identity, pane activity and gate ownership are scripted with monkeypatch; no real pane or model is called.
"""
from __future__ import annotations

from pathlib import Path

import pytest


from office import guide, root_wake, watchdog

REPO = Path(__file__).resolve().parents[2]


# --- #922: resume arms wake by default ------------------------------------------------------------------------------


@pytest.mark.parametrize("doc", ["SKILL.md", "docs/orchestrator-reference.md"])
def test_docs_describe_default_on_wake_and_the_turn_rule(doc):
    text = (REPO / doc).read_text()
    assert "is on by default" in text and "`--wake-off`" in text, doc
    assert "run `office wait` in the background and end the turn" in text, doc
    assert "arm `office wait` instead of ending the turn" not in text, doc
    assert "run_in_background: true" in text and "root wake wins" in text, doc
    assert "office wait --timeout 540" in text, doc


def test_root_wake_doc_names_the_background_wait_and_its_single_waiter():
    text = (REPO / "docs/root-wake.md").read_text()
    assert "run `office wait` in the background (one waiter per run: root wake wins while armed)" in text


# --- #919: review gates classified and emitted once per episode -----------------------------------------------------


def test_review_event_kinds_are_actionable_and_their_bounds_come_from_env(monkeypatch):
    assert set(watchdog.REVIEW_EVENT_KINDS) <= root_wake.ACTIONABLE
    assert set(watchdog.REVIEW_EVENT_KINDS) <= guide._URGENT_KINDS
    monkeypatch.setenv("OFFICE_REVIEW_QUEUED_S", "42")
    assert watchdog.threshold("queued_review") == 42
    monkeypatch.setenv("OFFICE_REVIEW_UNREAD_S", "not-a-number")
    assert watchdog.threshold("closed_unread") == 900




def test_1539_a_verdict_shown_once_stays_read_and_names_its_lane(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from office import db
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("AUTO_OFFICE_RUNS_DB", raising=False)
    con, run = db.connect(tmp_path / "data" / "runs.db"), {"id": "run-a"}

    def at(minutes_ago):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()

    def gate(gid, scope, minutes_ago, kind="visual", finished=None):
        con.execute("INSERT INTO gates(id, run_id, subject, kind, scope, input_key, status, created_at, finished_at) "
                    "VALUES(?, 'run-a', 'lane', ?, ?, 'k', 'done', ?, ?)", (gid, kind, scope, at(60), finished or at(minutes_ago)))

    def event(kind, minutes_ago, summary):
        con.execute("INSERT INTO events(run_id, kind, audience, summary, office_version, created_at) "
                    "VALUES('run-a', ?, 'log', ?, 'v', ?)", (kind, summary, at(minutes_ago)))
        return con.execute("SELECT MAX(seq) FROM events").fetchone()[0]

    with db.transaction(con, "run-a"):
        gate("G1", "L-x", 40)
        event("convergence.verdict", 39.5, "L-x2 visual APPROVED (round 1)")  # another lane
        own = event("convergence.verdict", 39, "L-x visual RECHECK (round 1)")
        event("convergence.composed", 38, "L-x composed 0123456789; round 2 visual queued")
        event("plan.amended", 37, "plan p2 (A1, contract)")
    shown = watchdog.unread_verdicts(con, run)
    assert [(v["gate"]["id"], v["seq"]) for v in shown] == [("G1", own)]
    [episode] = watchdog.review_episodes(con, run, probe=False)
    assert episode["text"].startswith("L-x visual review G1 closed") and "the L-x verdict" in episode["next"], episode
    assert "L-x visual review G1" in watchdog.verdict_line(shown[0]["gate"])
    with db.transaction(con, "run-a"):
        watchdog.mark_review_verdicts_read(con, run, shown)
    assert watchdog.unread_verdicts(con, run) == [], "later run-wide events are not a new verdict"
    with db.transaction(con, "run-a"):
        gate("G2", "L-y", 20)
        event("convergence.verdict", 19, "L-y visual APPROVED (round 1)")
    assert [v["gate"]["id"] for v in watchdog.unread_verdicts(con, run)] == ["G2"], "a review that closes later is news"
    with db.transaction(con, "run-a"):  # both reviews of one lane closed in the same moment
        moment = at(10)
        gate("G3", "L-z", 0, "convergence_review", moment)
        gate("G4", "L-z", 0, "visual", moment)
        code = event("convergence.verdict", 9, "L-z convergence APPROVED (round 1)")
        screens = event("convergence.verdict", 8, "L-z visual RECHECK (round 1)")
    found = {v["gate"]["id"]: v["seq"] for v in watchdog.unread_verdicts(con, run)}
    assert found["G3"] == code and found["G4"] == screens, found
    with db.transaction(con, "run-a"):  # no line of its own: the lane's other review does not stand in for it
        moment = at(6)
        gate("G5", "L-w", 0, "convergence_review", moment)
        gate("G6", "L-w", 0, "visual", moment)
        event("convergence.verdict", 5, "L-w visual APPROVED (round 1)")
        event("convergence.composed", 4, "L-w composed 0123456789; round 2 convergence review queued")
    assert {"G5", "G6"} & {v["gate"]["id"] for v in watchdog.unread_verdicts(con, run)} == {"G6"}
    con.close()
