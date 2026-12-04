"""Daily worktree sweep as a macOS launchd agent (#1393).

`office gc --schedule install|remove|status` manages one user LaunchAgent that
runs `office gc --older-than 2 --max-gb 50` once a day (03:30, and after wake
when that was missed). Every action is idempotent and never raises: a launchd
problem is reported as a line, so `office install` always completes.
`OFFICE_LAUNCHCTL` names the launchctl binary (tests point it at a fake). Under
pytest with no override, launchctl is never called and no plist is written or
deleted, so a test can never change the real login session.
"""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from office import paths
from office.result import Result
from office.state import OfficeError

LABEL = "com.auto-office.gc"
RUN_AT = {"Hour": 3, "Minute": 30}
# Where Office keeps its state: launchd starts jobs with none of the user's
# shell variables, so a custom state home must ride in the plist.
STATE_ENV = ("OFFICE_STATE_HOME", "OFFICE_DATA_HOME", "OFFICE_USER_CONFIG", "AUTO_OFFICE_RUNS_DB",
             "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME")
STANDARD_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


def plist_path() -> Path:
    return Path(os.path.expanduser("~")) / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _under_test() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) and not os.environ.get("OFFICE_LAUNCHCTL")


def _launchctl() -> str | None:
    override = os.environ.get("OFFICE_LAUNCHCTL")
    if override:
        return override
    if _under_test():
        return None
    return shutil.which("launchctl")


def _domain() -> str:
    return f"gui/{os.getuid() if hasattr(os, 'getuid') else 0}"  # launchd is macOS only; Windows has no uid


def _office() -> str:
    from office.install import office_command
    return office_command()


def program() -> list[str]:
    from office.cleanup import CAP_GB, LEFTOVER_DAYS
    return [_office(), "gc", "--older-than", f"{LEFTOVER_DAYS:g}", "--max-gb", f"{CAP_GB:g}"]


def job_path() -> str:
    """A PATH that does not depend on the installing shell: the directories of
    git, du, herdr and office as resolved now, then the standard ones. herdr
    must resolve, or the sweep could not see live panes."""
    dirs = [os.path.dirname(found) for tool in ("git", "du", "herdr") if (found := shutil.which(tool))]
    dirs.append(os.path.dirname(_office()))
    out: list[str] = []
    for d in [*dirs, *STANDARD_PATH]:
        if d and d not in out:
            out.append(d)
    return ":".join(out)


def environment() -> dict[str, str]:
    env = {"PATH": job_path()}
    env.update({k: os.environ[k] for k in STATE_ENV if os.environ.get(k)})
    return env


def render() -> bytes:
    log = paths.state_home() / "gc-schedule.log"
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": program(),
        # A calendar time survives reboots and runs after wake when missed;
        # StartInterval restarts its countdown at every login.
        "StartCalendarInterval": RUN_AT,
        "RunAtLoad": False,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "EnvironmentVariables": environment(),
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }, sort_keys=True)


def _run(launchctl: str, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([launchctl, *argv], capture_output=True, text=True, timeout=30)


def loaded(launchctl: str | None = None) -> bool | None:
    launchctl = launchctl or _launchctl()
    if not launchctl:
        return None
    try:
        return _run(launchctl, "print", f"{_domain()}/{LABEL}").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def ensure() -> str:
    """Write the plist when it differs and (re)load it. Safe on every install."""
    try:
        return _ensure()
    except (OSError, subprocess.SubprocessError) as exc:
        return f"daily worktree sweep: skipped ({str(exc)[:160]}); retry with office gc --schedule install"


def _ensure() -> str:
    if sys.platform != "darwin" and not os.environ.get("OFFICE_LAUNCHCTL"):
        return "daily worktree sweep: launchd is macOS only; schedule office gc --older-than 2 --max-gb 50 yourself"
    launchctl = _launchctl()
    if not launchctl:
        return "daily worktree sweep: skipped (launchctl unavailable)"
    path = plist_path()
    want = render()
    changed = not path.is_file() or path.read_bytes() != want
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".plist.tmp")
        tmp.write_bytes(want)
        tmp.replace(path)
    is_loaded = loaded(launchctl)
    if changed and is_loaded:
        _run(launchctl, "bootout", f"{_domain()}/{LABEL}")
        is_loaded = False
    if not is_loaded:
        # bootout returns before launchd finishes tearing the job down; an
        # immediate bootstrap can fail with an I/O error, so retry briefly.
        for attempt in range(4):
            proc = _run(launchctl, "bootstrap", _domain(), str(path))
            if proc.returncode == 0 or loaded(launchctl):
                break
            time.sleep(0.5 * (attempt + 1))
        else:
            return f"daily worktree sweep: plist written to {path} but launchctl bootstrap failed: {proc.stderr.strip()[:160]}"
    if not shutil.which("herdr", path=job_path()) and shutil.which("herdr"):
        return f"daily worktree sweep: installed, but herdr is not on the job PATH ({path})"
    return (f"daily worktree sweep: {'installed' if changed else 'already current'} "
            f"({' '.join(program()[1:])}, daily at 03:30; {path})")


def remove() -> str:
    if _under_test():
        return "daily worktree sweep: skipped under tests (set OFFICE_LAUNCHCTL)"
    try:
        launchctl = _launchctl()
        path = plist_path()
        if launchctl and loaded(launchctl):
            _run(launchctl, "bootout", f"{_domain()}/{LABEL}")
        if path.exists():
            path.unlink()
            return f"daily worktree sweep: removed ({path})"
        return "daily worktree sweep: not installed"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"daily worktree sweep: remove failed ({str(exc)[:160]})"


def status() -> str:
    path = plist_path()
    if not path.is_file():
        return "daily worktree sweep: not installed (office gc --schedule install)"
    state = loaded()
    try:
        current = path.read_bytes() == render()
    except OSError:
        current = False
    return (f"daily worktree sweep: plist {path} ({'current' if current else 'stale: office gc --schedule install'}), "
            + {True: "loaded", False: "not loaded (office gc --schedule install)", None: "load state unknown"}[state])


def command(action: str) -> Result:
    if action == "install":
        return Result(lines=[ensure()])
    if action == "remove":
        return Result(lines=[remove()])
    if action == "status":
        return Result(lines=[status()])
    raise OfficeError("usage", f"unknown --schedule action {action!r} (install, remove, status)", exit_code=2)
