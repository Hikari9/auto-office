"""#1659: main verification uses the run's pinned check timeout and a timeout is a
typed, resumable UNAVAILABLE result instead of an uncaught TimeoutExpired."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from office import gates, land, paths, prs, state
from office.result import Result

MAIN = "b" * 40
INTEGRATED = "a" * 40


def _setup(monkeypatch, tmp_path: Path, *, code: int = 124, out: str = "", killed: bool = True,
           loaded: str | None = None, cfg: dict | None = None):
    run = {"id": "r1", "repo_root": str(tmp_path), "landing": {"run_checks": ["pytest -q"]},
           "policy": {"verification": cfg or {"check_timeout_seconds": 5400}}}
    started: list[int] = []

    monkeypatch.setattr(prs, "settings", lambda con, run: {"base_branch": "main"})
    monkeypatch.setattr(land, "_git", lambda repo, *args, **kwargs: None)

    def fake_git(repo, *args, **kwargs):
        joined = " ".join(args)
        if "origin/main" in joined:
            return MAIN
        if MAIN in joined:
            return "tree-main"
        return "tree-integrated"

    monkeypatch.setattr(paths, "git", fake_git)
    monkeypatch.setattr(gates, "detached_checkout", lambda run, commit, name, *, purpose: tmp_path)
    monkeypatch.setattr(gates, "remove_checkout", lambda run, checkout: None)
    monkeypatch.setattr(gates, "host_overloaded", lambda: loaded)

    def fake_run_check(cmd, cwd, timeout, env):
        started.append(timeout)
        value = gates._TimedOut(out or f"timed out after {timeout}s\n") if code == 124 and killed else out
        return code, value

    monkeypatch.setattr(gates, "_run_check", fake_run_check)
    real_run = subprocess.run

    def fake_subprocess_run(*args, **kwargs):
        # The old code called subprocess.run(..., timeout=1800) directly; fail it like a timeout.
        if kwargs.get("timeout") is not None:
            raise subprocess.TimeoutExpired(args[0] if args else "check", kwargs["timeout"])
        return real_run(*args, **kwargs)

    monkeypatch.setattr(land.subprocess, "run", fake_subprocess_run)
    return run, started


def test_main_verify_timeout_is_resumable_unavailable(tmp_path, monkeypatch):
    run, started = _setup(monkeypatch, tmp_path, code=124, killed=True)
    with pytest.raises(state.Refused) as info:
        land._verify_main(None, run, INTEGRATED, Result())
    err = info.value
    assert started == [5400]
    assert err.category == "main-checks-unavailable"
    assert "main verification UNAVAILABLE" in err.message
    assert "timed out after 5400s" in err.message
    assert "the run's verification.check_timeout_seconds" in err.message
    assert "the merges" in (err.preserved or "")
    # The run's limit is pinned: raising the config alone would change nothing.
    assert "office land again" in (err.next_step or "") and "office config --run r1 --apply-verification" in err.next_step


def test_main_verify_timeout_under_host_load_names_the_load(tmp_path, monkeypatch):
    load = "host load 90 exceeds 16 (8 CPUs)"
    run, started = _setup(monkeypatch, tmp_path, code=124, killed=True, loaded=load)
    with pytest.raises(state.Refused) as info:
        land._verify_main(None, run, INTEGRATED, Result())
    err = info.value
    assert started == [5400]
    assert err.category == "main-checks-unavailable"
    assert "main verification UNAVAILABLE" in err.message
    assert load in err.message
    assert "office land again" in (err.next_step or "")


def test_main_verify_success_uses_the_pinned_check_timeout(tmp_path, monkeypatch):
    run, started = _setup(monkeypatch, tmp_path, code=0, out="ok\n")
    result = land._verify_main(None, run, INTEGRATED, Result())
    assert result == MAIN
    assert started == [5400]


def test_main_verify_real_failure_keeps_main_checks_failed(tmp_path, monkeypatch):
    run, started = _setup(monkeypatch, tmp_path, code=1, out="test failed\n")
    with pytest.raises(state.Refused) as info:
        land._verify_main(None, run, INTEGRATED, Result())
    err = info.value
    assert started == [5400]
    assert err.category == "main-checks-failed"
    assert "the merges; nothing was deployed" in (err.preserved or "")
