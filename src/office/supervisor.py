"""One shared Office supervisor process for root wake (issue #1460).

Before #1460 every armed root wake started its own long-lived `office _wake_supervise <run>` process: 17 at once on a
busy host. Now `root_wake.ensure` starts at most one `office _supervisor` per Office state home. It holds
`supervisor.lock` there for as long as it lives, and serves every armed run in a thread that runs the same per-run
loop (`root_wake.supervise`), so the tick, its poll interval, its backoff and the separate stall watchdog are unchanged.
The per-run `root-wake.lock` still fences each run: a `_wake_supervise` process an older install started keeps the
runs it holds, and the shared supervisor picks them up once it exits.

With no armed run left the supervisor exits, so an idle host runs nothing. A crashed or killed supervisor releases the
lock with its process, and the next `office status`, `office wait` or arm starts a new one, which adopts every armed run.

Dispatch supervisors (`office _supervise <dispatch>`) are not served here: each is the parent of its harness process,
reads that process's output and is what `stop_dispatch` signals, so sharing one would let a crash or a stop of one
dispatch end every agent's.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO

from office import db, paths, portable, state
from office.util import pid_alive

# How often the supervisor looks for newly armed runs. Each run's own tick keeps root_wake.MIN_POLL.
SCAN_SECONDS = 1.0
# A scan that cannot read runs.db keeps the runs it serves; with none alive it gives up after this many in a row,
# and the next office command starts a new supervisor.
MAX_IDLE_SCAN_FAILURES = 60
# A run whose thread ended while the run is still armed (its lock is held elsewhere, or the loop raised) is retried
# no faster than this, doubling to the cap.
RESTART_CAP_SECONDS = 30.0
# A supervisor just started may not hold the lock yet (a loaded host can take seconds to start Python). For this long
# the pid its starter recorded stands for it, so a burst of office commands starts one process, not one each.
STARTUP_GRACE_SECONDS = 60.0
_DROP_ENV = ("OFFICE_DISPATCH_ID", "OFFICE_TASK_ID", "OFFICE_ROLE", "OFFICE_WORKER_TAG")


def lock_path() -> Path:
    return paths.state_home() / "supervisor.lock"


def pid_path() -> Path:
    return paths.state_home() / "supervisor.pid"


def _take() -> IO | None:
    """The supervisor lock, held, or None while another process holds it."""
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+")
    try:
        portable.lock_exclusive(fh, blocking=False)
    except (BlockingIOError, PermissionError):
        fh.close()
        return None
    return fh


def _recorded_pid() -> int | None:
    try:
        pid = int(pid_path().read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) else None


def _starting_pid() -> int | None:
    """The pid a starter recorded within the startup grace, while that process lives."""
    try:
        if time.time() - pid_path().stat().st_mtime > STARTUP_GRACE_SECONDS:
            return None
    except OSError:
        return None
    return _recorded_pid()


def live_pid() -> int | None:
    """The running shared supervisor's pid, or None when no process holds the lock."""
    fh = _take()
    if fh is not None:
        fh.close()
        return None
    return _recorded_pid()


def ensure_running() -> int | None:
    """Start the shared supervisor unless one holds the lock or is starting. Returns its pid (None: held, pid not
    written yet).

    Two callers racing here may both start one; the second to run finds the lock held and exits at once."""
    fh = _take()
    if fh is None:
        return _recorded_pid()
    fh.close()
    starting = _starting_pid()
    if starting:
        return starting
    home = paths.state_home()
    env = os.environ.copy()
    for key in _DROP_ENV:
        env.pop(key, None)
    with (home / "supervisor.log").open("a") as log:
        proc = subprocess.Popen([sys.executable, "-m", "office", "_supervisor"], cwd=str(home), env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, **portable.session_kwargs(),
                                close_fds=True)
    _write_pid(proc.pid)
    return proc.pid


def armed_runs() -> list[str]:
    """Runs with an enabled Herdr wake binding that have not ended (the native Claude hook serves its own)."""
    con = db.connect()
    try:
        rows = con.execute("SELECT run_id FROM root_wake_bindings WHERE enabled=1 AND harness!='proc' "
                           "ORDER BY run_id").fetchall()
        out = []
        for (run_id,) in rows:
            run = state.get_run(con, run_id)
            if run and not state.is_terminal(run):
                out.append(run_id)
        return out
    finally:
        con.close()


def _serve_run(run_id: str) -> None:
    from office import root_wake
    try:
        root_wake.supervise(run_id)
    except Exception as exc:  # the thread ends; the scan restarts it after its backoff
        with contextlib.suppress(OSError):
            print(f"supervisor: run {run_id} loop ended: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def _write_pid(pid: int | None = None) -> None:
    tmp = pid_path().with_name(f"supervisor.pid.{os.getpid()}.tmp")
    tmp.write_text(str(pid or os.getpid()))
    os.replace(tmp, pid_path())


def _drop_pid() -> None:
    with contextlib.suppress(OSError):
        if pid_path().read_text().strip() == str(os.getpid()):
            pid_path().unlink()


def serve(*, scan: float = SCAN_SECONDS) -> int:
    """The shared supervisor's loop. Returns 0 at once when another process holds the lock."""
    lock = _take()
    if lock is None:
        return 0
    workers: dict[str, threading.Thread] = {}
    restarts: dict[str, tuple[int, float]] = {}  # run -> (consecutive early ends, not before)
    failures = 0
    try:
        _write_pid()
        while True:
            try:
                runs = armed_runs()
                failures = 0
            except Exception as exc:  # runs.db unreadable now (a reinstall, a busy disk): keep what runs
                failures += 1
                with contextlib.suppress(OSError):
                    print(f"supervisor: scan failed ({type(exc).__name__}: {exc})", file=sys.stderr, flush=True)
                runs = None
            alive = {r: t for r, t in workers.items() if t.is_alive()}
            now = time.monotonic()
            for run_id in runs or []:
                if run_id in alive:
                    continue
                if run_id in workers:  # its thread ended while the run is still armed
                    count = restarts.get(run_id, (0, 0.0))[0] + 1
                    restarts[run_id] = (count, now + min(scan * 2 ** min(count, 16), RESTART_CAP_SECONDS))
                    del workers[run_id]
                if now < restarts.get(run_id, (0, 0.0))[1]:
                    continue
                alive[run_id] = threading.Thread(target=_serve_run, args=(run_id,), daemon=True,
                                                 name=f"office-wake-{run_id[:8]}")
                alive[run_id].start()
            if runs is not None:
                restarts = {r: v for r, v in restarts.items() if r in runs}
            workers = alive
            if not workers and (runs == [] or failures >= MAX_IDLE_SCAN_FAILURES or not paths.state_home().is_dir()):
                # Release, then look once more: an arm that committed before the release found the lock held and
                # relies on this process; one after it starts its own supervisor.
                _drop_pid()
                lock.close()
                lock = None
                with contextlib.suppress(Exception):
                    if runs == [] and armed_runs() and (lock := _take()) is not None:
                        _write_pid()
                        continue
                return 0
            time.sleep(scan)
    finally:
        if lock is not None:
            _drop_pid()
            lock.close()
