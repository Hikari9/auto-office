"""The stored Hermes provider result (#1700): what a refresh writes, when it probes, and what a failed probe keeps.

Fake `hermes` scripts stand in for the CLI, and nothing calls a model. Office state lives under tmp_path.
"""
from __future__ import annotations

import os
import shlex
import stat
import types
from pathlib import Path

import pytest

from office import hermes_access, portable, route_policy

AUTH_LIST = """anthropic (2 credentials):
  #1  ANTHROPIC_API_KEY  api_key id=216f00 priority=0 env:ANTHROPIC_API_KEY
  #2  oauth  oauth id=dcfef9 priority=1 exhausted rate_limit (429)

gemini (1 credentials):
  #1  GOOGLE_API_KEY  api_key id=b3c901 priority=0 env:GOOGLE_API_KEY
"""
EXPECTED = {"anthropic": {"credentials": 2, "usable": 1, "exhausted": 1},
            "gemini": {"credentials": 1, "usable": 1, "exhausted": 0}}
SECRETS = ("216f00", "dcfef9", "b3c901", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "env:")


@pytest.fixture
def clock(monkeypatch, tmp_path):
    """Office state under tmp_path, and a clock the test moves by hand."""
    now = [1_000_000.0]
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(hermes_access, "time", types.SimpleNamespace(time=lambda: now[0]))
    return now


def hermes(tmp_path: Path, body: str) -> Path:
    """A `hermes` script that logs each call, then runs `body`. Writing it again swaps its behaviour."""
    exe = tmp_path / "bin" / "hermes"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text(f"#!/bin/sh\necho \"$@\" >> {shlex.quote(str(tmp_path / 'calls.log'))}\n{body}")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return exe


def listing(text: str = AUTH_LIST) -> str:
    return f"cat <<'EOF'\n{text}EOF\n"


def calls(tmp_path: Path) -> int:
    log = tmp_path / "calls.log"
    return len(log.read_text().splitlines()) if log.exists() else 0


def stored_file(tmp_path: Path) -> Path:
    return tmp_path / "state" / hermes_access.STATE_FILE


def test_refresh_stores_provider_names_and_counts_only(clock, tmp_path):
    exe = hermes(tmp_path, listing())
    assert hermes_access.refresh(hermes=str(exe)) == "ok"
    state = hermes_access.stored()
    assert state["providers"] == EXPECTED
    assert state["good_at"] == clock[0] and state["outcome"] == "ok" and state["retry_at"] is None
    text = stored_file(tmp_path).read_text()
    assert not [token for token in SECRETS if token in text]


def test_stored_reads_and_a_fresh_result_run_no_process(clock, tmp_path):
    exe = hermes(tmp_path, listing())
    hermes_access.refresh(hermes=str(exe))
    probes = calls(tmp_path)
    clock[0] += 60
    assert hermes_access.stored()["providers"] == EXPECTED
    assert hermes_access.refresh(hermes=str(exe)) == "fresh"
    assert calls(tmp_path) == probes


def test_a_stale_result_is_probed_again_and_force_probes_a_fresh_one(clock, tmp_path):
    exe = hermes(tmp_path, listing())
    hermes_access.refresh(hermes=str(exe))
    clock[0] += hermes_access.STALE_AFTER_S
    assert hermes_access.refresh(hermes=str(exe)) == "ok" and calls(tmp_path) == 2
    assert hermes_access.refresh(hermes=str(exe), force=True) == "ok" and calls(tmp_path) == 3


def test_no_good_result_yet_is_unknown_not_a_missing_credential(clock, tmp_path):
    assert hermes_access.stored()["providers"] is None
    exe = hermes(tmp_path, "exit 3\n")
    assert hermes_access.refresh(hermes=str(exe)) == "error"
    state = hermes_access.stored()
    assert state["providers"] is None and state["good_at"] is None
    assert state["retry_at"] == clock[0] + hermes_access.BACKOFF_S


