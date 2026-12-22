"""`office status` reads an unknown Hermes provider state as unknown while a Hermes route depends on it (#1700)."""
import pytest

from conftest import approved_run
from office import guide, hermes_access, state


@pytest.mark.approved
def test_status_says_the_hermes_provider_state_is_unknown_before_any_probe(env, monkeypatch, tmp_path):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    approved_run(env)
    monkeypatch.setattr(guide, "effective_routes", lambda con, run, tasks: {"T1": "hermes@1/gpt-6-astra@high"})
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        assert hermes_access.stored()["providers"] is None
        lines = guide.status(con, run).lines
    finally:
        con.close()
    assert "hermes providers: unknown, no successful probe yet" in lines


@pytest.mark.approved
def test_status_says_nothing_about_hermes_without_a_hermes_route(env, monkeypatch, tmp_path):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    approved_run(env)
    monkeypatch.setattr(guide, "effective_routes", lambda con, run, tasks: {"T1": "claude/claude-haiku-5-5@high"})
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        lines = guide.status(con, run).lines
    finally:
        con.close()
    assert not any("hermes providers" in line for line in lines)
