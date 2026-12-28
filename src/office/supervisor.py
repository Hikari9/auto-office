"""One shared Office supervisor process for root wake (issue #1460).

Before #1460 every armed root wake started its own long-lived `office _wake_supervise <run>` process: 17 at once on a
busy host. Now `root_wake.ensure` starts at most one `office _supervisor` per Office state home. It holds
a lock there for as long as it lives, and serves every armed run in a thread that runs the same per-run loop
(`root_wake.supervise`), so the tick, its poll interval, its backoff and the separate stall watchdog are unchanged.

A supervisor is keyed by its runtime (the Python it runs) and the Herdr server it talks to (HERDR_SOCKET_PATH), since
both come from its process environment: one per runtime and server, normally one in all. Arming records the root's
Herdr socket on the run (`root-wake.socket` in the run directory); a supervisor serves only runs recorded for its
socket that its runtime may operate (`version.serves`).
The per-run `root-wake.lock` still fences each run: a `_wake_supervise` process an older install started keeps the
runs it holds, and the shared supervisor picks them up once it exits.

With no armed run left the supervisor exits, so an idle host runs nothing. A crashed or killed supervisor releases the
lock with its process, and the next `office status`, `office wait` or arm starts a new one, which adopts every armed run.

An in-place upgrade (`uv tool install --force`) keeps the Python path, so old and new code share one lock. A supervisor
therefore compares the version its code was loaded from with the one on disk on every scan. When they differ and the new install
is healthy it ends its loops between ticks, releases its locks, starts its successor and exits (#1786). `office update`
builds an install of its own instead and records what it replaced: a supervisor of a replaced install leaves the same way
for the new one, unless the new one may not operate a run served here (#1803). It also records
the version it runs next to its pid, so `unserved` can tell a run it cannot operate from one it serves.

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

from office import db, paths, portable, self_update, state, version
from office.util import pid_alive, pid_gone, sha256_obj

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
# After a replaced install fails its health probe (it may be half written), the next probe waits this long.
UPGRADE_PROBE_SECONDS = 5.0
# How long a supervisor leaving for its successor waits for ticks in flight. Past it the process exits anyway: one hung
# delivery must not keep every other run without wakes, and its claim then expires for inspection as after a crash.
HANDOVER_SECONDS = 60.0
# How long `unserved` waits for a lock holder without a record: another command's probe holds the lock for an instant.
RECORD_WAIT_SECONDS = 1.0
# A probe (`live_pid`, `ensure_running`) holds the lock for an instant; a supervisor starting just then retries
# this long before it concludes another supervisor owns the lock.
TAKE_RETRY_SECONDS = 2.0
_DROP_ENV = ("OFFICE_DISPATCH_ID", "OFFICE_TASK_ID", "OFFICE_ROLE", "OFFICE_WORKER_TAG")


def herdr_socket() -> str:
    """The Herdr server this process talks to: HERDR_SOCKET_PATH, or "" for herdr's default."""
    return os.environ.get("HERDR_SOCKET_PATH") or ""


def _name(socket: str | None) -> str:
    key = sha256_obj((sys.executable, herdr_socket() if socket is None else socket))[:12]
    # "supervisor2": one started before #1786 never leaves after an upgrade and holds the old "supervisor-" name.
    return f"supervisor2-{key.replace(':', '-') if portable.IS_WINDOWS else key}"  # `sha256:…`: no colon in a Windows name


def lock_path(socket: str | None = None) -> Path:
    return paths.state_home() / "supervisors" / f"{_name(socket)}.lock"


def pid_path(socket: str | None = None) -> Path:
    return paths.state_home() / "supervisors" / f"{_name(socket)}.pid"


def version_path(socket: str | None = None) -> Path:
    return paths.state_home() / "supervisors" / f"{_name(socket)}.version"


def _take(socket: str | None = None) -> IO | None:
    """The supervisor lock, held, or None while another process holds it."""
    path = lock_path(socket)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+")
    try:
        portable.lock_exclusive(fh, blocking=False)
    except (BlockingIOError, PermissionError):
        fh.close()
        return None
    return fh


