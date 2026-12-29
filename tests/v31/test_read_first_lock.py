"""#1699: a command that only reads or polls takes no runs.db write lock until a row needs changing.

Every other Office process waits while a write transaction is open, so `office status`, `office wait` and the job kick that
ran one on every call stalled the machine. Each path now asks first (reads only), opens its transaction only when the
answer is yes, and judges the row again inside it. `tests/txn_guard.py` fails any test in which a process starts inside
one of these transactions, so these tests count the transactions themselves.
"""
from __future__ import annotations

import json
import time

import pytest

from conftest import GOOD_ADD, approved_run
from office import db, dispatch, guide, jobs, lifecycle, rerun, state, watchdog
from office.util import now_iso
from test_issue_1554_lane_stall import _approved_lane, _lane_jobs, _stuck
from test_issue_704_repository_root import _linked, _start
from test_job_ownership import _submitted

from tests import portable_db

_TRANSACTION = db.transaction  # the real one, before any test counts it

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}
DEAD_PID = 2 ** 22 + 12345


class Spy:
    """Counts `db.transaction` entries. `before_lock(fn)` runs fn once, as another process would, just before the next opens."""

    def __init__(self, monkeypatch):
        self.opened = 0
        self._hook = None
        self._muted = False
        real = _TRANSACTION

        def transaction(con, *a, **k):
            if self._muted:  # the other process's own writes are not this command's
                return real(con, *a, **k)
            self.opened += 1
            hook, self._hook = self._hook, None
            if hook:
                self._muted = True
                try:
                    hook()
                finally:
                    self._muted = False
            return real(con, *a, **k)
        monkeypatch.setattr(db, "transaction", transaction)

    def before_lock(self, fn):
        self.opened = 0
        self._hook = fn

    def take(self) -> int:
        opened, self.opened = self.opened, 0
        return opened


@pytest.fixture
def spy(monkeypatch):
    return Spy(monkeypatch)


