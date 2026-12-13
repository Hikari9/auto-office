"""#1552: amend options --prs reads the plan's current blast radius and names the real cause."""
import json

import pytest
from conftest import PLAN_ONE, start_inline
from office import run_options
from office.state import Refused
from test_task_prs import github

LOCAL = PLAN_ONE.replace("blast_radius: repo", "blast_radius: local")
QUOTE = ("--quote", "User approved enabling PRs", "--confirm")


def _prs(env):
    con = env.con()
    try:
        return json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])["prs"]
    finally:
        con.close()


def _local_run(env, monkeypatch):
    github(env, monkeypatch)
    env.trust()
    start_inline(env, plan=LOCAL, extra=("--blast-radius", "local"))
    assert _prs(env) == {"enabled": False, "reason": "blast radius is local"}


def _plan_says(env, blast):
    con = env.con()
    try:
        row = con.execute("SELECT version, requirements_json FROM plans ORDER BY version DESC LIMIT 1").fetchone()
        req = json.loads(row[1] or "{}")
        req["blast_radius"] = blast
        con.execute("UPDATE plans SET requirements_json=? WHERE version=?", (json.dumps(req), row[0]))
        con.commit()
    finally:
        con.close()


def test_plan_raised_blast_radius_enables_prs(env, monkeypatch):
    _local_run(env, monkeypatch)
    _plan_says(env, "repo")
    code, out = env.office("amend", "options", "--prs", *QUOTE)
    assert code == 0, out
    assert _prs(env)["enabled"] is True


def test_local_blast_refusal_names_blast_radius_not_github(env, monkeypatch):
    _local_run(env, monkeypatch)
    code, out = env.office("amend", "options", "--prs", *QUOTE)
    assert code == 4 and "blast radius is local" in out, out
    nxt = out.split("next:", 1)[1]
    assert "blast_radius" in nxt and "GitHub/origin" not in nxt, out
    assert _prs(env)["enabled"] is False


def test_github_refusal_keeps_github_next_line(env, monkeypatch):
    github(env, monkeypatch)
    env.trust()
    env.git("remote", "remove", "origin")
    start_inline(env, extra=("--no-prs",))
    code, out = env.office("amend", "options", "--prs", *QUOTE)
    assert code == 4 and "no origin remote" in out and "GitHub/origin" in out, out


def test_confirm_requires_quote_and_confirmation(monkeypatch):
    run = {"id": "8da4ddb9-0000"}
    monkeypatch.setattr(run_options.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(Refused) as no_quote:
        run_options._confirm(run, True, "  ", True)
    assert no_quote.value.category == "user-authorization-required"
    with pytest.raises(Refused) as no_confirm:
        run_options._confirm(run, True, "User approved", False)
    assert no_confirm.value.category == "confirmation-required"
    assert run_options._confirm(run, True, "  User approved  ", True) == "User approved"