def test_a_failed_probe_keeps_the_last_good_result_and_backs_off(clock, tmp_path):
    exe = hermes(tmp_path, listing())
    hermes_access.refresh(hermes=str(exe))
    good = hermes_access.stored()
    exe = hermes(tmp_path, "exit 3\n")
    clock[0] += hermes_access.STALE_AFTER_S
    assert hermes_access.refresh(hermes=str(exe)) == "error"
    state = hermes_access.stored()
    assert state["providers"] == good["providers"] and state["good_at"] == good["good_at"]
    assert state["outcome"] == "error" and state["retry_at"] == clock[0] + hermes_access.BACKOFF_S
    probes = calls(tmp_path)
    clock[0] += 60
    assert hermes_access.refresh(hermes=str(exe)) == "backoff" and calls(tmp_path) == probes
    clock[0] += hermes_access.BACKOFF_S
    assert hermes_access.refresh(hermes=str(exe)) == "error" and calls(tmp_path) == probes + 1
    assert hermes_access.stored()["providers"] == good["providers"]


def test_a_timeout_is_recorded_and_keeps_the_last_good_result(clock, tmp_path, monkeypatch):
    exe = hermes(tmp_path, listing())
    hermes_access.refresh(hermes=str(exe))
    monkeypatch.setattr(hermes_access, "AUTH_LIST_TIMEOUT_S", 0.5)
    exe = hermes(tmp_path, "exec sleep 5\n")
    clock[0] += hermes_access.STALE_AFTER_S
    assert hermes_access.refresh(hermes=str(exe)) == "timeout"
    state = hermes_access.stored()
    assert state["outcome"] == "timeout" and state["providers"] == EXPECTED