def _recorded_pid(socket: str | None = None) -> int | None:
    try:
        pid = int(pid_path(socket).read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) else None


def _starting_pid(socket: str) -> int | None:
    """The pid a starter recorded within the startup grace, while that process runs (a zombie has ended)."""
    try:
        if time.time() - pid_path(socket).stat().st_mtime > STARTUP_GRACE_SECONDS:
            return None
    except OSError:
        return None
    pid = _recorded_pid(socket)
    return pid if pid and not pid_gone(pid) else None


def _recorded_version(socket: str | None = None) -> tuple[int, str] | None:
    """(pid, version) of the lock holder, or None when its record is missing or belongs to a process that ended."""
    try:
        pid, ver = version_path(socket).read_text().split()
        return (int(pid), ver) if pid_alive(int(pid)) else None
    except (OSError, ValueError):
        return None


def _run_held(run_id: str) -> bool:
    """Some process runs this run's wake loop now: it holds the per-run lock, whatever its version or install."""
    try:
        with (paths.run_dir(run_id) / "root-wake.lock").open("a+") as fh:
            portable.lock_exclusive(fh, blocking=False)
    except (BlockingIOError, PermissionError):
        return True
    except OSError:
        return False
    return False


def unserved(run: dict) -> str | None:
    """Why no supervisor serves this armed Herdr run now, or None when one does, will within a scan, or is starting."""
    try:
        socket = socket_file(run["id"]).read_text()
    except OSError:
        socket = herdr_socket()
    deadline = time.monotonic() + RECORD_WAIT_SECONDS
    while True:
        fh = _take(socket)
        if fh is not None:
            fh.close()
        holder = _recorded_version(socket) if fh is None else None
        if holder:
            if version.serves(run.get("office_version"), holder[1]):
                return None
            reason = (f"wake supervisor pid {holder[0]} runs Office {holder[1]} and cannot serve this "
                      f"{version.release_line(run.get('office_version') or '')} run")
            break
        if _starting_pid(socket):
            return None
        if fh is not None:
            reason = "no wake supervisor is running"
            break
        if time.monotonic() >= deadline:
            reason = "the wake supervisor has not recorded its version"
            break
        time.sleep(0.05)
    return None if _run_held(run["id"]) else reason


def live_pid(socket: str | None = None) -> int | None:
    """The running supervisor's pid for this runtime and Herdr server, or None when no process holds its lock."""
    fh = _take(socket)
    if fh is not None:
        fh.close()
        return None
    return _recorded_pid(socket)


def ensure_running(socket: str | None = None) -> int | None:
    """Start the supervisor for this runtime and Herdr `socket` (default: this process's) unless one holds its lock
    or is starting. Returns its pid (None: held, pid not written yet).

    Two callers racing here may both start one; the second to run finds the lock held and exits at once."""
    socket = herdr_socket() if socket is None else socket
    fh = _take(socket)
    if fh is None:
        return _recorded_pid(socket)
    fh.close()
    starting = _starting_pid(socket)
    if starting:
        return starting
    proc = _spawn(sys.executable, socket)
    with contextlib.suppress(OSError):  # advisory: the lock decides, and Windows refuses a replace while it is read
        _write_pid(proc.pid, socket)
    return proc.pid


def _spawn(python: str, socket: str) -> subprocess.Popen:
    home = paths.state_home()
    env = os.environ.copy()
    for key in _DROP_ENV:
        env.pop(key, None)
    if socket:
        env["HERDR_SOCKET_PATH"] = socket
    else:
        env.pop("HERDR_SOCKET_PATH", None)
    with (lock_path(socket).parent / "supervisor.log").open("a") as log:
        return portable.popen_detached([python, "-m", "office", "_supervisor"], cwd=str(home), env=env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True)


def socket_file(run_id: str) -> Path:
    return paths.run_dir(run_id) / "root-wake.socket"


