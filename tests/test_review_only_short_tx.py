"""`office review` re-runs a review inside one short write transaction (#1486).

The review-only path used to scan the dispatch history (`gates.tried_reviewer_routes`: a correlated probe of
the whole events table per dispatch) while it held BEGIN IMMEDIATE, so on a large runs.db every other Office
writer, the prompt hooks included, waited on that one lock for minutes. The reads now run first; the
transaction reads the targets again, refuses if they moved, and only writes.
"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from office import candidates, contract, convergence, db, gates, state, version  # noqa: E402
from office.state import Refused  # noqa: E402
from office.util import sha256_obj  # noqa: E402
from office.web import synthetic as syn  # noqa: E402

COMMIT = "a" * 40
PIN = {"as": "codex/gpt-6-luna@high", "cli": None, "external": False, "by": "orchestrator"}


def _seed(path: Path, *, dispatches: int = 120, events: int = 2400) -> None:
    """R1: convergence-v1 run whose lane L-T1 reviews returned no verdict. R2: a v3.1 run whose task T1 is blocked on
    a code review that returned none. Both sit beside other runs' dispatch and event history."""
    con = db.connect(path)
    with db.transaction(con):
        for run_id in ("R1", "R2"):
            syn.insert_run(con, run_id, git_common_dir=f"/x/{run_id}/.git", phase="executing", gear="M")
            con.execute("UPDATE runs SET office_version=?, gates_json=? WHERE id=?",
                        (version.current(), json.dumps({"review_contract": contract.CONVERGENCE} if run_id == "R1" else {}),
                         run_id))
            con.execute("INSERT INTO plans(run_id, version, kind, body, tasks_json, created_by, created_at, content_hash) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (run_id, 1, "plan", "# plan", json.dumps([{"id": "T1", "lane": None, "depends": []}]), "t",
                         syn.ts(0), f"h{run_id}"))
        # R1: T1 accepted, its lane gate done with no reviewer verdict
        syn.insert_task(con, "R1", "T1", status="accepted")
        con.execute("UPDATE tasks SET accepted_revision_id='REV1' WHERE run_id='R1' AND id='T1'")
        landing = {"convergence": {"L-T1": {"status": "unavailable", "commit": COMMIT, "cycle": 1,
                                            "key": sha256_obj([("T1", "REV1")]), "tree": "t" * 40}}}
        con.execute("UPDATE runs SET landing_json=? WHERE id='R1'", (json.dumps(landing),))
        con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, review_status, cycle, scope, "
                    "contract, round, created_at, members_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("GLANE", "R1", "lane", "convergence_review", f"L-T1:{COMMIT}", "done", "UNAVAILABLE", 1, "L-T1",
                     contract.CONVERGENCE, 1, syn.ts(1), '["T1"]'))
        syn.insert_dispatch(con, "DLANE", "R1", role="code_reviewer", ended=True, route="codex/gpt-6-luna/high")
        con.execute("UPDATE dispatches SET gate_id='GLANE' WHERE id='DLANE'")
        # R2: v3.1 task T1 blocked on a code review that returned no verdict
        syn.insert_task(con, "R2", "T1", status="blocked")
        con.execute("UPDATE tasks SET current_revision_id='REV1' WHERE run_id='R2' AND id='T1'")
        con.execute("INSERT INTO gates(id, run_id, subject, task_id, revision_id, kind, input_key, status, verdict, "
                    "round, created_at) VALUES('GTASK','R2','task','T1','REV1','code_review','k','done','UNAVAILABLE',1,?)",
                    (syn.ts(1),))
        syn.insert_dispatch(con, "DTASK", "R2", role="code_reviewer", ended=True, route="claude/claude-opus-5-5/high")
        con.execute("UPDATE dispatches SET gate_id='GTASK' WHERE id='DTASK'")
        # other runs' history the review must not wade through while it holds the write lock
        for i in range(dispatches):
            syn.insert_dispatch(con, f"DX{i}", f"RX{i % 10}", role="code_reviewer", at=i)
            con.execute("UPDATE dispatches SET gate_id=? WHERE id=?", (f"GX{i}", f"DX{i}"))
            con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, created_at) VALUES(?,?,?,?,?,?,?)",
                        (f"GX{i}", f"RX{i % 10}", "lane", "convergence_review", f"L-T{i}:{'b' * 40}", "done", syn.ts(i)))
        for i in range(events):
            con.execute("INSERT INTO events(run_id, kind, audience, dispatch_id, summary, office_version, created_at) "
                        "VALUES(?,?,?,?,?,?,?)", (f"RX{i % 10}", "tick", "orchestrator",
                                                  f"DX{i % dispatches}" if i % 3 == 0 else None, "s", "v", syn.ts(i)))
    con.close()