def _run(con) -> dict:
    return state.get_run(con, con.execute("SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0])


def _elsewhere(env, sql: str, *args) -> None:
    """One committed write from another connection, as another office process would make it."""
    other = db.connect()
    try:
        with _TRANSACTION(other):
            other.execute(sql, args)
    finally:
        other.close()


def _external_run(env):
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": False}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    env.office("status", check=0)  # consume the dispatch events
    env.office("status", check=0)


# ------------------------------------------------------------------ nothing to change: no write transaction


QUIET = {
    "office status": lambda env, con, run: env.office("status", check=0),
    "office wait pass": lambda env, con, run: env.office("wait", "--timeout", "0", "--poll", "0.01"),
    "guide.status": lambda env, con, run: guide.status(con, run, probe_panes=True),
    "guide.wait pass": lambda env, con, run: guide.wait(con, run, timeout=0, poll=0.01),
    "reap_orphans": lambda env, con, run: dispatch.reap_orphans(con, run),
    "settle": lambda env, con, run: lifecycle.settle(con, run),
    "settle_repository": lambda env, con, run: lifecycle.settle_repository(con, run),
    "kick": lambda env, con, run: jobs.kick(con, run["id"]),
    "run_pending": lambda env, con, run: jobs.run_pending(con, run["id"]),
}


@pytest.mark.approved
@pytest.mark.parametrize("name", sorted(QUIET))
def test_a_run_with_nothing_to_change_opens_no_write_transaction(env, spy, monkeypatch, name):
    _external_run(env)
    monkeypatch.setenv("OFFICE_JOBS", "spawn")  # the real kick path: manual and inline mode return early
    con = env.con()
    spy.take()
    QUIET[name](env, con, _run(con))
    assert spy.take() == 0, name


def test_an_approved_lane_with_nothing_to_change_opens_no_write_transaction(env, spy, monkeypatch):
    _approved_lane(env)
    env.office("status", check=0)
    env.office("status", check=0)  # a status marks the closed verdicts it prints as read
    monkeypatch.setenv("OFFICE_JOBS", "spawn")
    con = env.con()
    spy.take()
    run = _run(con)
    for name in ("settle", "reap_orphans", "kick", "guide.status"):  # a wait pass reports the lane's pending close: a write
        QUIET[name](env, con, run)
        assert spy.take() == 0, name


# ------------------------------------------------------------------ each recovery is still made, by the same commands


def _claim_dead(con, job_id: str) -> None:
    con.execute("UPDATE outbox SET status='claimed', attempts=1, claimed_pid=?, claimed_by='office-test' WHERE id=?",
                (DEAD_PID, job_id))


def _events(con, kind: str) -> list:
    return con.execute("SELECT * FROM events WHERE kind=?", (kind,)).fetchall()


@pytest.mark.approved
@pytest.mark.parametrize("command", ["status", "wait"])
def test_a_dead_claim_is_requeued_by_status_and_wait(env, spy, monkeypatch, command):
    con, run, job = _submitted(env, monkeypatch)
    _claim_dead(con, job["id"])
    spy.take()
    env.office(*(["status"] if command == "status" else ["wait", "--timeout", "0", "--poll", "0.01"]))
    assert spy.take() >= 1
    assert con.execute("SELECT status FROM outbox WHERE id=?", (job["id"],)).fetchone()[0] == "queued"
    assert len(_events(con, "job.retry")) == 1


@pytest.mark.approved
def test_a_dead_claim_another_process_finished_in_between_is_left_alone(env, spy, monkeypatch):
    con, run, job = _submitted(env, monkeypatch)
    _claim_dead(con, job["id"])
    spy.before_lock(lambda: _elsewhere(env, "UPDATE outbox SET status='done', claimed_pid=NULL WHERE id=?", job["id"]))
    lifecycle.settle(con, run)
    assert spy.take() == 1  # it asked, saw a dead claim, took the lock, and judged again
    assert con.execute("SELECT status FROM outbox WHERE id=?", (job["id"],)).fetchone()[0] == "done"
    assert _events(con, "job.retry") == [] and _events(con, "job.failed") == []


@pytest.mark.approved
def test_kick_starts_a_queued_job_once_and_then_takes_no_lock(env, spy, monkeypatch):
    con, run, job = _submitted(env, monkeypatch)
    monkeypatch.setenv("OFFICE_JOBS", "spawn")
    spawned = []
    monkeypatch.setattr(jobs, "spawn", lambda job_id, run_id: spawned.append(job_id))
    spy.take()
    assert jobs.kick(con, run["id"]) == 1 and spawned == [job["id"]] and spy.take() == 1
    assert jobs.kick(con, run["id"]) == 0 and spawned == [job["id"]] and spy.take() == 0  # inside the throttle window


@pytest.mark.approved
def test_kick_never_starts_a_job_another_process_finished_in_between(env, spy, monkeypatch):
    con, run, job = _submitted(env, monkeypatch)
    monkeypatch.setenv("OFFICE_JOBS", "spawn")
    spawned = []
    monkeypatch.setattr(jobs, "spawn", lambda job_id, run_id: spawned.append(job_id))
    spy.before_lock(lambda: _elsewhere(env, "UPDATE outbox SET status='done' WHERE id=?", job["id"]))
    assert jobs.kick(con, run["id"]) == 0 and spawned == []
    assert spy.take() == 1


@pytest.mark.approved
def test_an_older_runtime_leaves_the_jobs_of_an_upgraded_run_queued(env, spy, monkeypatch):
    """#1712: an old release's supervisor outlives the upgrade. It neither starts nor claims that run's jobs, and does
    not stamp them as kicked, so the release the run moved to can start them at once."""
    con, run, job = _submitted(env, monkeypatch)
    monkeypatch.setenv("OFFICE_JOBS", "spawn")
    spawned = []
    monkeypatch.setattr(jobs, "spawn", lambda job_id, run_id: spawned.append(job_id))
    pinned = run["office_version"]
    con.execute("UPDATE runs SET office_version='3.999' WHERE id=?", (run["id"],))
    before = dict(con.execute("SELECT * FROM outbox WHERE id=?", (job["id"],)).fetchone())
    spy.take()
    assert jobs.kick(con, run["id"]) == 0 and jobs.kick(con) == 0 and jobs.run_pending(con, run["id"]) == 0
    assert spawned == [] and spy.take() == 0
    assert jobs.execute(con, job["id"]) == 0  # a process started just before the upgrade
    assert dict(con.execute("SELECT * FROM outbox WHERE id=?", (job["id"],)).fetchone()) == before
    assert _events(con, "job.failed") == []
    con.execute("UPDATE runs SET office_version=? WHERE id=?", (pinned, run["id"]))
    assert jobs.kick(con, run["id"]) == 1 and spawned == [job["id"]]


@pytest.mark.approved
def test_a_dead_claim_is_found_by_kick_too(env, spy, monkeypatch):
    con, run, job = _submitted(env, monkeypatch)
    monkeypatch.setenv("OFFICE_JOBS", "spawn")
    monkeypatch.setattr(jobs, "spawn", lambda job_id, run_id: None)
    con.execute("UPDATE outbox SET kicked_at=? WHERE id=?", (now_iso(), job["id"]))
    _claim_dead(con, job["id"])
    spy.take()
    jobs.kick(con, run["id"])
    assert spy.take() == 1 and len(_events(con, "job.retry")) == 1


def _ended_reviewer_gate(con, run, *, gate="Gorph"):
    """A running review gate whose only reviewer has ended, with no job left to finish it."""
    con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, created_at) VALUES(?,?,?,?,?,?,?)",
                (gate, run["id"], "integration", "integration_review", "integration:Iold", "running", "2026-01-01T00:00:00+00:00"))
    con.execute("INSERT INTO dispatches(id, run_id, role, started_at, ended_at, kind, status, launcher, gate_id) "
                "VALUES('Dorph', ?, 'integration_reviewer', ?, ?, 'reviewer', 'exited', 'process', ?)",
                (run["id"], "2026-01-01T00:00:00+00:00", "2026-01-01T00:01:00+00:00", gate))


