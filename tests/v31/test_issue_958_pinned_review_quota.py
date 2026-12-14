"""#958: a review pinned to a route in a quota or usage-limit cooldown is not launched into the wall; the review moves to
the next eligible route with a notice and the pin stays. A user-pinned reviewer with no cooldown on its route still runs.
A revoked review job is not a stall for `guide.stalls`. Reviewers are scripted fake harnesses."""
from __future__ import annotations

import json

import pytest

from conftest import approved_run
from test_convergence_contract import APPROVED, _q, _start
from test_lane_gate_revoke import _rewind_to_running, _unavailable_lane
from test_review_reroute import EXECUTOR, PASS, _pin, _reviewer, _triples
from test_rerun import _launching, _setup
from office import dispatch, guide, routing, state

FAR = "2999-01-01T00:00:00+00:00"
NOW = "2026-11-09T00:00:00+00:00"


def _split(route: str) -> tuple[str, str, str]:
    """`codex/gpt-6-luna@xhigh` -> (harness, model, effort)."""
    harness, rest = route.split("/", 1)
    model, effort = rest.rsplit("@", 1)
    return harness, model, effort


def _pin_route(env, route: str) -> None:
    con = env.con()
    con.execute("UPDATE tasks SET review_override_json=? WHERE id='T1'",
                (json.dumps({"as": route, "cli": None, "external": False, "by": "user"}),))
    con.commit()


def _cool(env, route: str, *, expires: str = FAR) -> None:
    """A per-effort demotion cooldown row as Office writes it."""
    harness, model, effort = _split(route)
    name = routing.demotion_key(harness, model, effort)
    con = env.con()
    con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?)", (name, expires, NOW))
    con.commit()


def _fallback_reasons(env) -> list[str]:
    return [json.loads(r["payload_json"])["reason"] for r in _q(env, "SELECT payload_json FROM events WHERE kind='route.fallback'")]


def test_a_lane_review_with_a_cooled_pin_hands_the_review_to_another_route(env):
    _start(env, executor=EXECUTOR, convergence_reviewer=[{"exit": 1}])
    env.office("dispatch", "T1", check=0)
    pinned = _reviewer(env)
    _pin_route(env, pinned)
    _cool(env, pinned, expires=FAR)
    before = len(_triples(env))
    env.script(convergence_reviewer=[{"reply": APPROVED}])
    env.office("review", "L-T1")
    launched = _triples(env)[before:]
    assert launched and pinned not in launched, launched
    assert _pin(env)["as"] == pinned  # the pin stays
    assert any("the pinned route" in r and "is in a cooldown until" in r for r in _fallback_reasons(env)), _fallback_reasons(env)


def test_a_revoked_lane_review_job_is_not_reported_as_a_stall(env):
    _unavailable_lane(env)
    _rewind_to_running(env)
    code, out = env.office("revoke", "L-T1:convergence")
    assert code == 0 and "Jrev" in out, out
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    job = _q(env, "SELECT status, error FROM outbox WHERE id='Jrev'")[0]
    assert job["status"] == "failed" and job["error"].startswith("revoked by orchestrator:"), dict(job)
    assert guide.stalls(con, run) == [], guide.stalls(con, run)

    # Negative controls: a job that failed for any other reason is still a stall, including a harness error
    # that merely starts with "revoked:" (the marker is the orchestrator's, not that word).
    for error in ("harness crashed", "revoked: refresh token", "Revoked by orchestrator? no: auth"):
        con.execute("UPDATE outbox SET error=? WHERE id='Jrev'", (error,))
        con.commit()
        assert any(f"job convergence_review failed: {error}" in s for s in guide.stalls(con, run)), (error, guide.stalls(con, run))


@pytest.mark.approved
def test_a_task_revoke_of_a_queued_launch_is_not_reported_as_a_stall(env, monkeypatch):
    # A31: `office revoke` cancels a queued launch and writes `revoked: <reason>` on its job. That is not a stall.
    _setup(env, monkeypatch, session=None)
    con, run, did = _launching(env, monkeypatch)
    dispatch.revoke(con, run, "T1", "test")
    job = _q(env, f"SELECT status, error FROM outbox WHERE dedup_key='launch:{did}'")[0]
    assert job["status"] == "failed" and job["error"] == "revoked: test", dict(job)
    assert not any("job launch_agent failed" in s for s in guide.stalls(con, run)), guide.stalls(con, run)


@pytest.mark.approved
def test_a_launch_failed_with_revoked_text_and_no_revoke_is_still_a_stall(env, monkeypatch):
    # A31 negative control: a harness error that starts with "revoked:" stays a stall when no revoke was recorded.
    _setup(env, monkeypatch, session=None)
    con, run, did = _launching(env, monkeypatch)
    con.execute("UPDATE outbox SET status='failed', error='revoked: refresh token', finished_at='2026-11-10T00:00:00+00:00' "
                "WHERE dedup_key=?", (f"launch:{did}",))
    con.commit()
    assert any("job launch_agent failed: revoked: refresh token" in s for s in guide.stalls(con, run)), guide.stalls(con, run)


def test_a_fenced_integrate_job_is_a_stall_unless_its_integration_revoke_is_on_record(env):
    # A31: `revoke_integration` fences the integrate job with `revoked: <reason>` and emits the matching event.
    from office import db
    approved_run(env, executor=EXECUTOR, code_reviewer=[{"reply": PASS}])
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    con.execute("INSERT INTO outbox(id, run_id, kind, dedup_key, payload_json, office_version, status, attempts, max_attempts, "
                "created_at, finished_at, error) VALUES('Jint', ?, 'integrate', 'integrate:Jint', '{}', ?, 'failed', 0, 1, "
                "'2026-11-10T00:00:00+00:00', '2026-11-10T00:00:00+00:00', 'revoked: test reason')",
                (run["id"], run["office_version"]))
    con.commit()
    # Negative control: the job text alone, with no integration revoke recorded, is still a stall.
    assert any("job integrate failed: revoked: test reason" in s for s in guide.stalls(con, run)), guide.stalls(con, run)
    with db.transaction(con):
        state.emit(con, run, "integration.revoked", "integration reviews revoked: test reason")
    assert not any("job integrate failed" in s for s in guide.stalls(con, run)), guide.stalls(con, run)
