"""#1563: a "root busy" wake hold is bounded and coalesced. All local: no real sessions or models."""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import approved_run
from office import db, dispatch, root_wake, state
from office.util import now_iso, parse_iso

from test_root_wake_723 import events, setup_root
from test_wake_coalesce import block, through


def _setup(env, monkeypatch, status):
    approved_run(env)
    con, run = setup_root(env, monkeypatch)
    pane = {"status": status}
    monkeypatch.setattr(root_wake, "_agent_in_pane", lambda _p: ("root-claude", pane["status"]))
    sent = []
    monkeypatch.setattr(dispatch, "submit_prompt", lambda name, text, **kw: sent.append(text) or "landed")
    return con, run, pane, sent


def _age(con, run, seconds):
    old = (parse_iso(now_iso()) - timedelta(seconds=seconds)).isoformat()
    with db.transaction(con):
        con.execute("UPDATE root_wake_intents SET created_at=?, not_before=NULL WHERE run_id=?", (old, run["id"]))


def _release(con, run):
    with db.transaction(con):
        con.execute("UPDATE root_wake_intents SET not_before=NULL WHERE run_id=?", (run["id"],))


def test_busy_root_within_the_bound_keeps_every_intent_queued(env, monkeypatch):
    con, run, _, sent = _setup(env, monkeypatch, "working")
    block(con, run, "one")
    block(con, run, "two")
    assert root_wake.poll(con, run) == "busy" and not sent
    rows = events(con, run)
    assert rows and all(r["state"] == "retry" and r["last_error"] == root_wake.BUSY_HOLD_REASON for r in rows)
    assert "stalled" not in " ".join(root_wake.lines(con, run))


def test_busy_hold_past_the_bound_records_a_stall_status_reports_and_collapses_to_the_newest(env, monkeypatch):
    con, run, _, sent = _setup(env, monkeypatch, "working")
    block(con, run, "one")
    block(con, run, "two")
    block(con, run, "three")
    assert root_wake.poll(con, run) == "busy"
    _age(con, run, root_wake.BUSY_HOLD_SECONDS + 60)
    assert root_wake.poll(con, run) == "busy" and not sent
    rows = events(con, run)
    live = [r for r in rows if r["state"] == "retry"]
    assert len(live) == 1 and live[0]["event_seq"] == max(r["event_seq"] for r in rows)
    assert live[0]["last_error"].startswith(root_wake.BUSY_STALL_REASON)
    assert [r["state"] for r in rows if r["event_seq"] != live[0]["event_seq"]] == ["settled"] * (len(rows) - 1)
    assert any("stalled: root busy; stalled" in line for line in root_wake.lines(con, run))


def test_a_stall_persists_when_the_newest_intent_is_fresh_at_collapse(env, monkeypatch):
    con, run, _, sent = _setup(env, monkeypatch, "working")
    block(con, run, "one")
    block(con, run, "two")
    assert root_wake.poll(con, run) == "busy"
    oldest = min(r["event_seq"] for r in events(con, run))
    old = (parse_iso(now_iso()) - timedelta(seconds=root_wake.BUSY_HOLD_SECONDS + 60)).isoformat()
    with db.transaction(con):  # only the oldest intent is past the bound; the newest is fresh
        con.execute("UPDATE root_wake_intents SET created_at=?, not_before=NULL WHERE run_id=? AND event_seq=?",
                    (old, run["id"], oldest))
    _release(con, run)
    assert root_wake.poll(con, run) == "busy"
    for _ in range(2):  # later polls must not clear the stall while the root stays busy
        _release(con, run)
        assert root_wake.poll(con, run) == "busy" and not sent
        live = [r for r in events(con, run) if r["state"] == "retry"]
        assert len(live) == 1 and live[0]["last_error"].startswith(root_wake.BUSY_STALL_REASON)
        assert any("stalled: root busy; stalled" in line for line in root_wake.lines(con, run))


