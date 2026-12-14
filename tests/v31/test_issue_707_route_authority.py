"""A named executor route has user authority only with the user's actual words."""
import json
import sqlite3

import pytest

from test_adaptive_dispatch import FB1, L_FALLBACK, _approve_current_l, _quota


def _latest(env):
    return dict(env.con().execute(
        "SELECT * FROM dispatches WHERE task_id='T1' ORDER BY started_at DESC LIMIT 1").fetchone())


def _ended(env):
    con = env.con()
    con.execute("UPDATE dispatches SET status='ended', ended_at=started_at WHERE task_id='T1'")
    con.execute("UPDATE tasks SET status='changes_required' WHERE id='T1'")
    con.commit()


def _events(env):
    return [json.loads(r[0]) for r in env.con().execute(
        "SELECT payload_json FROM events WHERE kind='route.changed' ORDER BY seq")]


@pytest.mark.parametrize("command", ["dispatch", "rerun"])
def test_unquoted_as_records_orchestrator_authority_and_can_be_rerouted(env, command):
    # #1555: a classified L task, so the planned Opus primary is valid and the named route differs from it.
    # An unquoted --as is held to the L floor, so it names the planned Sol medium fallback.
    _approve_current_l(env)
    if command == "rerun":
        env.office("dispatch", "T1", env=_quota(env), check=0)
        _ended(env)
    args = [command, "T1", *(["--fresh"] if command == "rerun" else []), "--as", L_FALLBACK]
    code, out = env.office(*args, env=_quota(env))
    assert code == 0 and "user override" not in out, out
    d = _latest(env)
    route = json.loads(d["route_json"])
    assert not route.get("override") and not route.get("declared"), route
    assert route["route_authority"]["actor"] == "orchestrator"
    assert route["route_authority"]["reason"]
    assert _events(env)[-1]["actor"] == "orchestrator"
    assert "user override" not in _events(env)[-1]["reason"]
    # The named route becomes unavailable; an ordinary evidence reroute can replace it.
    _ended(env)
    code, out = env.office("rerun", "T1", "--fresh", "--reroute", env=_quota(env, codex=1))
    assert code == 0 and _latest(env)["triple"] != d["triple"], out
    assert _events(env)[-1]["actor"] == "orchestrator"


@pytest.mark.parametrize("command", ["dispatch", "rerun"])
def test_quoted_route_keeps_verbatim_authority_through_rerun(env, command):
    _approve_current_l(env)
    if command == "rerun":
        env.office("dispatch", "T1", env=_quota(env), check=0)
        _ended(env)
    quote = "Use Astra for this task; I authorize that route."
    args = [command, "T1", *(["--fresh"] if command == "rerun" else []),
            "--as", FB1, "--quote", quote]
    code, out = env.office(*args, env=_quota(env))
    assert code == 0 and "user override" in out, out
    d = _latest(env)
    route = json.loads(d["route_json"])
    assert route["override"] and route["declared"]
    assert route["route_authority"]["actor"] == "user" and route["route_authority"]["quote"] == quote
    assert json.loads(d["override_json"])["quote"] == quote
    assert _events(env)[-1]["actor"] == "user" and _events(env)[-1]["quote"] == quote
    _ended(env)
    env.office("rerun", "T1", "--fresh", env=_quota(env), check=0)
    inherited = json.loads(_latest(env)["route_json"])
    assert inherited["route_authority"] == route["route_authority"]


@pytest.mark.parametrize("schema_present", [False, True])
def test_ensuring_trust_schema_preserves_the_callers_atomic_rollback(schema_present):
    from office import db, scoring
    con = sqlite3.connect(":memory:", isolation_level=None)
    try:
        con.execute("CREATE TABLE pending_amendment(id TEXT)")
        if schema_present:
            scoring.ensure_trust_schema(con)
        with pytest.raises(RuntimeError, match="cancel amendment"):
            with db.transaction(con):
                con.execute("INSERT INTO pending_amendment VALUES('A1')")
                scoring.ensure_trust_schema(con)
                raise RuntimeError("cancel amendment")
        assert con.execute("SELECT COUNT(*) FROM pending_amendment").fetchone()[0] == 0
        assert not con.in_transaction
    finally:
        con.close()


def test_sticky_recovery_observation_reports_unreadable_evidence_as_a_blocker(monkeypatch):
    from office import dispatch, rerun
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("fixture evidence unavailable")
    monkeypatch.setattr(dispatch, "qualify_recorded_route", unavailable)
    assert "route evidence could not be read" in rerun._sticky_check(None, {}, {}, {"role": "executor"})