def _gate_status(con, gate="Gorph") -> str:
    return con.execute("SELECT status FROM gates WHERE id=?", (gate,)).fetchone()[0]


@pytest.mark.approved
def test_a_gate_whose_reviewer_ended_is_closed_by_the_reaper(env, spy, monkeypatch):
    _external_run(env)
    con = env.con()
    run = _run(con)
    _ended_reviewer_gate(con, run)
    spy.take()
    notes = dispatch.reap_orphans(con, run)
    assert spy.take() == 1 and notes == ["gate Gorph closed: its reviewer had ended"]
    assert _gate_status(con) == "done"


@pytest.mark.approved
def test_a_gate_whose_reviewer_another_process_relaunched_in_between_stays_open(env, spy, monkeypatch):
    _external_run(env)
    con = env.con()
    run = _run(con)
    _ended_reviewer_gate(con, run)
    spy.before_lock(lambda: _elsewhere(env, "INSERT INTO dispatches(id, run_id, role, started_at, kind, status, launcher, gate_id) "
                                            "VALUES('Dagain', ?, 'integration_reviewer', ?, 'reviewer', 'running', 'process', 'Gorph')",
                                       run["id"], "2026-01-02T00:00:00+00:00"))
    assert dispatch.reap_orphans(con, run) == []
    assert spy.take() == 1 and _gate_status(con) == "running"


@pytest.mark.approved
def test_a_worker_process_that_exited_is_recorded_lost_by_status(env, spy, monkeypatch):
    _external_run(env)
    con = env.con()
    run = _run(con)
    con.execute("INSERT INTO dispatches(id, run_id, role, started_at, kind, status, launcher, pid) "
                "VALUES('Dgone', ?, 'reviewer', ?, 'reviewer', 'running', 'process', ?)",
                (run["id"], "2026-01-01T00:00:00+00:00", DEAD_PID))
    spy.take()
    env.office("status", check=0)
    row = con.execute("SELECT status, terminal_classification, ended_at FROM dispatches WHERE id='Dgone'").fetchone()
    assert spy.take() >= 1
    assert (row["status"], row["terminal_classification"]) == ("exited", "lost") and row["ended_at"]