def record_socket(run_id: str, socket: str | None = None, *, replace: bool = True) -> str:
    """Record the Herdr server a run's root is on; `replace=False` keeps an existing record. Returns the record."""
    path = socket_file(run_id)
    if not replace:
        with contextlib.suppress(OSError):
            return path.read_text()
    socket = herdr_socket() if socket is None else socket
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(socket)
    return socket


def armed_runs() -> list[str]:
    """Runs this supervisor serves: an enabled Herdr wake binding (the native Claude hook serves its own), a run that
    has not ended and that this runtime may operate, recorded for this process's Herdr server."""
    mine, current = herdr_socket(), version.current()
    con = db.connect()
    try:
        rows = con.execute("SELECT run_id FROM root_wake_bindings WHERE enabled=1 AND harness!='proc' "
                           "ORDER BY run_id").fetchall()
        out = []
        for (run_id,) in rows:
            run = state.get_run(con, run_id)
            if not run or state.is_terminal(run) or not version.serves(run.get("office_version"), current):
                continue
            try:
                if socket_file(run_id).read_text() != mine:
                    continue
            except OSError:
                continue  # armed before #1460: the next root_wake.ensure records it
            out.append(run_id)
        return out
    finally:
        con.close()


def _serve_run(run_id: str, stop: threading.Event) -> None:
    from office import root_wake
    try:
        root_wake.supervise(run_id, stop=stop)
    except Exception as exc:  # the thread ends; the scan restarts it after its backoff
        with contextlib.suppress(OSError):
            print(f"supervisor: run {run_id} loop ended: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def _write(target: Path, text: str) -> None:
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    portable.replace(tmp, target)  # Windows: wait out a reader of the file


def _write_pid(pid: int | None = None, socket: str | None = None) -> None:
    _write(pid_path(socket), str(pid or os.getpid()))


def _claim_version() -> None:
    """Keep the version record naming this lock holder and the version `armed_runs` decides with."""
    mine = (os.getpid(), version.current())
    if _recorded_version() != mine:
        _write(version_path(), f"{mine[0]} {mine[1]}")


def _claim_pid() -> None:
    """Keep the pid file naming the lock holder: a starter that lost a start race may have written its own."""
    with contextlib.suppress(OSError, ValueError):
        if int(pid_path().read_text().strip()) == os.getpid():
            return
    _write_pid()


def _drop_pid() -> None:
    with contextlib.suppress(OSError):
        if pid_path().read_text().strip() == str(os.getpid()):
            pid_path().unlink()
    with contextlib.suppress(OSError, ValueError):
        if version_path().read_text().split()[:1] == [str(os.getpid())]:
            version_path().unlink()


def _may_operate(ver: str, runs: list[str]) -> bool:
    """Whether Office `ver` may operate every one of `runs` (a run that is gone needs nobody)."""
    con = db.connect()
    try:
        found = [state.get_run(con, run_id) for run_id in runs]
    finally:
        con.close()
    return all(version.serves(run.get("office_version"), ver) for run in found if run)


def _next_install(runs: list[str]) -> tuple[str, str] | None:
    """(Python, version) of the separate install that `office update` put in this one's place (#1803), when it starts and may
    operate every run served here. A run it may not operate keeps this supervisor: nobody else would wake it."""
    from office import root_wake
    python = self_update.replaced_by(sys.executable)
    if python is None:
        return None
    try:
        proc = subprocess.run([python, "-I", "-c", root_wake._HEALTH_PROBE + "\nfrom office import version as v; print(v.LOADED)"],
                              capture_output=True, text=True, encoding="utf-8", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    ver = proc.stdout.strip().rpartition("\n")[2]
    if proc.returncode or not ver:
        return None
    return (python, ver) if _may_operate(ver, runs) else None


def _hand_over(lock: IO, workers: dict[str, threading.Thread], stop: threading.Event,
               successor: tuple[str, str] | None = None) -> IO | None:
    """Leave for the version now installed, at this path or as `successor` (Python, version) in an install of its own.
    Returns the lock again when a run that the successor may not operate was armed meanwhile: this process goes on then.
    Leaving is: end the loops between ticks, release every lock, start the successor.
    It reads on from the saved cursors and receipts, so nothing written meanwhile is lost or sent twice."""
    stop.set()
    deadline = time.monotonic() + HANDOVER_SECONDS
    for thread in workers.values():
        thread.join(max(0.0, deadline - time.monotonic()))
    _drop_pid()
    lock.close()
    if successor:
        # Looked at after the release: an arm before it found the lock held and relies on this process, one after it
        # starts a supervisor of its own runtime.
        try:
            clear = _may_operate(successor[1], armed_runs())
        except Exception:  # not known: go on, and look again after the next probe interval
            clear = False
        if not clear:
            deadline = time.monotonic() + TAKE_RETRY_SECONDS  # another command's probe holds the lock for an instant
            while (again := _take()) is None and time.monotonic() < deadline:
                time.sleep(0.1)
            return again  # None: another supervisor of this install holds it now, serves the runs and leaves by itself
    with contextlib.suppress(OSError):  # the next office command starts one instead
        if successor:
            _spawn(successor[0], herdr_socket())  # it leaves at once when that install's supervisor runs already
        else:
            ensure_running()
    return None


def serve(*, scan: float = SCAN_SECONDS) -> int:
    """The shared supervisor's loop. Returns 0 when another process holds the lock."""
    deadline = time.monotonic() + TAKE_RETRY_SECONDS
    while (lock := _take()) is None:
        if time.monotonic() >= deadline:
            return 0
        time.sleep(0.1)
    from office import root_wake
    probe_at = 0.0
    stop = threading.Event()
    workers: dict[str, threading.Thread] = {}
    started: dict[str, float] = {}
    restarts: dict[str, tuple[int, float]] = {}  # run -> (consecutive early ends, not before)
    failures = 0
    try:
        while True:
            _claim_pid()
            if version.on_disk() not in (None, version.LOADED) and time.monotonic() >= probe_at:
                if root_wake._install_healthy():
                    leaving, lock = lock, None
                    _hand_over(leaving, workers, stop)
                    return 0
                probe_at = time.monotonic() + UPGRADE_PROBE_SECONDS
            successor = None
            try:
                _claim_version()
                runs = armed_runs()
                failures = 0
                if time.monotonic() >= probe_at and self_update.replaced_by(sys.executable):
                    probe_at = time.monotonic() + UPGRADE_PROBE_SECONDS
                    successor = _next_install(runs)
            except Exception as exc:  # runs.db unreadable now (a reinstall, a busy disk): keep what runs
                failures += 1
                with contextlib.suppress(OSError):
                    print(f"supervisor: scan failed ({type(exc).__name__}: {exc})", file=sys.stderr, flush=True)
                runs = None
            if successor:
                leaving, lock = lock, None
                if (lock := _hand_over(leaving, workers, stop, successor)) is None:
                    return 0
                stop, workers = threading.Event(), {}
                continue
            alive = {r: t for r, t in workers.items() if t.is_alive()}
            now = time.monotonic()
            for run_id in runs or []:
                if run_id in alive:
                    continue
                if run_id in workers:  # its thread ended while the run is still armed
                    # Only a loop that keeps ending at once backs off; one that served a while starts over.
                    early = now - started.get(run_id, now) < RESTART_CAP_SECONDS
                    count = (restarts.get(run_id, (0, 0.0))[0] if early else 0) + 1
                    restarts[run_id] = (count, now + min(scan * 2 ** min(count, 16), RESTART_CAP_SECONDS))
                    del workers[run_id]
                if now < restarts.get(run_id, (0, 0.0))[1]:
                    continue
                alive[run_id] = threading.Thread(target=_serve_run, args=(run_id, stop), daemon=True,
                                                 name=f"office-wake-{run_id[:8]}")
                alive[run_id].start()
                started[run_id] = now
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
                        continue
                return 0
            time.sleep(scan)
    finally:
        if lock is not None:
            _drop_pid()
            lock.close()
