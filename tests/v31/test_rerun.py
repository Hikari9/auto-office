"""office rerun --resume|--fresh and office dismiss (R5-R8, issue #200).

Findings never start an executor on their own; after a worker ends, the
orchestrator picks: resume that session, or start fresh with the findings.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


from conftest import GOOD_ADD, approved_run
from test_adaptive_dispatch import FB1, _approve_current_l, _quota
from host_tools import write_launcher  # noqa: E402

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}

FAKE_HERDR = r'''#!{python}
import json, os, sys

args = sys.argv[1:]
mode = os.environ.get("FAKE_HERDR_AGENT", "gone")
if args[:2] == ["agent", "get"]:
    if mode == "alive":
        print(json.dumps({{"result": {{"agent": {{"name": args[2], "agent_status": "working"}}}}}})); sys.exit(0)
    if mode == "gone":
        sys.stderr.write(json.dumps({{"error": {{"code": "agent_not_found"}}}})); sys.exit(1)
    sys.stderr.write("server unavailable"); sys.exit(1)
print(json.dumps({{"result": {{}}}}))
'''


def _setup(env, monkeypatch, *, session="sess-123", launcher="herdr"):
    route = "claude/claude-opus-5-5@medium"
    # These tests stub the claude adapter; the ranker's default executor is no longer a claude route.
    env.office("route", "allow", route, "--role", "executor", check=0)
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": False}] * 3)
    env.office("dispatch", "T1", "--as", route, env=EXTERNAL, check=0)
    herdr = env.bin / "herdr"
    write_launcher(herdr, FAKE_HERDR.format(python=sys.executable))
    for k, v in EXTERNAL.items():
        monkeypatch.setenv(k, v)
    con = env.con()
    have = {r[1] for r in con.execute("PRAGMA table_info(dispatches)")}
    for col in ("session_id", "resumed_from"):
        if col not in have:  # added by the pane-lifecycle change; tolerate either order
            con.execute(f"ALTER TABLE dispatches ADD COLUMN {col} TEXT")
    did = con.execute("SELECT current_dispatch_id FROM tasks WHERE id='T1'").fetchone()[0]
    con.execute("UPDATE dispatches SET status='exited', terminal_classification='success', ended_at=started_at, "
                "launcher=?, pane_id='w1:p5', session_id=? WHERE id=?",
                (launcher, session, did))
    con.commit()
    return did


def _run(con):
    from office import state
    return state.get_run(con, con.execute("SELECT run_id FROM tasks WHERE id='T1'").fetchone()[0])


RESUMABLE = {"id": "claude", "invocation": {"executable": "claude"}, "effort_mapping": {"high": "high"},
             "office_profiles": {"worker": {"herdr_kind": "claude", "interactive": {
                 "argv": ["--model", "{model}"], "resume_argv": ["--resume", "{session_id}"]}}}}
NO_RESUME = {**RESUMABLE, "office_profiles": {"worker": {"herdr_kind": "claude", "interactive": {"argv": ["--model", "{model}"]}}}}


def test_resume_argv_appends_the_session_or_says_none():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from office import adapters
    args, kind = adapters.resume_argv(RESUMABLE, "worker", session_id="S1", model="m", effort="high", cwd=Path("."))
    assert args == ["--model", "m", "--resume", "S1"] and kind == "claude"
    assert adapters.resume_argv(NO_RESUME, "worker", session_id="S1", model="m", effort="high", cwd=Path(".")) is None


def _launching(env, monkeypatch):
    """A second session for T1 whose launch job is still queued (no pid yet), as
    `office amend --contract` leaves while it relaunches the task to ack."""
    from office import db, dispatch, state
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    con = env.con()
    run = _run(con)
    with db.transaction(con):
        did = dispatch.request_launch(con, run, "T1", role="executor")
    return con, run, did


# Route flags on rerun (#308): `--as` and `--review-as` work like dispatch's, and a rerun
# without `--as` keeps a user override route, checked for quota, and says so.
CODEX = "codex@1/gpt-6-astra@low"


def _planned_executor_ended(env):
    env.office("route", "allow", FB1, "--role", "executor", check=0)
    # #1555: an unclassified run drops its planned Opus primary, so the classified L fixture is used.
    _approve_current_l(env)
    code, out = env.office("dispatch", "T1", env=_quota(env))
    assert code == 0, out
    con = env.con()
    con.execute("UPDATE dispatches SET status='ended', ended_at='2026-10-09T00:00:00+00:00' WHERE task_id='T1'")
    con.execute("UPDATE tasks SET status='changes_required' WHERE id='T1'")
    con.commit()


def _latest(env):
    con = env.con()
    row = con.execute("SELECT id, triple FROM dispatches WHERE task_id='T1' ORDER BY started_at DESC").fetchone()
    return row["id"], row["triple"]


def test_resume_cannot_move_to_another_harness(env):
    _planned_executor_ended(env)
    code, out = env.office("rerun", "T1", "--resume", "--as", FB1, env=_quota(env))
    assert code == 4 and "cannot resume T1 on codex" in out and "--fresh --as codex/gpt-6-astra@low" in out, out
    assert env.con().execute("SELECT COUNT(*) FROM dispatches WHERE task_id='T1'").fetchone()[0] == 1


def test_resume_as_the_same_model_resumes_and_a_model_switch_is_refused(env):
    _planned_executor_ended(env)
    con = env.con()
    con.execute("UPDATE dispatches SET session_id='S1' WHERE task_id='T1'")
    con.commit()
    code, out = env.office("rerun", "T1", "--resume", "--as", "claude/claude-opus-5-5@medium", env=_quota(env))
    assert code == 0 and "resuming" in out, out
    did, _ = _latest(env)
    payload = json.loads(con.execute("SELECT payload_json FROM outbox WHERE dedup_key=?", (f"launch:{did}",)).fetchone()[0])
    argv = payload["resume"]["argv"]
    assert "S1" in argv and "claude-opus-5-5" in argv, argv
    con.execute("UPDATE dispatches SET status='ended', ended_at='2026-10-09T00:00:01+00:00' WHERE id=?", (did,))
    con.execute("UPDATE tasks SET status='changes_required' WHERE id='T1'")
    con.commit()
    code, out = env.office("rerun", "T1", "--resume", "--as", "claude/claude-haiku-5-5@medium", env=_quota(env))
    assert code == 4 and "keeps its model and effort" in out and "--fresh --as" in out, out


def test_rerun_follows_a_route_declared_between_rounds_and_resume_refuses_it(env):
    _planned_executor_ended(env)
    code, out = env.office("amend", "route", "T1", "--as", FB1, "--quote", "astra next round", env=_quota(env))
    assert code == 0, out
    code, out = env.office("rerun", "T1", "--resume", env=_quota(env))
    assert code == 4 and "route was changed since" in out, out
    code, out = env.office("rerun", "T1", "--fresh", env=_quota(env))
    assert code == 0 and f"on {CODEX} (user override) launching" in out, out
    assert _latest(env)[1] == CODEX


def test_resume_as_the_same_route_with_a_quote_reapplies_the_users_override_and_resumes(env):
    _planned_executor_ended(env)
    con = env.con()
    con.execute("UPDATE dispatches SET session_id='S1' WHERE task_id='T1'")
    con.commit()
    code, out = env.office("rerun", "T1", "--resume", "--as", "claude/claude-opus-5-5@medium", "--quote",
                           "keep claude for this fix", env=_quota(env))
    assert code == 0 and "resuming" in out, out
    did, _ = _latest(env)
    override = json.loads(con.execute("SELECT override_json FROM dispatches WHERE id=?", (did,)).fetchone()[0])
    assert override["quote"] == "keep claude for this fix", override
    route = json.loads(con.execute("SELECT route_json FROM dispatches WHERE id=?", (did,)).fetchone()[0])
    assert route["route_authority"]["actor"] == "user" and route["declared"] is True, route
    payload = json.loads(con.execute("SELECT payload_json FROM outbox WHERE dedup_key=?", (f"launch:{did}",)).fetchone()[0])
    assert "S1" in payload["resume"]["argv"], payload
