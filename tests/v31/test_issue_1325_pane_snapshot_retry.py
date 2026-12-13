"""#1325: reclaim_pane retries an empty final-text snapshot, then closes the
accepted pane anyway instead of keeping it open."""
from __future__ import annotations

import json

import pytest

from test_pane_reclaim import _col, _data, _dispatch, _fake, _ledger


def _reads(state_file) -> int:
    return sum(1 for c in _data(state_file)["calls"] if c[1:2] == ["read"])


@pytest.mark.approved
def test_always_empty_snapshot_still_closes_the_pane(env, monkeypatch):
    state_file = _fake(env, monkeypatch, text="")
    monkeypatch.setenv("OFFICE_SNAPSHOT_RETRY_DELAY", "0")
    run, did = _dispatch(env, accepted=True)
    from office import dispatch, paths
    assert dispatch.reclaim_pane(run, did) == "closed"
    assert "w1:p7" in _data(state_file)["closed"]
    assert _col(env, did, "pane_closed_at")
    assert not (paths.run_dir(run["id"]) / "dispatches" / did / "pane-final.txt").exists()
    rows = [r for r in _ledger(run) if r.get("result") == "accepted"]
    assert len(rows) == 1 and rows[0]["note"] == "snapshot failed" and not rows[0]["snapshot"]
    assert not any(r.get("kept") for r in _ledger(run))
    con = env.con()
    notes = [r[0] for r in con.execute("SELECT summary FROM events WHERE kind='launch'")]
    con.close()
    assert not any("office dismiss" in n for n in notes), notes
    assert _reads(state_file) > 3  # retried, not a single attempt


@pytest.mark.approved
def test_empty_snapshot_is_retried_until_text_arrives(env, monkeypatch):
    state_file = _fake(env, monkeypatch, text="")
    monkeypatch.setenv("OFFICE_SNAPSHOT_RETRY_DELAY", "0")
    run, did = _dispatch(env, accepted=True)
    from office import dispatch, paths
    calls = {"n": 0}
    real = dispatch._pane_snapshot

    def flaky(name, pane):
        calls["n"] += 1
        return "late final text" if calls["n"] == 3 else ""

    monkeypatch.setattr(dispatch, "_pane_snapshot", flaky)
    assert dispatch.reclaim_pane(run, did) == "closed"
    assert calls["n"] == 3
    snap = paths.run_dir(run["id"]) / "dispatches" / did / "pane-final.txt"
    assert snap.read_text() == "late final text"
    rows = [r for r in _ledger(run) if r.get("result") == "accepted"]
    assert rows[0]["snapshot"] == str(snap) and "note" not in rows[0]
    assert "w1:p7" in _data(state_file)["closed"]


@pytest.mark.approved
def test_keep_panes_and_explicit_and_failed_close_are_unchanged(env, monkeypatch):
    state_file = _fake(env, monkeypatch, text="")
    monkeypatch.setenv("OFFICE_SNAPSHOT_RETRY_DELAY", "0")
    run, did = _dispatch(env, keep=1, accepted=True)
    from office import dispatch
    assert dispatch.reclaim_pane(run, did) == "kept"
    assert "w1:p7" not in _data(state_file).get("closed", [])
    n = _reads(state_file)
    assert dispatch.reclaim_pane(run, did, explicit=True) == "closed"
    assert _reads(state_file) - n <= 3  # explicit path does not retry


@pytest.mark.approved
def test_pane_herdr_cannot_close_is_still_kept_after_empty_snapshot(env, monkeypatch):
    state_file = _fake(env, monkeypatch, text="", close_fails=True)
    monkeypatch.setenv("OFFICE_SNAPSHOT_RETRY_DELAY", "0")
    run, did = _dispatch(env, accepted=True)
    from office import dispatch
    assert dispatch.reclaim_pane(run, did) == "kept"
    assert not _col(env, did, "pane_closed_at")
    assert any(r.get("reason") == "herdr pane close did not close it" for r in _ledger(run))


@pytest.mark.approved
def test_non_accepted_automatic_caller_keeps_pane_on_empty_snapshot(env, monkeypatch):
    state_file = _fake(env, monkeypatch, text="")
    monkeypatch.setenv("OFFICE_SNAPSHOT_RETRY_DELAY", "0")
    run, did = _dispatch(env)
    from office import dispatch
    assert dispatch.reclaim_pane(run, did) == "kept"
    assert "w1:p7" not in _data(state_file).get("closed", [])
    assert not _col(env, did, "pane_closed_at")
    assert any(r.get("reason") == "snapshot failed" and r.get("kept") for r in _ledger(run))
    con = env.con()
    notes = [r[0] for r in con.execute("SELECT summary FROM events WHERE kind='launch'")]
    con.close()
    assert any("office dismiss" in n for n in notes), notes
    assert _reads(state_file) <= 3  # one snapshot attempt, no retry off the accepted path