@pytest.mark.approved
def test_a_worker_another_process_ended_cleanly_in_between_keeps_its_classification(env, spy, monkeypatch):
    _external_run(env)
    con = env.con()
    run = _run(con)
    con.execute("INSERT INTO dispatches(id, run_id, role, started_at, kind, status, launcher, pid) "
                "VALUES('Dgone', ?, 'reviewer', ?, 'reviewer', 'running', 'process', ?)",
                (run["id"], "2026-01-01T00:00:00+00:00", DEAD_PID))
    spy.before_lock(lambda: _elsewhere(env, "UPDATE dispatches SET status='exited', terminal_classification='clean', "
                                            "ended_at='2026-01-01T00:02:00+00:00' WHERE id='Dgone'"))
    lifecycle.settle(con, run)
    row = con.execute("SELECT terminal_classification FROM dispatches WHERE id='Dgone'").fetchone()
    assert spy.take() == 1 and row[0] == "clean"


def _checks_approved(con, run) -> None:
    con.execute("UPDATE gates SET status='done', verdict='APPROVED' WHERE run_id=? AND kind='checks'", (run["id"],))
    con.execute("UPDATE outbox SET status='done' WHERE run_id=? AND kind='run_checks'", (run["id"],))


@pytest.mark.approved
@pytest.mark.parametrize("command", ["status", "wait"])
def test_a_submitted_task_ready_for_acceptance_is_accepted_by_status_and_wait(env, spy, monkeypatch, command):
    con, run, job = _submitted(env, monkeypatch)
    _checks_approved(con, run)
    spy.take()
    env.office(*(["status"] if command == "status" else ["wait", "--timeout", "0", "--poll", "0.01"]))
    assert spy.take() >= 1
    assert state.get_task(con, run["id"], "T1")["status"] == "accepted"


@pytest.mark.approved
def test_a_submitted_task_whose_review_another_process_reopened_in_between_is_not_accepted(env, spy, monkeypatch):
    con, run, job = _submitted(env, monkeypatch)
    _checks_approved(con, run)
    spy.before_lock(lambda: _elsewhere(env, "UPDATE gates SET status='running', verdict=NULL WHERE kind='checks'"))
    lifecycle.settle(con, run)
    assert spy.take() == 1 and state.get_task(con, run["id"], "T1")["status"] == "submitted"


@pytest.mark.approved
def test_a_gate_whose_job_failed_is_settled_by_settle(env, spy, monkeypatch):
    con, run, job = _submitted(env, monkeypatch)
    con.execute("UPDATE outbox SET status='failed', error='worker process died' WHERE id=?", (job["id"],))
    gate_id = json.loads(job["payload_json"])["gate_id"]
    before = con.execute("SELECT status FROM gates WHERE id=?", (gate_id,)).fetchone()[0]
    spy.take()
    notes = lifecycle.settle(con, run)
    assert spy.take() == 1 and any(gate_id in n for n in notes)
    assert con.execute("SELECT status FROM gates WHERE id=?", (gate_id,)).fetchone()[0] != before


@pytest.mark.approved
def test_a_gate_whose_job_another_process_requeued_in_between_is_not_settled(env, spy, monkeypatch):
    con, run, job = _submitted(env, monkeypatch)
    con.execute("UPDATE outbox SET status='failed', error='worker process died' WHERE id=?", (job["id"],))
    gate_id = json.loads(job["payload_json"])["gate_id"]
    before = con.execute("SELECT status FROM gates WHERE id=?", (gate_id,)).fetchone()[0]
    spy.before_lock(lambda: _elsewhere(env, "UPDATE outbox SET status='queued', error=NULL WHERE id=?", job["id"]))
    assert lifecycle.settle(con, run) == []
    assert spy.take() == 1 and con.execute("SELECT status FROM gates WHERE id=?", (gate_id,)).fetchone()[0] == before


@pytest.mark.parametrize("state_", ["pending-no-job", "unlaunched", "moved-stale"])
@pytest.mark.parametrize("command", ["status", "wait"])
def test_a_stalled_lane_is_requeued_by_status_and_wait(env, spy, monkeypatch, state_, command):
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    _stuck(env, state_)
    assert not _lane_jobs(env, "L-T1", status="queued")
    spy.take()
    env.office(*(["status"] if command == "status" else ["wait", "--timeout", "0", "--poll", "0.01"]))
    assert spy.take() >= 1
    assert _lane_jobs(env, "L-T1", status="queued")
    assert len(_events(env.con(), "convergence.stall")) == 1