@pytest.fixture
def path(tmp_path, monkeypatch):
    p = tmp_path / "runs.db"
    _seed(p)
    monkeypatch.setattr(gates.jobs, "kick", lambda *a, **k: None)  # never spawn `office _job`
    return p


@pytest.fixture
def con(path):
    c = db.connect(path)
    yield c
    c.close()


def _probe_write_lock(path: Path) -> None:
    """Take and release the write lock on a second connection with no wait: raises OperationalError if held."""
    other = sqlite3.connect(str(path), timeout=0, isolation_level=None)
    try:
        other.execute("PRAGMA busy_timeout=0")
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
    finally:
        other.close()


def _other_writer(path: Path, sql: str, *args) -> None:
    """Another Office process's write. It gets no wait: a lock the review still holds fails the test at once."""
    other = sqlite3.connect(str(path), timeout=0, isolation_level=None)
    try:
        other.execute("PRAGMA busy_timeout=0")
        other.execute("BEGIN IMMEDIATE")
        other.execute(sql, args)
        other.execute("COMMIT")
    finally:
        other.close()


def _during_reads(monkeypatch, name: str, action, module=gates):
    """Run `action()` each time the review-only path makes the read `module.name`; returns the call log."""
    real, calls = getattr(module, name), []

    def hooked(*args, **kwargs):
        calls.append(args[0].in_transaction)
        action()
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, hooked)
    return calls


def _counts(con):
    return tuple(con.execute(f"SELECT COUNT(*) FROM {t} WHERE run_id=?", (r,)).fetchone()[0]
                 for t, r in (("gates", "R1"), ("outbox", "R1"), ("events", "R1"), ("gates", "R2"), ("outbox", "R2")))


# ------------------------------------------------------------------ the lock is free while the reads run

def test_lane_review_only_reads_the_dispatch_history_before_it_takes_the_write_lock(path, con, monkeypatch):
    calls = _during_reads(monkeypatch, "tried_reviewer_routes", lambda: _probe_write_lock(path))  # raises when held
    trace = []
    con.set_trace_callback(trace.append)
    lines = gates.review_only(con, state.get_run(con, "R1"), "L-T1").lines  # the entry point `office review` runs
    assert calls == [False] and len(lines) == 1 and "convergence review re-run" in lines[0]
    begin = next(i for i, s in enumerate(trace) if s.startswith("BEGIN"))
    history = [i for i, s in enumerate(trace) if "FROM gates g JOIN dispatches d" in s]
    assert history and max(history) < begin and trace[-1] == "COMMIT"  # the history scan precedes BEGIN IMMEDIATE
    assert con.execute("SELECT status FROM gates WHERE run_id='R1' AND id!='GLANE'").fetchone()[0] == "queued"
    assert state.get_run(con, "R1")["landing"]["convergence"]["L-T1"]["status"] == "reviewing"


def test_a_lane_pin_is_checked_and_its_notices_built_before_the_write_lock(path, con, monkeypatch):
    seen = []
    monkeypatch.setattr(candidates, "declared_decision",
                        lambda *a, **k: (seen.append(con.in_transaction), _probe_write_lock(path), {})[2])
    lines = gates.review_only(con, state.get_run(con, "R1"), "L-T1", review_as=PIN["as"]).lines
    assert seen and not any(seen) and f"reviewer {PIN['as']}" in lines[0]
    assert state.get_task(con, "R1", "T1")["review_override"]["as"] == PIN["as"]


def test_task_review_only_reads_the_dispatch_history_before_it_takes_the_write_lock(path, con, monkeypatch):
    calls = _during_reads(monkeypatch, "tried_reviewer_routes", lambda: _probe_write_lock(path))
    res = gates.review_only(con, state.get_run(con, "R2"), "T1")
    assert calls == [False] and "code review re-run" in res.lines[0]
    assert state.get_task(con, "R2", "T1")["status"] == "submitted"
    job = json.loads(con.execute("SELECT payload_json FROM outbox WHERE run_id='R2'").fetchone()[0])
    assert job["exclude_routes"] == ["claude/claude-opus-5-5/high"]  # the route already tried is passed on


