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