def test_a_lane_another_process_already_requeued_in_between_is_not_requeued_twice(env, spy, monkeypatch):
    _approved_lane(env)
    monkeypatch.setenv("OFFICE_JOBS", "manual")
    _stuck(env, "pending-no-job")
    con = env.con()
    run = _run(con)

    def requeue():  # another process's recovery lands first
        other = db.connect()
        try:
            with _TRANSACTION(other):
                from office import convergence
                convergence.recover_stalls(other, _run(other))
        finally:
            other.close()
    spy.before_lock(requeue)
    lifecycle.settle(con, run)
    assert len(_lane_jobs(env, "L-T1", kinds=("converge",), status="queued")) == 1
    assert len(_events(con, "convergence.stall")) == 1


@pytest.mark.parametrize("command", ["status", "wait"])
def test_a_removed_repository_is_reanchored_by_status_and_wait(env, spy, command):
    run, _ = _start(env, env.repo)
    caller = _linked(env)
    _elsewhere(env, "UPDATE runs SET repo_root=? WHERE id=?", str(caller), run["id"])
    env.git("worktree", "remove", "--force", str(caller))
    spy.take()
    env.office(*(["status"] if command == "status" else ["wait", "--timeout", "0", "--poll", "0.01"]))
    assert spy.take() >= 1
    assert _run(env.con())["repo_root"] == str(env.repo) and len(_events(env.con(), "run.repository_reanchored")) == 1


def test_a_repository_another_process_restored_in_between_is_not_reanchored(env, spy):
    run, _ = _start(env, env.repo)
    caller = _linked(env)
    _elsewhere(env, "UPDATE runs SET repo_root=? WHERE id=?", str(caller), run["id"])
    env.git("worktree", "remove", "--force", str(caller))
    con = env.con()
    spy.before_lock(lambda: env.git("worktree", "add", "-q", str(caller), "agent-704"))
    lifecycle.settle_repository(con, _run(con))
    assert spy.take() == 1
    assert _run(con)["repo_root"] == str(caller) and _events(con, "run.repository_reanchored") == []


# ------------------------------------------------------------------ an optional write


def test_an_optional_write_is_owned_by_the_function_that_asked_for_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_OFFICE_STATE_HOME", str(tmp_path / "state"))
    con = db.connect(tmp_path / "runs.db")

    def store():
        with db.try_transaction(con, 0.05):
            return db.in_write_transaction()
    assert store() == f"{__name__}.{store.__qualname__}" and db.in_write_transaction() is None
    con.close()


def test_an_optional_write_gives_up_quickly_when_another_connection_holds_the_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_OFFICE_STATE_HOME", str(tmp_path / "state"))
    con, holder = db.connect(tmp_path / "runs.db"), db.connect(tmp_path / "runs.db")
    holder.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    with pytest.raises(db.LockBusy), db.try_transaction(con, 0.05):
        raise AssertionError("the write lock was not free")
    assert time.monotonic() - started < 2
    holder.execute("ROLLBACK")
    with db.try_transaction(con, 0.05):  # the budget is gone with the attempt: the next write waits as usual
        con.execute("CREATE TABLE IF NOT EXISTS probe(x)")
    if portable_db.is_sqlite(con):
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == int(db.DEFAULT_BUSY_TIMEOUT * 1000)
    con.close()
    holder.close()


# ------------------------------------------------------------------ the progress sample is optional in status


def _busy_executor(env, monkeypatch):
    """T1's executor as a live, busy pane-hosted agent whose screen changes on every look."""
    _external_run(env)
    con = env.con()
    _elsewhere(env, "UPDATE dispatches SET launcher='herdr', pane_id='w1:p1' WHERE role='executor'")
    ticks = iter(range(10**6))
    monkeypatch.setattr(rerun, "agent_activity", lambda d: {"alive": True, "busy": True, "hash": f"h{next(ticks)}",
                                                            "text": "working", "status": "working"})
    return con, _run(con)