def test_after_a_stall_one_wake_with_the_newest_event_goes_out_when_the_root_goes_idle(env, monkeypatch):
    con, run, pane, sent = _setup(env, monkeypatch, "working")
    block(con, run, "one")
    block(con, run, "two")
    assert root_wake.poll(con, run) == "busy"
    _age(con, run, root_wake.BUSY_HOLD_SECONDS + 60)
    assert root_wake.poll(con, run) == "busy"
    newest = max(r["event_seq"] for r in events(con, run))
    pane["status"] = "idle"
    _release(con, run)
    assert root_wake.poll(con, run) == "delivered" and len(sent) == 1
    assert through(sent[0]) == newest
    assert not [r for r in events(con, run) if r["state"] in ("pending", "retry", "claimed")]
    _release(con, run)
    assert root_wake.poll(con, run) == "no-action" and len(sent) == 1


def test_intents_queued_behind_one_busy_hold_coalesce_into_one_delivery(env, monkeypatch):
    con, run, pane, sent = _setup(env, monkeypatch, "working")
    for n in range(4):
        block(con, run, f"decision {n}")
        assert root_wake.poll(con, run) == "busy"
        _release(con, run)
    pane["status"] = "idle"
    assert root_wake.poll(con, run) == "delivered"
    assert len(sent) == 1
    _release(con, run)
    assert root_wake.poll(con, run) == "no-action" and len(sent) == 1


def test_the_bound_is_configurable_and_a_bad_value_falls_back(env, monkeypatch):
    monkeypatch.setenv("OFFICE_WAKE_BUSY_HOLD_SECONDS", "5")
    assert root_wake._busy_hold_seconds() == 5.0
    monkeypatch.setenv("OFFICE_WAKE_BUSY_HOLD_SECONDS", "junk")
    assert root_wake._busy_hold_seconds() == root_wake.BUSY_HOLD_SECONDS
    con, run, _, sent = _setup(env, monkeypatch, "working")
    monkeypatch.setenv("OFFICE_WAKE_BUSY_HOLD_SECONDS", "0")
    block(con, run, "one")
    assert root_wake.poll(con, run) == "busy"
    _age(con, run, 5)
    assert root_wake.poll(con, run) == "busy"
    assert events(con, run)[0]["last_error"].startswith(root_wake.BUSY_STALL_REASON)


# ------------------------------------------------------------------ #1748: only a background agent runs

RULE = "─" * 60
FOOTER = "  Opus 5.6 (low)\n  ⏵⏵ auto mode on · ← 1 agent · ↓ to manage"


def _screen(above="✻ Waiting for 1 background agent to finish", box="❯", footer=FOOTER):
    """A real Claude Code 2.1.358 pane, read while Herdr 0.9.5 reported it as `working`."""
    return f"⏺ Agent(Run sleep 90)\n  ⎿  Backgrounded agent\n\n⏺ launched\n\n{above}\n\n{RULE}\n{box}\n{RULE}\n{footer}\n"


@pytest.mark.parametrize("screen, delivered", [
    (_screen(), True),
    (_screen("✻ Waiting for 2 background agents to finish"), True),
    (_screen("✻ Levitating… (21m 26s · ↓ 4.4k tokens)", footer=FOOTER + " · esc to interrupt"), False),  # a turn runs
    (_screen("✻ Levitating… (2s)"), False),
    (_screen(footer=FOOTER + " · esc to interrupt"), False),  # the next turn has just begun
    (_screen(box="❯ half a sentence"), False),  # unsent text
    (_screen(box="❯ two\n  rows"), False),
    ("✻ Waiting for 1 background agent to finish\n" + _screen("⏺ later output"), False),  # an old line, scrolled up
    (None, False),  # the pane could not be read
])
def test_1748_a_background_agent_alone_does_not_hold_the_wake(env, monkeypatch, screen, delivered):
    real = root_wake._agent_in_pane
    con, run, _, sent = _setup(env, monkeypatch, "working")
    monkeypatch.setattr(root_wake, "_agent_in_pane", real)
    pane = root_wake._binding(con, run["id"])["pane_id"]
    agent = {"pane_id": pane, "agent": "claude", "name": "root-claude", "agent_status": "working"}
    monkeypatch.setattr(dispatch, "_herdr_json", lambda args: {"agents": [agent]} if args[1] == "list" else {"agent": agent})
    monkeypatch.setattr(dispatch, "_herdr_agent_text", lambda name, *extra: screen)
    block(con, run, "one")
    assert root_wake.poll(con, run) == ("delivered" if delivered else "busy")
    assert len(sent) == int(delivered)
