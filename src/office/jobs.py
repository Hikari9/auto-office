"""Durable outbox execution without a daemon.

A transition that needs outside work queues an outbox row in its own
transaction. `kick` starts one short-lived `office _job <id>` per queued row.
Nothing needs to stay running.

Ownership (#403, #404). One job id never has two attempts doing its work:

- The execution lock. `office _job <id>` (the supervisor) takes an exclusive
  flock on `jobs/<id>.lock` before anything else and holds it until the
  attempt is settled. The worker it starts, and every check command the worker
  runs, inherit that lock, so the kernel holds it while any of them lives. A
  spawn that finds the lock held exits without touching the row: a replacement
  check suite can never start beside a previous one that is still running.
  Windows has no lock a child inherits: a lock belongs to the process that took
  it. There the worker takes the lock file's second slot itself and holds it
  for as long as it lives, and each check command runs in a kill-on-close job
  object only the worker holds (`portable.popen_group`, which fails closed), so
  the kernel ends the checks with the worker. The lock reads free only when
  neither slot is held: a worker whose supervisor was killed keeps the job.
- The claim token. The worker claims the row (`queued` -> `claimed`) with a
  fresh token. Every transaction the attempt opens first proves, under the
  write lock, that the row is still `claimed` with its token (db.fenced), so an
  attempt that lost ownership can commit no verdict, finding, task status or
  job result. Its result is recorded as a `job.stale_attempt` audit event.
- Liveness is tri-state (alive, dead, unknown). A claim is reclaimed only on
  proof of death: for a token claim, nothing holds its lock; for a claim made
  by an older runtime, the pid is gone or now names another process. Anything
  that cannot be read (a failed `ps`, an agent sandbox, another host) is
  unknown and is never reclaimed.
- Recovery is deterministic. The supervisor records how its worker ended (exit
  code or signal, stderr tail). A worker that died without settling its claim
  is retried once more if attempts remain; otherwise the job fails and its gate
  becomes UNAVAILABLE with a next step (a checks gate blocks its task so
  `office resume` re-runs it). A dead supervisor is found by any later command
  through the free lock, with the last known ownership facts as diagnostics.

OFFICE_JOBS=inline runs jobs synchronously (tests); OFFICE_JOBS=manual queues
without starting anything.
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import signal
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from office import db, frontdoor, paths, portable, state, storage_rules, version
from office import config as cfg
from office.util import (ALIVE, DEAD, UNKNOWN, claim_identity, claim_liveness, dumps, now_iso, process_start,
                         with_next)

KICK_THROTTLE_SECONDS = 10
LOCK_FD_ENV = "OFFICE_JOB_LOCK_FD"
# Windows cannot hand a lock to a child: a lock there belongs to the process that took it. The supervisor
# holds the first slot of the lock file and tells the worker, with this value instead of a descriptor, to
# take the second (WORKER_SLOT) for itself.
LOCK_HELD = "held-by-supervisor"
WORKER_SLOT = 1
# A spawn waits this long for the lock: a liveness probe holds it for an instant.
LOCK_WAIT_SECONDS = 2.0


def _handlers():
    from office import (board_card, clean_restack, convergence, dispatch, executor_context, gates, plans, prs, visual, integration,
                        land, landing_recovery)
    return {
        "card_publish": board_card.job_publish,
        "converge": convergence.job_converge,
        "clean_restack": clean_restack.job_restack,
        "convergence_review": convergence.job_convergence_review,
        "lane_visual": convergence.job_lane_visual,
        "pr_sync": prs.job_pr_sync,
        "launch_agent": dispatch.job_launch_agent,
        "rotate_executor": executor_context.job_rotate,
        "trial_recovery": dispatch.job_trial_recovery,
        "route_fallback": dispatch.job_route_fallback,
        "route_wait": dispatch.job_route_wait,
        "notify_worker": dispatch.job_notify_worker,
        "run_checks": gates.job_run_checks,
        "review": gates.job_review,
        "review_fallback": gates.job_review_fallback,
        "review_supervise": gates.job_review_supervise,
        "integration_review": integration.job_integration_review,
        "plan_review": plans.job_plan_review,
        "visual_capture": visual.job_capture,
        "visual_review": visual.job_visual_review,
        "integrate": integration.job_integrate,
        "auto_rebase": land.job_auto_rebase,
        "landing_verify": landing_recovery.job_verify,
    }


def handler(kind: str):
    """The function that runs a job of `kind`."""
    return _handlers()[kind]


def mode() -> str:
    return os.environ.get("OFFICE_JOBS", "spawn")


# ------------------------------------------------------------------ the execution lock

def job_dir(run_id: str) -> Path:
    return paths.run_dir(run_id) / "jobs"


def lock_path(run_id: str, job_id: str) -> Path:
    return job_dir(run_id) / f"{job_id}.lock"


def log_path(run_id: str, job_id: str) -> Path:
    return job_dir(run_id) / f"{job_id}.log"


def _children_path(run_id: str, job_id: str) -> Path:
    return job_dir(run_id) / f"{job_id}.children"


def _worker_slot_free(fd: int) -> bool:
    """Windows: whether no worker holds its slot of the lock file. Taken and released at once."""
    try:
        portable.lock_exclusive(fd, blocking=False, slot=WORKER_SLOT)
    except BlockingIOError:
        return False
    portable.unlock(fd, slot=WORKER_SLOT)
    return True


def try_lock(run_id: str, job_id: str, *, wait: float = 0.0, slot: int = 0) -> int | None:
    """An fd holding the job's execution lock, or None when another process holds it. On Windows `slot` picks
    the supervisor's slot (0) or the worker's; the supervisor's is refused while a worker of an earlier attempt
    still holds its own."""
    path = lock_path(run_id, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.time() + wait
    while True:
        try:
            portable.lock_exclusive(fd, blocking=False, slot=slot)
            if portable.IS_WINDOWS and slot == 0 and not _worker_slot_free(fd):
                portable.unlock(fd)
                raise BlockingIOError(errno.EAGAIN, "a worker of an earlier attempt still holds its slot")
            return fd
        except OSError as exc:
            if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES) or time.time() >= deadline:
                os.close(fd)
                if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    return None
                raise
        time.sleep(0.1)


def _lock_state(run_id: str, job_id: str) -> tuple[str, str]:
    try:
        fd = os.open(lock_path(run_id, job_id), os.O_RDONLY)
    except FileNotFoundError:
        return UNKNOWN, "its execution lock file is missing"
    except OSError as exc:
        return UNKNOWN, f"its execution lock cannot be opened ({exc.strerror})"
    try:
        portable.lock_exclusive(fd, blocking=False)
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return ALIVE, "a live process holds its execution lock"
        return UNKNOWN, f"its execution lock cannot be probed ({exc.strerror})"
    else:
        try:
            if portable.IS_WINDOWS and not _worker_slot_free(fd):
                return ALIVE, "a live worker holds its execution lock"
        except OSError as exc:
            return UNKNOWN, f"its execution lock cannot be probed ({exc.strerror})"
        finally:
            portable.unlock(fd)
        return DEAD, "no process holds its execution lock (worker, supervisor and checks are gone)"
    finally:
        os.close(fd)


def claim_state(row) -> tuple[str, str]:
    """(ALIVE | DEAD | UNKNOWN, why) for the owner of a claimed outbox row."""
    row = dict(row)
    if row.get("claim_token"):
        return _lock_state(row["run_id"], row["id"])
    if not row.get("claimed_pid"):
        return DEAD, "the claim names no process"
    return claim_liveness(row["claimed_pid"], row.get("claimed_by"))


def claim_live(row) -> bool:
    """Anything but proof of death: the claim keeps its job."""
    return claim_state(row)[0] != DEAD


# ------------------------------------------------------------------ the current attempt

# (run id, job id, claim token, lock fd) of the attempt this process runs, innermost last.
_ATTEMPTS: list[tuple[str, str, str, int | None]] = []


def attempt_lock_fds() -> tuple[int, ...]:
    """The execution lock a child process of this attempt must inherit, so the
    lock outlives the worker for as long as its check commands run."""
    if portable.IS_WINDOWS:
        return ()
    return tuple(fd for *_, fd in _ATTEMPTS[-1:] if fd is not None)


def register_child(pid: int) -> None:
    """Record a check command's process group, so a supervisor whose worker died
    stops exactly that group (identified by pid and start time) and nothing else."""
    if not _ATTEMPTS:
        return
    run_id, job_id, token, _ = _ATTEMPTS[-1]
    with _children_path(run_id, job_id).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"pgid": pid, "start": process_start(pid), "attempt": token}) + "\n")


@contextlib.contextmanager
def _attempt(run_id: str, job_id: str, token: str, lock_fd: int | None):
    _ATTEMPTS.append((run_id, job_id, token, lock_fd))
    try:
        with db.fenced(job_id, token):
            yield
    finally:
        _ATTEMPTS.pop()


# ------------------------------------------------------------------ recovery

def _note(run_id: str, job_id: str, text: str) -> None:
    """Append one line to the job log; diagnostics never fail the caller."""
    try:
        path = log_path(run_id, job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{now_iso()} office: {text}\n")
    except OSError:
        pass


def _log_tail(run_id: str, job_id: str, since: int = 0, limit: int = 1500) -> str:
    try:
        with log_path(run_id, job_id).open("rb") as fh:
            fh.seek(max(since, 0))
            data = fh.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace")[-limit:].strip()


def _cancel_claim(con, run, job_id: str, kind: str, token: str | None, reason: str) -> None:
    """Settle one claimed row of a terminal run as cancelled (#836): the result
    nothing reads is never written, only the audit event. Caller holds the tx;
    fenced attempts raise StaleAttempt at their next transaction instead."""
    cur = con.execute("UPDATE outbox SET status='cancelled', finished_at=?, claimed_pid=NULL, claim_token=NULL "
                      "WHERE id=? AND status='claimed' AND claim_token=?",
                      (now_iso(), job_id, token))
    if cur.rowcount == 0:
        raise db.StaleAttempt(f"job {job_id} attempt {token} no longer owns its claim")
    state.emit(con, run, "job.cancelled", f"{kind} job {job_id} cancelled: its run is {run['phase']}",
               audience="runtime", payload={"job": job_id, "kind": kind, "why": reason[:200]})
    _note(run["id"], job_id, f"cancelled: its run is {run['phase']} ({reason[:160]}); the attempt records no result")


def _block_terminal_trial(con, run: dict, job: dict) -> None:
    """Settle a launch trial whose recovery cannot run after its run closes."""
    if job["kind"] not in ("launch_agent", "trial_recovery"):
        return
    payload = job.get("payload")
    if not isinstance(payload, dict):
        return
    dispatch_id = payload.get("dispatch_id")
    if not isinstance(dispatch_id, str) or not dispatch_id:
        return
    from office import dispatch
    d = state.get_dispatch(con, dispatch_id)
    if not d or d.get("run_id") != run["id"]:
        return
    trial = dispatch.open_trial(con, dispatch_id)
    if trial:
        task_id = d["task_id"]
        dispatch._recovery_blocked(
            con, run, d, trial, "launch-failed",
            f"a gate no longer allows the fallback (run is {run['phase']})",
            f"office dispatch {task_id} --reroute", exited=True)


def _pause_hold(con, job) -> str | None:
    """The not_before of a build or check job that is retried while its run is paused: it waits for the resume (#1761)."""
    from office import queuecmd
    return queuecmd.integration_hold(con, job["run_id"]) if job["kind"] in state.PAUSE_HELD_JOBS else None


def recover(con, row, reason: str, diag: dict) -> str:
    """Settle a claim whose owner is proven dead: retry it once more while
    attempts remain, else fail the job and make its gate unavailable. Applies
    only while the row still holds that claim. Caller holds the tx."""
    row = dict(row)
    cur = con.execute("SELECT * FROM outbox WHERE id=?", (row["id"],)).fetchone()
    if cur is None or cur["status"] != "claimed" or cur["claim_token"] != row.get("claim_token"):
        return "settled"
    run = state.get_run(con, cur["run_id"])
    job = state.get_job(con, cur["id"])
    if state.is_terminal(run):  # a closed or abandoned run's jobs never retry (#836)
        _cancel_claim(con, run, cur["id"], cur["kind"], cur["claim_token"], reason)
        _block_terminal_trial(con, run, job)
        return "cancelled"
    if cur["attempts"] >= cur["max_attempts"]:
        con.execute("UPDATE outbox SET status='failed', error=?, finished_at=?, claimed_pid=NULL WHERE id=?",
                    (reason[:2000], now_iso(), cur["id"]))
        state.emit(con, run, "job.failed", f"{cur['kind']} failed: {reason[:160]}", payload={"job": cur["id"], **diag})
        on_permanent_failure(con, run, job, reason)
        outcome = "failed"
    else:
        con.execute("UPDATE outbox SET status='queued', error=?, not_before=COALESCE(?, not_before), claimed_pid=NULL, "
                    "claim_token=NULL, kicked_at=NULL WHERE id=?", (reason[:2000], _pause_hold(con, cur), cur["id"]))
        state.emit(con, run, "job.retry", f"{cur['kind']} job {cur['id']} retried ({cur['attempts']}/"
                   f"{cur['max_attempts']} attempts used): {reason[:160]}", audience="runtime",
                   payload={"job": cur["id"], **diag})
        outcome = "requeued"
    _note(cur["run_id"], cur["id"], f"{outcome}: {reason} | " + dumps(diag))
    return outcome


def _dead_claims(con, run_id: str | None) -> list[tuple]:
    """(outbox row, why) for each claim whose owner is proven dead."""
    q = "SELECT * FROM outbox WHERE status='claimed'" + (" AND run_id=?" if run_id else "")
    judged = [(row, *claim_state(row)) for row in con.execute(q, (run_id,) if run_id else ()).fetchall()]
    return [(row, why) for row, liveness, why in judged if liveness == DEAD]


def reclaim_due(con, run_id: str | None = None) -> bool:
    """Whether `reclaim` would write anything. Reads only, so a command asks before it takes the write lock (#1699)."""
    if _dead_claims(con, run_id):
        return True
    from office import convergence
    return bool(run_id) and convergence.stall_recovery_due(con, state.get_run(con, run_id))


def reclaim(con, run_id: str | None = None) -> int:
    """Recover claims whose owner is proven dead. A live or unknown owner keeps
    its claim. Caller holds the transaction."""
    n = 0
    for row, why in _dead_claims(con, run_id):
        diag = {"claim": row["claim_token"], "claimed_by": row["claimed_by"], "pid": row["claimed_pid"],
                "claimed_at": row["claimed_at"], "attempts": row["attempts"], "liveness": why,
                "exit": "not observed: its supervisor is gone too, so no process saw how it ended",
                "log_tail": _log_tail(row["run_id"], row["id"])[-600:] or "(empty)"}
        recover(con, row, f"worker process died: {why}", diag)
        n += 1
    if run_id:
        # #1554, #1183: a convergence lane whose round is queued with no job is the same kind of lost work as a dead
        # claim, and this path runs on every status, resume, wait and job kick.
        from office import convergence
        convergence.recover_stalls(con, state.get_run(con, run_id))
    return n


def on_permanent_failure(con, run: dict, job: dict, err: str, next_step: str | None = None) -> None:
    """A job that cannot complete must leave a visible blocker, never a pass. `next_step` is what the refusal that ended
    it says to do: every blocker names it, whole, after the shortened reason (#1781)."""
    def why(limit: int) -> str:
        return with_next(err[:limit], next_step)

    from office import gates
    gate_id = job["payload"].get("gate_id")
    if gate_id and job["kind"] == "run_checks":
        # Through the gate's own ingestion, so the task is blocked with the
        # reason `office resume` recognizes and re-runs (#404).
        gates.ingest_task_gate(con, run, gate_id, {
            "verdict": "UNAVAILABLE",
            "summary": f"checks could not run ({why(200)}); office resume re-runs them"})
    elif gate_id:
        gates.mark_unavailable(con, run, gate_id, f"{job['kind']} could not run: {why(200)}")
    task_id = job["payload"].get("task_id")
    if job["kind"] == "trial_recovery":
        from office import dispatch
        dispatch.trial_recovery_failed(con, run, job, err, next_step)
        return
    if job["kind"] == "route_fallback" and task_id:
        task = state.get_task(con, run["id"], task_id)
        if (task is None or task["current_dispatch_id"] != job["payload"].get("dispatch_id")
                or task["status"] not in ("running", "launching")):
            return  # the task moved on (a reroute, a new dispatch): this stale fallback blocks nothing
        state.update_task(con, run["id"], task_id, status="blocked", pause_reason=f"route fallback failed: {why(200)}")
        state.emit(con, run, "task.blocked", f"{task_id} route fallback could not run: {why(120)}; "
                   f"office dispatch {task_id} --reroute", task_id=task_id)
        return
    if job["kind"] == "route_wait" and task_id:
        # The wait ended in a refusal: the task is ready again, and the orchestrator dispatches it as usual.
        state.emit(con, run, "route.wait_ended", f"{task_id} waited for a route but its dispatch was refused: "
                   f"{why(160)}; office dispatch {task_id} when ready", task_id=task_id)
        return
    if job["kind"] == "rotate_executor":
        did = job["payload"].get("dispatch_id")
        d = state.get_dispatch(con, did) if did else None
        task = state.get_task(con, run["id"], d["task_id"]) if d else None
        if task and task["current_dispatch_id"] == did and task["status"] in ("running", "launching"):
            state.update_task(con, run["id"], task["id"], status="blocked",
                              pause_reason=f"context rotation failed: {why(180)}")
            handoff = json.loads(d.get("context_handoff_json") or "{}")
            if handoff:
                handoff["phase"], handoff["error"] = "blocked", why(300)
                con.execute("UPDATE dispatches SET context_handoff_json=? WHERE id=?",
                            (dumps(handoff), did))
            state.emit(con, run, "executor.handoff_blocked",
                       f"{task['id']} context rotation failed: {why(120)}; no replacement launched",
                       task_id=task["id"], dispatch_id=did)
        return
    if job["kind"] == "launch_agent" and task_id:
        from office import dispatch
        if dispatch.trial_launch_failed(con, run, job["payload"].get("dispatch_id"), f"launch failed: {err}", next_step):
            return  # a trial's failed launch is recovered (fallback, or a blocker with a next step), not just blocked
        state.update_task(con, run["id"], task_id, status="blocked", pause_reason=f"launch failed: {why(200)}")
        state.emit(con, run, "task.blocked", f"{task_id} could not launch: {why(120)}", task_id=task_id)


# ------------------------------------------------------------------ a terminal run's outstanding jobs (#836)

def _cancel_pending(con, run_id: str, reason: str) -> list[dict]:
    """Cancel every queued or claimed row in the caller's transaction."""
    run = state.get_run(con, run_id)
    rows = [dict(r) for r in con.execute("SELECT * FROM outbox WHERE run_id=? AND status IN ('queued','claimed')",
                                         (run_id,)).fetchall()]
    for row in rows:
        # A claimed identity is the durable stop request. Keep it on the
        # terminal row until closeout confirms the process is gone, so replay
        # after a crash between commit and stop can still find the worker.
        con.execute("UPDATE outbox SET status='cancelled', finished_at=? "
                    "WHERE id=? AND status=?", (now_iso(), row["id"], row["status"]))
        if run:
            state.emit(con, run, "job.cancelled", f"{row['kind']} job {row['id']} cancelled: {reason}",
                       audience="runtime", payload={"job": row["id"], "kind": row["kind"], "was": row["status"]})
        _note(run_id, row["id"], f"cancelled: {reason}")
    return rows


def cancel_run_jobs_in_transaction(con, run_id: str, reason: str = "its run is closed") -> list[dict]:
    """Cancel every pending job while the caller commits the run's terminal state."""
    return _cancel_pending(con, run_id, reason)


def stop_cancelled_jobs(con, rows: list[dict]) -> list[str]:
    """Stop live attempts and clear their durable stop request once gone."""
    stopped = []
    from office import util
    for row in rows:
        if row["status"] not in ("claimed", "cancelled") or row.get("claimed_pid") is None:
            continue
        signaled = _stop_claim(row)
        if signaled:
            stopped.append(row["id"])
        if not util.claim_signalable(row["claimed_pid"], row.get("claimed_by")):
            with db.transaction(con, row["run_id"]):
                con.execute("UPDATE outbox SET claimed_pid=NULL, claimed_by=NULL, claim_token=NULL "
                            "WHERE id=? AND status='cancelled' AND claim_token=?",
                            (row["id"], row.get("claim_token")))
    return stopped


def _stop_claim(row: dict) -> bool:
    """Stop a cancelled job's live attempt: its claimant process first (so no
    next check command can be started), then any check group the attempt left
    registered and still running. Only a claimant whose recorded start time
    proves the pid is still the job's own process is signalled, the way a
    revoke is (#453)."""
    from office import dispatch
    from office.util import claim_signalable
    stopped = claim_signalable(row["claimed_pid"], row["claimed_by"]) and dispatch._killpg(row["claimed_pid"])
    _stop_children(row["run_id"], row["id"])
    return stopped


def cancel_run_jobs(con, run_id: str, reason: str = "its run is closed") -> dict:
    """Sweep pending rows from an already-closed run and stop claimed attempts.

    Normal terminal transitions cancel jobs in their own transaction. This
    remains for replaying closeout on runs closed by older Office versions.
    Late results are rejected by the attempt's fencing; no row is requeued."""
    with db.transaction(con, run_id):
        rows = _cancel_pending(con, run_id, reason)
        pending_ids = {row["id"] for row in rows}
        rows.extend(dict(r) for r in con.execute(
            "SELECT * FROM outbox WHERE run_id=? AND status='cancelled' AND claimed_pid IS NOT NULL",
            (run_id,)).fetchall() if r["id"] not in pending_ids)
    stopped = stop_cancelled_jobs(con, rows)
    return {"cancelled": sum(row["status"] != "cancelled" for row in rows),
            "kinds": sorted({row["kind"] for row in rows if row["status"] != "cancelled"}),
            "stopped": stopped}


# ------------------------------------------------------------------ starting jobs

def _serves(pinned: str | None) -> bool:
    """Whether this runtime may run a job of a run pinned to `pinned` (none recorded: the attempt itself refuses it)."""
    return not pinned or version.serves(pinned, version.current())


def _unserved(con, run_id: str | None) -> tuple[str, list[str]]:
    """SQL that leaves out the queued jobs of runs this runtime may not operate, and its arguments. An older release's
    supervisor outlives an upgrade: those jobs stay queued for the release the run moved to (#1712)."""
    q, args = ("SELECT DISTINCT o.run_id, r.office_version FROM outbox o JOIN runs r ON r.id=o.run_id "
               "WHERE o.status='queued'"), []
    if run_id:
        q += " AND o.run_id=?"
        args.append(run_id)
    skip = [r["run_id"] for r in con.execute(q, args).fetchall() if not _serves(r["office_version"])]
    return (f" AND run_id NOT IN ({','.join('?' * len(skip))})" if skip else ""), skip


def kick(con, run_id: str | None = None) -> int:
    """Start processes for runnable queued jobs. Safe to call from any command."""
    if mode() == "manual":
        return 0
    if mode() == "inline":
        return run_pending(con, run_id)
    if run_id is None:  # one run at a time: a recovery and its kick marks never lock a second run
        return sum(kick(con, rid) for rid in _runs_with_jobs(con))
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=KICK_THROTTLE_SECONDS)).isoformat()
    q = ("SELECT id, run_id FROM outbox WHERE status='queued' AND (not_before IS NULL OR not_before<=?) "
         "AND (kicked_at IS NULL OR kicked_at<?)")
    args = [now.isoformat(), cutoff]
    if run_id:
        q += " AND run_id=?"
        args.append(run_id)
    if con.execute(q + " LIMIT 1", args).fetchone() is None and not reclaim_due(con, run_id):
        return 0
    clause, skip = _unserved(con, run_id)  # after the first look, so a poll with nothing due pays nothing for it
    if clause:
        q, args = q + clause, args + skip
        if con.execute(q + " LIMIT 1", args).fetchone() is None and not reclaim_due(con, run_id):
            return 0
    version.current()  # a recovery writes events, which name it; a source checkout asks git the first time
    try:
        with db.transaction(con, run_id, rules=storage_rules.DISPATCHING):
            reclaim(con, run_id)
            rows = con.execute(q, args).fetchall()
            for row in rows:
                con.execute("UPDATE outbox SET kicked_at=? WHERE id=?", (now.isoformat(), row["id"]))
    except db.LockBusy:
        # The caller's own change is committed: failing it here would say "nothing was written" about it (#1746).
        print(f"notice: run {run_id[:8]}: queued work was not started, the run's locks were busy. What this command "
              "recorded stays; the next office command starts the queue", file=sys.stderr)
        return 0
    for row in rows:
        spawn(row["id"], row["run_id"])
    return len(rows)