def _sample(con) -> str | None:
    return con.execute("SELECT watchdog_progress_hash FROM dispatches WHERE role='executor'").fetchone()[0]


@pytest.mark.approved
def test_status_skips_its_progress_sample_while_another_process_holds_the_lock(env, monkeypatch):
    con, run = _busy_executor(env, monkeypatch)
    holder = db.connect()
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        res = guide.status(con, run, probe_panes=True)
        elapsed = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert res.lines and elapsed < guide.STATUS_LOCK_WAIT * 8 + 2, elapsed
    assert _sample(con) is None  # skipped: not stored, not an error
    guide.status(con, run, probe_panes=True)  # the lock is free again
    assert _sample(con) is not None


@pytest.mark.approved
def test_the_supervisors_own_watchdog_still_stores_the_sample_and_waits_for_the_lock(env, monkeypatch):
    con, run = _busy_executor(env, monkeypatch)
    d = dict(con.execute("SELECT * FROM dispatches WHERE role='executor'").fetchone())
    holder = db.connect()
    holder.execute("BEGIN IMMEDIATE")
    assert watchdog._store(con, d["run_id"], "UPDATE dispatches SET idle_since='x' WHERE id=?", (d["id"],), 0.05) is False
    holder.execute("ROLLBACK")
    holder.close()
    watchdog.check(con, run, d, role="executor", activity={"alive": True, "busy": True, "hash": "z", "text": "t"})
    assert _sample(con) is not None  # no `lock_wait`: the write is not optional


# ------------------------------------------------------------------ #1746: locks another process holds past the wait

BUSY = "database is locked: gave up after 30.1 s waiting for the locks of run x; nothing was written"


def _busy(*_a, **_k):
    raise db.LockBusy(BUSY)


@pytest.mark.approved
def test_1746_a_kick_that_cannot_get_the_locks_leaves_the_queue_for_the_next_command(env, monkeypatch, capsys):
    con, run, job = _submitted(env, monkeypatch)
    monkeypatch.setenv("OFFICE_JOBS", "spawn")
    spawned = []
    monkeypatch.setattr(jobs, "spawn", lambda job_id, run_id: spawned.append(job_id))
    with monkeypatch.context() as m:
        m.setattr(db, "transaction", _busy)
        assert jobs.kick(con, run["id"]) == 0 and not spawned
    said = capsys.readouterr()
    assert "queued work was not started" in said.err and not said.out, said
    assert jobs.kick(con, run["id"]) == 1 and spawned == [job["id"]]


@pytest.mark.approved
def test_1746_an_amendment_whose_diagram_cannot_be_stored_is_reported_as_recorded(env, monkeypatch):
    from office import plan_view
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": False}])
    con = env.con()
    before = _run(con)["plan_version"]
    monkeypatch.setattr(plan_view, "store", _busy)
    code, out = env.office("amend", "T1", "--add-accept", "add(0, 0) returns 0")
    assert code == 0 and f"plan p{before + 1} is recorded, its diagram is not" in out and "nothing was written" not in out, out
    assert _run(con)["plan_version"] == before + 1


@pytest.mark.parametrize("argv, look", [
    (["start", "a goal"], "next: office list; if the run is not there, start it again"),
    (["dispatch", "T1"], "next: office inspect events (the last lines show what this command recorded); repeat")])
def test_1746_a_command_that_cannot_get_the_locks_says_how_to_go_on(monkeypatch, capsys, argv, look):
    from office import cli
    monkeypatch.setattr(cli, "_run", _busy)
    assert cli.main(argv) == 4
    said = "".join(capsys.readouterr())
    assert f"blocked: lock-busy: {BUSY}" in said and look in said
    assert "bug?" not in said and "Traceback" not in said


def test_1746_a_background_job_keeps_its_traceback(monkeypatch):
    from office import cli
    monkeypatch.setattr(cli, "_run", _busy)
    with pytest.raises(db.LockBusy):
        cli.main(["_job", "j1"])