def test_the_dispatch_history_scan_no_longer_probes_the_whole_events_table(con):
    where, params = "g.run_id=? AND g.scope=? AND g.kind=? AND g.input_key=?", ("R1", "L-T1", "convergence_review", f"L-T1:{COMMIT}")
    statements = []
    con.set_trace_callback(statements.append)
    assert gates.tried_reviewer_routes(con, where, params) == ["codex/gpt-6-luna/high"]
    con.set_trace_callback(None)
    sql = next(s for s in statements if "dispatch.revoked" in s)  # the statement the function ran, parameters bound
    plan = " | ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql))
    assert "SCAN e" not in plan and "USING INDEX events_run" in plan, plan


def test_a_revoked_dispatch_is_no_failure_of_its_route(con):
    for did, triple in (("DREV", "agy/revoked/high"), ("DCLS", "agy/classified/high"), ("DOK", "agy/failed/high")):
        syn.insert_dispatch(con, did, "R1", role="code_reviewer", ended=True, route=triple)
        con.execute("UPDATE dispatches SET gate_id='GLANE' WHERE id=?", (did,))
    syn.insert_event(con, "R1", "dispatch.revoked", "revoked", dispatch_id="DREV")
    con.execute("UPDATE dispatches SET terminal_classification='revoked' WHERE id='DCLS'")
    assert gates.tried_reviewer_routes(con, "g.id=?", ("GLANE",)) == ["codex/gpt-6-luna/high", "agy/failed/high"]


# ------------------------------------------------------------------ a stale precondition is refused, not overwritten

def _change_lane_pin(path):
    _other_writer(path, "UPDATE tasks SET review_override_json=? WHERE run_id='R1' AND id='T1'",
                  json.dumps({"as": "claude/claude-opus-5-5@high", "by": "user"}))


def _change_lane_gate_status(path):
    _other_writer(path, "UPDATE gates SET review_status='INVALID_RESULT' WHERE id='GLANE'")


@pytest.mark.parametrize("change", [_change_lane_pin, _change_lane_gate_status])
def test_a_lane_review_whose_state_moved_during_the_reads_is_refused_and_writes_nothing(path, con, monkeypatch, change):
    _during_reads(monkeypatch, "tried_reviewer_routes", lambda: change(path))
    before = _counts(con)
    with pytest.raises(Refused) as exc:
        gates.review_only(con, state.get_run(con, "R1"), "L-T1")
    assert exc.value.category == "review-state-changed"
    assert _counts(con) == before and not con.in_transaction
    assert state.get_run(con, "R1")["landing"]["convergence"]["L-T1"]["status"] == "unavailable"
    if change is _change_lane_pin:  # the other writer's pin survives
        assert state.get_task(con, "R1", "T1")["review_override"]["as"] == "claude/claude-opus-5-5@high"


def test_a_lane_review_another_writer_already_settled_is_refused_as_nothing_to_review(path, con, monkeypatch):
    _during_reads(monkeypatch, "tried_reviewer_routes", lambda: _other_writer(
        path, "UPDATE gates SET review_status='COMPLETED', verdict='APPROVED' WHERE id='GLANE'"))
    before = _counts(con)
    with pytest.raises(Refused) as exc:
        gates.review_only(con, state.get_run(con, "R1"), "L-T1")
    assert exc.value.category == "nothing-to-review" and _counts(con) == before


def test_a_task_review_whose_pin_moved_during_the_reads_is_refused_and_writes_nothing(path, con, monkeypatch):
    _during_reads(monkeypatch, "tried_reviewer_routes", lambda: _other_writer(
        path, "UPDATE tasks SET review_override_json=? WHERE run_id='R2' AND id='T1'",
        json.dumps({"as": "claude/claude-opus-5-5@high", "by": "user"})))
    before = _counts(con)
    with pytest.raises(Refused) as exc:
        gates.review_only(con, state.get_run(con, "R2"), "T1")
    assert exc.value.category == "review-state-changed" and _counts(con) == before and not con.in_transaction
    task = state.get_task(con, "R2", "T1")
    assert task["status"] == "blocked" and task["review_override"]["as"] == "claude/claude-opus-5-5@high"


def test_a_task_review_whose_block_cleared_during_the_reads_is_refused_as_nothing_to_review(path, con, monkeypatch):
    _during_reads(monkeypatch, "tried_reviewer_routes", lambda: _other_writer(
        path, "UPDATE tasks SET status='submitted' WHERE run_id='R2' AND id='T1'"))
    before = _counts(con)
    with pytest.raises(Refused) as exc:
        gates.review_only(con, state.get_run(con, "R2"), "T1")
    assert exc.value.category == "nothing-to-review" and _counts(con) == before
