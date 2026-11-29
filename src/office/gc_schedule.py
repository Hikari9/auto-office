"""Daily worktree sweep as a macOS launchd agent (#1393).

`office gc --schedule install|remove|status` manages one user LaunchAgent that
runs `office gc --older-than 2 --max-gb 50` every 24 hours. Every action is
idempotent. `OFFICE_LAUNCHCTL` names the launchctl binary (tests point it at a
fake); under pytest with no override, launchctl is never called and nothing is
written, so a test can never load a job into the real login session.
"""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from office import paths
from office.result import Result
from office.state import OfficeError

LABEL = "com.auto-office.gc"
INTERVAL = 24 * 60 * 60


def plist_path() -> Path:
    return Path(os.path.expanduser("~")) / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _launchctl() -> str | None:
    override = os.environ.get("OFFICE_LAUNCHCTL")
    if override:
        return override
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return shutil.which("launchctl")


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _office() -> str:
    from office.install import office_command
    return office_command()


def program(cap_gb: float | None = None, days: float | None = None) -> list[str]:
    from office.cleanup import CAP_GB, LEFTOVER_DAYS
    return [_office(), "gc", "--older-than", f"{days if days is not None else LEFTOVER_DAYS:g}",
            "--max-gb", f"{cap_gb if cap_gb is not None else CAP_GB:g}"]


def render() -> bytes:
    log = paths.state_home() / "gc-schedule.log"
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": program(),
        "StartInterval": INTERVAL,
        "RunAtLoad": False,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        # launchd starts jobs with a minimal PATH; git, du and herdr must resolve.
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")},
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }, sort_keys=True)


def _run(launchctl: str, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([launchctl, *argv], capture_output=True, text=True, timeout=30)


def loaded(launchctl: str | None = None) -> bool | None:
    launchctl = launchctl or _launchctl()
    if not launchctl:
        return None
    return _run(launchctl, "print", f"{_domain()}/{LABEL}").returncode == 0


def ensure() -> str:
    """Write the plist when it differs and (re)load it. Safe to call on every install."""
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
        proc = _run(launchctl, "bootstrap", _domain(), str(path))
        if proc.returncode:
            return f"daily worktree sweep: plist written to {path} but launchctl bootstrap failed: {proc.stderr.strip()[:160]}"
    return (f"daily worktree sweep: {'installed' if changed else 'already current'} "
            f"({' '.join(program()[1:])}, every 24 h; {path})")


def remove() -> str:
    launchctl = _launchctl()
    path = plist_path()
    if launchctl and loaded(launchctl):
        _run(launchctl, "bootout", f"{_domain()}/{LABEL}")
    if path.exists():
        path.unlink()
        return f"daily worktree sweep: removed ({path})"
    return "daily worktree sweep: not installed"


def status() -> str:
    path = plist_path()
    if not path.is_file():
        return "daily worktree sweep: not installed (office gc --schedule install)"
    state = loaded()
    current = path.read_bytes() == render()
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