def _child_cwd(run_id: str) -> str | None:
    """Where a job process starts. A command a worker ran in its worktree must not hand that directory to the
    job it spawns: `python -m office` puts the working directory first on sys.path, so a file the agent left
    there would run as Office. Inside the worktrees, the job starts in the run's own directory instead."""
    try:
        Path.cwd().resolve().relative_to(paths.worktrees_dir().resolve())
    except (ValueError, OSError):
        return None
    return str(paths.run_dir(run_id))


def spawn(job_id: str, run_id: str) -> None:
    argv, extra_env = frontdoor.current_argv()
    env = dict(os.environ)
    env.update(extra_env)
    env.pop(frontdoor.HOP_ENV, None)
    env.pop(LOCK_FD_ENV, None)
    env.pop("OFFICE_WORKER_TAG", None)  # a job is not the worker that kicked it: the tag would name the job's processes
    path = log_path(run_id, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    log = open(path, "ab")
    try:
        # detached: a job outlives the command that kicked it, an agent's `office submit` included
        portable.popen_detached(argv + ["_job", job_id], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                env=env, close_fds=True, cwd=_child_cwd(run_id))
    finally:
        log.close()


def _runs_with_jobs(con) -> list[str]:
    return [r["run_id"] for r in con.execute("SELECT DISTINCT run_id FROM outbox WHERE status IN ('queued','claimed') "
                                      "ORDER BY run_id").fetchall()]


def run_pending(con, run_id: str | None = None, limit: int = 200) -> int:
    """Synchronously drain runnable jobs (inline mode and tests)."""
    done = 0
    for _ in range(limit):
        for rid in [run_id] if run_id else _runs_with_jobs(con):
            if reclaim_due(con, rid):
                with db.transaction(con, rid, rules=storage_rules.DISPATCHING):
                    reclaim(con, rid)
        q = "SELECT id FROM outbox WHERE status='queued' AND (not_before IS NULL OR not_before<=?)"
        args = [now_iso()]
        if run_id:
            q += " AND run_id=?"
            args.append(run_id)
        clause, skip = _unserved(con, run_id)
        row = con.execute(q + clause + " ORDER BY created_at NULLS FIRST LIMIT 1", args + skip).fetchone()
        if row is None:
            break
        execute(con, row["id"])
        done += 1
    return done


# ------------------------------------------------------------------ one attempt

def new_token() -> str:
    return "A" + uuid.uuid4().hex[:12]


def execute(con, job_id: str, *, token: str | None = None, lock_fd: int | None = None,
            lock_held: bool = False) -> int:
    """Claim and run one job as one fenced attempt. Returns a process exit code.
    Without `lock_fd` (inline mode, tests) the attempt takes the lock itself,
    unless `lock_held`: on Windows its supervisor holds the lock and this process its own slot (`_worker`)."""
    row = con.execute("SELECT run_id, status FROM outbox WHERE id=?", (job_id,)).fetchone()
    if row is None or row["status"] != "queued":
        return 0
    own = lock_fd is None and not lock_held
    if own:
        lock_fd = try_lock(row["run_id"], job_id, wait=LOCK_WAIT_SECONDS)
        if lock_fd is None:
            _note(row["run_id"], job_id, "not started: an earlier attempt's processes still hold the execution lock")
            return 0
    token = token or new_token()
    from office import queuecmd  # a job held by a pause that came after this process was started stays queued (#1710)
    try:
        claimant = claim_identity(os.getpid())  # the start time tells this process from a later one with its pid
        with db.transaction(con, row["run_id"]):
            pinned = con.execute("SELECT office_version FROM runs WHERE id=?", (row["run_id"],)).fetchone()
            if pinned and not _serves(pinned["office_version"]):  # the run moved on after this process was started
                _note(row["run_id"], job_id, f"left queued: runtime {version.current()} may not operate a run pinned to "
                      f"{pinned['office_version']}")
                return 0
            cur = con.execute("UPDATE outbox SET status='claimed', claimed_pid=?, claimed_by=?, claimed_at=?, claim_token=?, "
                              "attempts=attempts+1 WHERE id=? AND status='queued' AND COALESCE(not_before, '')<>?",
                              (os.getpid(), claimant, now_iso(), token, job_id, queuecmd.INTEGRATION_HELD))
            if cur.rowcount == 0:
                return 0
        with _attempt(row["run_id"], job_id, token, lock_fd):
            return _run_attempt(con, job_id, token)
    finally:
        if own:
            os.close(lock_fd)


def _run_attempt(con, job_id: str, token: str) -> int:
    job = state.get_job(con, job_id)
    run = state.get_run(con, job["run_id"])
    try:
        if state.is_terminal(run):  # the close beat this attempt to it (#836)
            _retire(con, run, job, token)
            return 0
        if not (version.serves(run["office_version"], job["office_version"])
                and version.serves(run["office_version"], job["payload"].get("office_version"))):
            raise state.Refused("packet-version-mismatch",
                                f"job {job_id} carries {job['payload'].get('office_version')} but run is pinned to "
                                f"{run['office_version']}")
        if not version.serves(run["office_version"], version.current()):
            raise state.Refused("runtime-version-mismatch",
                                f"runtime {version.current()} will not execute a job for a run pinned to "
                                f"{run['office_version']}")
        if run.get("gear") and run["gear"] not in cfg.GEARS:
            # A run pinned to a gear this release removed: user commands refuse it, so its queued work must too.
            raise state.Refused("gear-removed", f"job {job_id} belongs to a run pinned to gear {run['gear']!r}, "
                                "which Office no longer has; end it with office close --abandon")
        handler = _handlers()[job["kind"]]
        result = handler(con, run, job) or {}
        with db.transaction(con, run["id"]):
            # The terminal row keeps its claim token as provenance; only the live pid is released.
            cur = con.execute("UPDATE outbox SET status='done', result_json=?, finished_at=?, claimed_pid=NULL "
                              "WHERE id=? AND status='claimed' AND claim_token=?",
                              (dumps(result), now_iso(), job_id, token))
            if cur.rowcount == 0:
                raise db.StaleAttempt(f"job {job_id} attempt {token} no longer owns its claim")
    except db.StaleAttempt as exc:
        _stale(con, run, job, token, str(exc))
        return 1
    except Exception as exc:  # recorded, never swallowed
        err = f"{type(exc).__name__}: {exc}"
        tb = traceback.format_exc(limit=8)
        try:
            with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
                row = con.execute("SELECT attempts, max_attempts FROM outbox WHERE id=? AND status='claimed' "
                                  "AND claim_token=?", (job_id, token)).fetchone()
                current_run = state.get_run(con, run["id"])
                if row is None or state.is_terminal(current_run):
                    raise db.StaleAttempt(f"job {job_id} attempt {token} lost its claim or its run closed")
                permanent = isinstance(exc, state.Refused) or row["attempts"] >= row["max_attempts"]
                if permanent:
                    cur = con.execute("UPDATE outbox SET status='failed', error=?, finished_at=?, claimed_pid=NULL "
                                      "WHERE id=? AND status='claimed' AND claim_token=?",
                                      (err[:2000], now_iso(), job_id, token))
                    if cur.rowcount == 0:
                        raise db.StaleAttempt(f"job {job_id} attempt {token} lost its claim")
                    step = getattr(exc, "next_step", None)
                    state.emit(con, run, "job.failed", f"{job['kind']} failed: {err[:160]}",
                               payload={"job": job_id, "claim": token, "traceback": tb, "next_step": step})
                    on_permanent_failure(con, run, job, err, step)
                else:
                    backoff = (datetime.now(timezone.utc) + timedelta(seconds=15 * row["attempts"])).isoformat()
                    cur = con.execute("UPDATE outbox SET status='queued', error=?, not_before=?, claimed_pid=NULL, "
                                      "claimed_by=NULL, claim_token=NULL, kicked_at=NULL WHERE id=? "
                                      "AND status='claimed' AND claim_token=?",
                                      (err[:2000], _pause_hold(con, job) or backoff, job_id, token))
                    if cur.rowcount == 0:
                        raise db.StaleAttempt(f"job {job_id} attempt {token} lost its claim")
        except db.StaleAttempt as stale:
            _stale(con, run, job, token, f"{stale} (its own failure was {err[:200]})")
            return 1
        sys.stderr.write(tb)
        if mode() != "inline":
            with db.unfenced():
                kick(con, run["id"])  # a failure may have queued its own recovery
        return 1
    state.write_projection(con, run["id"])
    from office import board_card
    with db.unfenced():
        board_card.sweep(con, state.get_run(con, run["id"]))  # the run's board card, if it has one
    if mode() != "inline":
        with db.unfenced():
            kick(con, run["id"])
    return 0


def _retire(con, run: dict, job: dict, token: str) -> None:
    """A job attempt whose run is already terminal: it settles its own claim as
    cancelled and records only the audit event (#836). A result for a closed
    run is never written; if the close already cancelled the row, this raises
    StaleAttempt and the discard is audit-free either way."""
    try:
        with db.transaction(con, run["id"], rules=storage_rules.TRIAL_EVENTS):
            _cancel_claim(con, run, job["id"], job["kind"], token, "the attempt saw the closed run")
            _block_terminal_trial(con, run, job)
    except db.StaleAttempt:
        _stale(con, run, job, token, f"its run is {run['phase']}")


def _stale(con, run: dict, job: dict, token: str, why: str) -> None:
    """An attempt that lost its claim: its result is audit evidence only."""
    with db.unfenced():
        with db.transaction(con, run["id"]):
            state.emit(con, run, "job.stale_attempt", f"{job['kind']} job {job['id']} attempt {token} lost its claim; "
                       f"its result was discarded: {why[:200]}", audience="runtime",
                       payload={"job": job["id"], "claim": token, "why": why})
    _note(run["id"], job["id"], f"attempt {token} discarded: {why}")
    sys.stderr.write(f"office: {why}\n")


# ------------------------------------------------------------------ supervisor and worker

def main_job(job_id: str, attempt: str | None = None) -> int:
    if attempt:
        return _worker(job_id, attempt)
    return _supervise(job_id)


def _worker(job_id: str, token: str) -> int:
    fd = os.environ.get(LOCK_FD_ENV)
    lock_fd = int(fd) if fd and fd.isdigit() else None
    con = db.connect()
    try:
        if fd == LOCK_HELD:
            row = con.execute("SELECT run_id FROM outbox WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return 0
            # Windows: this process's own proof that the attempt lives. Without it, killing the supervisor alone
            # would free the lock while this worker and its checks ran on, and a second attempt could start.
            slot_fd = try_lock(row["run_id"], job_id, wait=LOCK_WAIT_SECONDS, slot=WORKER_SLOT)
            if slot_fd is None:
                _note(row["run_id"], job_id, f"attempt {token}: worker {os.getpid()} not started: a worker of an "
                                             "earlier attempt still holds the execution lock; the job stays queued")
                return 0
            try:
                return execute(con, job_id, token=token, lock_held=True)
            finally:
                os.close(slot_fd)
        if lock_fd is None:
            return execute(con, job_id, token=token)
        return execute(con, job_id, token=token, lock_fd=lock_fd)
    finally:
        con.close()


def _describe_exit(code: int) -> str:
    if code < 0:
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = f"signal {-code}"
        return f"killed by {name}"
    return f"exited with code {code}"


def _supervise(job_id: str) -> int:
    """Hold the job's execution lock, run one worker attempt under it, and
    settle a claim the worker left behind when it died (#404)."""
    con = db.connect()
    try:
        row = con.execute("SELECT run_id, status FROM outbox WHERE id=?", (job_id,)).fetchone()
        if row is None or row["status"] != "queued":
            return 0
        run_id = row["run_id"]
        lock_fd = try_lock(run_id, job_id, wait=LOCK_WAIT_SECONDS)
        if lock_fd is None:
            _note(run_id, job_id, f"supervisor {os.getpid()} not started: an earlier attempt's processes still hold "
                                  "the execution lock; the job stays queued")
            return 0
        try:
            return _supervise_locked(con, run_id, job_id, lock_fd)
        finally:
            os.close(lock_fd)
    finally:
        con.close()


def _supervise_locked(con, run_id: str, job_id: str, lock_fd: int) -> int:
    token = new_token()
    argv, extra_env = frontdoor.current_argv()
    env = dict(os.environ)
    env.update(extra_env)
    env.pop(frontdoor.HOP_ENV, None)
    env.pop("OFFICE_WORKER_TAG", None)
    inherit = {} if portable.IS_WINDOWS else {"pass_fds": (lock_fd,)}
    env[LOCK_FD_ENV] = LOCK_HELD if portable.IS_WINDOWS else str(lock_fd)
    if not portable.IS_WINDOWS:
        os.set_inheritable(lock_fd, True)
    log = log_path(run_id, job_id)
    offset = log.stat().st_size if log.exists() else 0
    started = now_iso()
    _note(run_id, job_id, f"attempt {token}: supervisor pid {os.getpid()} starts a worker")
    try:
        proc = subprocess.Popen(argv + ["_job", job_id, "--attempt", token], stdin=subprocess.DEVNULL, env=env,
                                cwd=_child_cwd(run_id), **inherit)
    except OSError as exc:
        _note(run_id, job_id, f"attempt {token}: the worker could not start: {exc}")
        return 1
    code = proc.wait()
    how = _describe_exit(code)
    _note(run_id, job_id, f"attempt {token}: worker pid {proc.pid} {how}")
    # A worker that ended normally settled its claim (or never claimed). One
    # that still holds it died mid-attempt, whatever its exit code says (an
    # uncaught crash also exits 1): settle it now, while the lock still says
    # no other attempt can run.
    row = con.execute("SELECT status, claim_token FROM outbox WHERE id=?", (job_id,)).fetchone()
    if row is None or row["status"] != "claimed" or row["claim_token"] != token:
        return code
    stopped = _stop_children(run_id, job_id, token)
    with db.transaction(con, run_id, rules=storage_rules.DISPATCHING):
        row = con.execute("SELECT * FROM outbox WHERE id=?", (job_id,)).fetchone()
        if row is not None and row["status"] == "claimed" and row["claim_token"] == token:
            diag = {"claim": token, "pid": proc.pid, "claimed_by": row["claimed_by"], "started_at": started,
                    "exit": how, "exit_code": code, "children_stopped": stopped,
                    "stderr_tail": _log_tail(run_id, job_id, offset)[-1200:] or "(the worker wrote nothing)"}
            recover(con, row, f"worker process died ({how})", diag)
    return code or 1


def _stop_children(run_id: str, job_id: str, token: str | None = None) -> list[int]:
    """Stop the check process groups a job's attempts left running: by default
    those of the attempt named by `token`, with None every live group of the
    job. Only a group whose leader still has its recorded start time is
    signalled."""
    from office.util import process_is
    stopped = []
    try:
        lines = _children_path(run_id, job_id).read_text(encoding="utf-8").splitlines()
    except OSError:
        return stopped
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        pgid = rec.get("pgid")
        if (token is not None and rec.get("attempt") != token) or not process_is(pgid, rec.get("start")):
            continue
        try:
            portable.killpg(pgid, signal.SIGTERM)
            stopped.append(pgid)
        except OSError:
            continue
    return stopped