def test_an_absent_hermes_writes_nothing(clock, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert hermes_access.refresh() == "absent"
    assert not stored_file(tmp_path).exists()


def test_a_refresh_held_by_another_process_is_skipped(clock, tmp_path):
    exe = hermes(tmp_path, listing())
    (tmp_path / "state").mkdir(parents=True)
    with (tmp_path / "state" / hermes_access.STATE_LOCK).open("a+") as held:
        portable.lock_exclusive(held)
        assert hermes_access.refresh(hermes=str(exe)) == "busy"
        assert calls(tmp_path) == 0 and hermes_access.stored()["providers"] is None
    assert hermes_access.refresh(hermes=str(exe)) == "ok" and calls(tmp_path) == 1


def test_a_corrupt_result_file_is_unknown_and_is_replaced(clock, tmp_path):
    (tmp_path / "state").mkdir(parents=True)
    stored_file(tmp_path).write_text("{not json")
    assert hermes_access.stored()["providers"] is None
    exe = hermes(tmp_path, listing())
    assert hermes_access.refresh(hermes=str(exe)) == "ok"
    assert hermes_access.stored()["providers"] == EXPECTED


def test_a_failed_write_leaves_the_previous_result_whole(clock, tmp_path, monkeypatch):
    exe = hermes(tmp_path, listing())
    hermes_access.refresh(hermes=str(exe))
    before = stored_file(tmp_path).read_text()
    clock[0] += hermes_access.STALE_AFTER_S

    def replace_fails(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(portable, "replace", replace_fails)
    with pytest.raises(OSError):
        hermes_access.refresh(hermes=str(exe))
    assert stored_file(tmp_path).read_text() == before


def test_an_explicit_live_probe_stores_nothing(clock, tmp_path):
    exe = hermes(tmp_path, listing())
    assert hermes_access.auth_status(hermes=str(exe))["gemini"]["usable"] == 1
    assert calls(tmp_path) == 1 and not stored_file(tmp_path).exists()

def test_a_hermes_launch_refreshes_a_stale_result_outside_any_write_transaction(clock, tmp_path, monkeypatch):
    from office import db, dispatch
    exe = hermes(tmp_path, listing())
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    dispatch._refresh_hermes_providers()
    assert calls(tmp_path) == 1 and hermes_access.stored()["providers"] == EXPECTED
    dispatch._refresh_hermes_providers()
    assert calls(tmp_path) == 1, "a fresh result is not probed again"
    clock[0] += hermes_access.STALE_AFTER_S
    con = db.connect()
    try:
        with db.transaction(con):
            dispatch._refresh_hermes_providers()
        assert calls(tmp_path) == 1, "no probe starts inside a write transaction"
        dispatch._refresh_hermes_providers()
        assert calls(tmp_path) == 2
    finally:
        con.close()


def test_a_refresh_that_cannot_write_does_not_stop_the_launch(clock, tmp_path, monkeypatch):
    from office import dispatch

    def cannot_write(**_):
        raise OSError("read-only state home")
    monkeypatch.setattr(hermes_access, "refresh", cannot_write)
    dispatch._refresh_hermes_providers()


EXHAUSTED = """openai (1 credentials):
  #1  OPENAI_API_KEY  api_key id=5064ff priority=0 env:OPENAI_API_KEY exhausted rate_limit (429)

anthropic (1 credentials):
  #1  ANTHROPIC_API_KEY  api_key id=216f00 priority=0 env:ANTHROPIC_API_KEY
"""
OPENAI_ROUTE = {"harness": "hermes", "model_id": "gpt-6.1-sol", "invocation_model_id": "openai:gpt-6.1-sol"}


def on_path(monkeypatch, exe: Path) -> None:
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ.get('PATH', '')}")


def test_reachable_providers_reads_the_stored_result_and_starts_no_process(clock, tmp_path, monkeypatch):
    exe = hermes(tmp_path, listing())
    assert hermes_access.refresh(hermes=str(exe)) == "ok"
    on_path(monkeypatch, exe)
    probes = calls(tmp_path)
    assert hermes_access.reachable_providers() == ["anthropic", "gemini"]
    assert calls(tmp_path) == probes, "a route read starts no hermes process"


def test_an_unknown_result_blocks_no_hermes_route_through_route_policy(clock, tmp_path, monkeypatch):
    exe = hermes(tmp_path, listing())  # the live list lacks openai; a stored unknown must not read as that
    on_path(monkeypatch, exe)
    route_policy.reset_provider_cache()
    assert hermes_access.stored()["providers"] is None
    assert "openai" in hermes_access.reachable_providers()
    assert route_policy.provider_unreachable(OPENAI_ROUTE) is None
    assert calls(tmp_path) == 0


def test_an_exhausted_provider_blocks_while_its_result_is_fresh_and_not_once_stale(clock, tmp_path, monkeypatch):
    exe = hermes(tmp_path, listing(EXHAUSTED))
    assert hermes_access.refresh(hermes=str(exe)) == "ok"
    on_path(monkeypatch, exe)
    probes = calls(tmp_path)
    route_policy.reset_provider_cache()
    assert "no usable openai" in route_policy.provider_unreachable(OPENAI_ROUTE)
    clock[0] += hermes_access.STALE_AFTER_S
    route_policy.reset_provider_cache()
    assert route_policy.provider_unreachable(OPENAI_ROUTE) is None
    assert calls(tmp_path) == probes, "neither the fresh nor the stale read starts a process"
    assert hermes_access.refresh(hermes=str(exe)) == "ok"  # the next launch refreshes it: still exhausted
    route_policy.reset_provider_cache()
    assert "no usable openai" in route_policy.provider_unreachable(OPENAI_ROUTE)


def test_reachable_providers_is_empty_without_a_hermes_on_path(clock, tmp_path, monkeypatch):
    hermes_access.refresh(hermes=str(hermes(tmp_path, listing())))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert hermes_access.reachable_providers() == []


def test_status_line_says_unknown_until_a_probe_succeeds(clock, tmp_path):
    assert hermes_access.status_line() == "hermes providers: unknown, no successful probe yet"
    hermes_access.refresh(hermes=str(hermes(tmp_path, "exit 3\n")))
    assert hermes_access.status_line() == "hermes providers: unknown, no successful probe yet; last probe error"
    clock[0] += hermes_access.BACKOFF_S
    assert hermes_access.refresh(hermes=str(hermes(tmp_path, listing()))) == "ok"
    clock[0] += 240
    assert hermes_access.status_line() == "hermes providers: anthropic, gemini as of 4m ago"
