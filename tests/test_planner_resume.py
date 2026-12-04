"""#1459: a dedicated planner resumes its last session on a contract amendment, or starts fresh and says why.

The decision (dispatch._planner_continuation) runs in the planner's launch job and reuses the executor paths:
adapters.resume_argv (office rerun --resume), rerun.agent_alive, executor_context.limit/session_tokens/_handoff.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_V31 = ROOT / "tests" / "v31"
MANUAL = {"OFFICE_JOBS": "manual"}


def _v31_conftest():
    if "v31_env" not in sys.modules:
        sys.path.insert(0, str(_V31))
        spec = importlib.util.spec_from_file_location("v31_env", _V31 / "conftest.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["v31_env"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["v31_env"]


@pytest.fixture
def cenv(tmp_path, monkeypatch):
    v = _v31_conftest()
    e = v.Env(tmp_path, monkeypatch, contract=None)
    e.trust_snapshots = {}
    return v._activate(e, monkeypatch)

SESSION = "sess-planner-1"
RESUMABLE = {"office_profiles": {"worker": {"herdr_kind": "claude", "interactive": {
    "argv": ["--model", "{model}"], "resume_argv": ["--resume", "{session_id}"]}}}}


def _dedicated_run(env):
    """A dedicated-planner run whose first planner submitted p1 and ended."""
    v = _v31_conftest()
    env.trust()
    env.script(planner=[{"plan": v.PLAN_TWO, "submit": True}],
               plan_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("start", "fixture goal", "--gear", "L", "--planner", "dedicated", "--quote", "use a dedicated planner",
               check=0)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    first = con.execute("SELECT id FROM dispatches WHERE role='planner' ORDER BY started_at LIMIT 1").fetchone()[0]
    return con, run_id, first


def _end_first(con, first, *, session=SESSION, classification="success"):
    con.execute("UPDATE dispatches SET status='exited', terminal_classification=?, ended_at=COALESCE(ended_at, started_at), "
                "session_id=? WHERE id=?", (classification, session, first))
    con.commit()


def _amend(env, *flags):
    code, out = env.office("amend", "T1", "--contract", *flags, "--", "split T1 into parse and render", env=MANUAL)
    assert code == 0, out


def _queued(con, run_id):
    from office import state
    did = state.get_task(con, run_id, "P1")["current_dispatch_id"]
    rows = con.execute("SELECT payload_json FROM outbox WHERE kind='launch_agent'").fetchall()
    payload = next(p for p in (json.loads(r[0]) for r in rows) if p.get("dispatch_id") == did)
    return state.get_dispatch(con, did), payload


@pytest.fixture
def resumable(monkeypatch):
    """Everything a native resume needs, with no real harness, pane or transcript. Armed by _continue, after
    the run is set up, so the fixture planner launches with the real adapters."""
    tokens = {"value": 1_000}

    def arm():
        from office import adapters, dispatch, executor_context, rerun
        real = adapters.load_all

        def load_all():
            out = dict(real())
            for key in list(out) + ["claude", "codex", "fake"]:
                out[key] = {**(out.get(key) or {}), "id": key, **RESUMABLE}
            return out

        monkeypatch.setattr(adapters, "load_all", load_all)
        monkeypatch.setattr(dispatch, "pane_backend", lambda run=None: "herdr")
        monkeypatch.setattr(rerun, "agent_alive", lambda d: False)
        monkeypatch.setattr(executor_context, "session_tokens", lambda d: tokens["value"])

    tokens["arm"] = arm
    return tokens


def _continue(con, run_id, d, payload, resumable=None):
    from office import dispatch, state
    if resumable is not None:
        resumable["arm"]()
    run = state.get_run(con, run_id)
    resume = dispatch._planner_continuation(con, run, d, payload)
    d = state.get_dispatch(con, d["id"])
    return run, d, resume


def _event(con, did):
    row = con.execute("SELECT kind, payload_json FROM events WHERE dispatch_id=? AND kind IN "
                      "('planner.resumed','planner.fresh') ORDER BY seq DESC LIMIT 1", (did,)).fetchone()
    assert row is not None, "every later planner records why it resumed or started fresh"
    return row["kind"], json.loads(row["payload_json"])


def test_amendment_resumes_the_recorded_session_with_a_delta_only_brief(cenv, resumable):
    from office import briefs, dispatch, planpath
    con, run_id, first = _dedicated_run(cenv)
    _end_first(con, first)
    _amend(cenv)
    d, payload = _queued(con, run_id)
    assert d["id"] != first
    run, d, resume = _continue(con, run_id, d, payload, resumable)
    assert resume is not None and resume["parent"] == first and resume["session_id"] == SESSION
    assert resume["argv"][-2:] == ["--resume", SESSION]
    assert d["resumed_from"] == first and d["session_id"] == SESSION
    kind, ev = _event(con, d["id"])
    assert kind == "planner.resumed" and ev["parent"] == first and ev["resumed"] is True
    packet = dispatch.build_packet(con, run, d, "planner", payload)
    brief = briefs.planner_resume_brief(con, run, packet)
    assert "split T1 into parse and render" in brief and planpath.rel(run) in brief
    assert "resumed session" in brief and "office submit" in brief
    full = briefs.planner_brief(con, run, packet)
    assert "FORMAT for" in full and "FORMAT for" not in brief, "the resumed brief carries only the delta"
    assert len(brief) < len(full) / 2
    assert "A1" in briefs.planner_resume_summary(packet)
    code, out = cenv.office("inspect", "task", "P1")
    assert code == 0 and f"resumed from {first}" in out and "resume: resumes" in out, out


def test_rotation_past_the_limit_starts_fresh_with_a_handoff(cenv, resumable):
    from office import briefs, dispatch
    resumable["value"] = 10_000_000  # past executor_context.DEFAULT_THRESHOLD
    con, run_id, first = _dedicated_run(cenv)
    _end_first(con, first)
    _amend(cenv)
    d, payload = _queued(con, run_id)
    run, d, resume = _continue(con, run_id, d, payload, resumable)
    assert resume is None and not d.get("resumed_from")
    kind, ev = _event(con, d["id"])
    assert kind == "planner.fresh" and ev["handoff"] is True and "rotation limit" in ev["reason"]
    assert payload["context_handoff"]["from_dispatch_id"] == first
    packet = dispatch.build_packet(con, run, d, "planner", payload)
    brief = briefs.worker_brief(con, run, packet)
    assert "FRESH PLANNER CONTEXT HANDOFF" in brief and "FORMAT for" in brief
    assert "split T1 into parse and render" in brief


def test_forced_fresh_starts_a_new_session(cenv, resumable):
    con, run_id, first = _dedicated_run(cenv)
    _end_first(con, first)
    _amend(cenv, "--fresh")
    d, payload = _queued(con, run_id)
    assert payload.get("planner_fresh") is True
    run, d, resume = _continue(con, run_id, d, payload, resumable)
    assert resume is None and not d.get("resumed_from") and d.get("session_id") != SESSION
    kind, ev = _event(con, d["id"])
    assert kind == "planner.fresh" and ev["forced"] is True and "--fresh" in ev["reason"]
    code, out = cenv.office("inspect", "task", "P1")
    assert code == 0 and "fresh: fresh session forced" in out, out


def test_fresh_needs_a_contract_amendment(cenv):
    con, run_id, first = _dedicated_run(cenv)
    code, out = cenv.office("amend", "T1", "--fresh", "--", "rename a helper", env=MANUAL)
    assert code != 0 and "--fresh starts a new dedicated planner session" in out, out


def test_missing_session_falls_back_to_fresh(cenv, resumable):
    con, run_id, first = _dedicated_run(cenv)
    _end_first(con, first, session=None)
    _amend(cenv)
    d, payload = _queued(con, run_id)
    run, d, resume = _continue(con, run_id, d, payload, resumable)
    assert resume is None and not d.get("resumed_from")
    kind, ev = _event(con, d["id"])
    assert kind == "planner.fresh" and "no recorded harness session id" in ev["reason"] and ev["forced"] is False


def test_a_failed_last_planner_falls_back_to_fresh(cenv, resumable):
    con, run_id, first = _dedicated_run(cenv)
    _end_first(con, first, classification="crashed")
    _amend(cenv)
    d, payload = _queued(con, run_id)
    _, d, resume = _continue(con, run_id, d, payload, resumable)
    assert resume is None
    assert "not success" in _event(con, d["id"])[1]["reason"]


def test_the_first_planner_records_no_continuation(cenv, resumable):
    from office import dispatch, state
    con, run_id, first = _dedicated_run(cenv)
    resumable["arm"]()
    run = state.get_run(con, run_id)
    assert dispatch._planner_continuation(con, run, state.get_dispatch(con, first), {}) is None
    assert not con.execute("SELECT 1 FROM events WHERE kind IN ('planner.resumed','planner.fresh')").fetchone()
