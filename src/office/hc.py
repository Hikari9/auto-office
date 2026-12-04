"""herdr-core (hc) launcher backend: hosts a dispatch's headless supervisor in a visible hc terminal.

hc runs beside the older herdr. Each run follows its orchestrator: an orchestrator in a herdr pane launches into
herdr, one in an hc terminal (HC_TERMINAL_ID) launches into hc, and the agents it starts follow the run's record
(dispatch.pane_backend). OFFICE_LAUNCHER=hc applies only when neither names a backend. The supervisor is the same
process the detached path starts, so Office's liveness, reply and wall-cap handling are unchanged: the terminal is
a window onto it, labelled so herdr-app shows it in the orchestrator's space.

This module shells out to `hc` and imports nothing else from Office, so dispatch, doctor and cleanup can all use it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

LABEL_RUN = "office.run"
LABEL_DISPATCH = "office.dispatch"
LABEL_SPACE = "herdr.space"
LABEL_TITLE = "herdr.title"
LABEL_TAB = "herdr.tab"
NAME_PREFIX = "ao-"
# What a herdr pane exports to the programs in it. An hc core started from a herdr pane passes them on to every
# terminal it opens, where they name a pane that is not this terminal's.
HERDR_PANE_VARS = ("HERDR_ENV", "HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID")
STALE_HERDR_PANE = "OFFICE_STALE_HERDR_PANE"
_SYSTEM_PATH = {"/usr/bin", "/bin", "/usr/sbin", "/sbin"}


def binary() -> str | None:
    return shutil.which("hc")


def usable() -> bool:
    """OFFICE_LAUNCHER is auto or hc, an hc binary exists, and this process runs in an hc terminal (or hc is forced)."""
    mode = os.environ.get("OFFICE_LAUNCHER", "auto")
    if mode not in ("auto", "hc") or not binary():
        return False
    return bool(os.environ.get("HC_TERMINAL_ID")) or mode == "hc"


def _call(args: list[str], timeout: float = 30) -> subprocess.CompletedProcess | None:
    exe = binary()
    if not exe:
        return None
    try:
        return subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def call_json(args: list[str], timeout: float = 30) -> dict | None:
    """The JSON object `hc <args> --json` prints, or None when it failed or printed something else."""
    proc = _call([*args, "--json"], timeout)
    if proc is None or proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def terminal_name(dispatch_id: str, kind: str) -> str:
    """ao-<first 8 of the dispatch id>-<kind>, within hc's 1-32 of a-z 0-9 - _ name rule."""
    raw = f"{NAME_PREFIX}{dispatch_id[:8]}-{kind or 'run'}".lower()
    return re.sub(r"[^a-z0-9_-]", "-", raw)[:32]


def placement(address: str | None) -> dict[str, str]:
    """The herdr-app space and tab labels of terminal `address`, so a child labelled the same shows beside it as a
    split. A terminal with a space but no herdr.tab label sits in a tab herdr-app made for it; its id comes from
    app_tab. {} when there is no address or hc cannot say."""
    info = call_json(["get", address]) if address else None
    labels = (info or {}).get("labels") or {}
    found = {k: labels[k] for k in (LABEL_SPACE, LABEL_TAB) if isinstance(labels.get(k), str) and labels[k]}
    if address and found.get(LABEL_SPACE) and LABEL_TAB not in found:
        tab = app_tab(address)
        if tab:
            found[LABEL_TAB] = tab
    return found


def app_tab(address: str) -> str | None:
    """The id of the herdr-app tab showing terminal `address`. The open window says (`herdr-app ls`); None when it
    lists the terminal in no tab. With no window to ask, the id herdr-app gives the tab it adopts for an unlabelled
    terminal, `adopt:tb:<address>`, which a child labelled with it joins."""
    exe = shutil.which("herdr-app")
    data = None
    if exe:
        try:
            proc = subprocess.run([exe, "ls"], capture_output=True, text=True, timeout=15)
            data = json.loads(proc.stdout or "") if proc.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            data = None
    if not isinstance(data, dict):
        return f"adopt:tb:{address}"
    for space in data.get("spaces") or []:
        for tab in (space or {}).get("tabs") or []:
            if any((t or {}).get("terminal") == address for t in (tab or {}).get("terminals") or []):
                return tab.get("id") if isinstance(tab.get("id"), str) and tab.get("id") else None
    return None


def herdr_env_is_stale() -> bool:
    """True in a live hc terminal whose HERDR_PANE_ID names a pane herdr reports it does not have: the hc core was
    started from a herdr pane and passed that pane's identity on. Only an explicit pane_not_found counts; a herdr that
    cannot be asked leaves the environment as it is."""
    terminal, pane = os.environ.get("HC_TERMINAL_ID"), os.environ.get("HERDR_PANE_ID")
    if not terminal or not pane or not binary():
        return False
    info = call_json(["get", terminal], timeout=10)
    if not info or info.get("state") != "live":
        return False
    exe = shutil.which("herdr")
    if not exe:
        return True
    try:
        proc = subprocess.run([exe, "pane", "get", pane], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode != 0 and "pane_not_found" in (proc.stdout or "") + (proc.stderr or "")


def drop_stale_herdr_env() -> str | None:
    """Remove a stale inherited herdr pane identity (herdr_env_is_stale) from this process and the programs it
    starts, so an hc terminal is treated as one. Returns the dropped pane id, recorded in OFFICE_STALE_HERDR_PANE."""
    if not herdr_env_is_stale():
        return None
    pane = os.environ.get("HERDR_PANE_ID", "")
    for key in HERDR_PANE_VARS:
        os.environ.pop(key, None)
    os.environ[STALE_HERDR_PANE] = pane
    return pane


def own_space() -> str | None:
    """The herdr-app space of the terminal this process runs in, so a child shows in the same space."""
    return placement(os.environ.get("HC_TERMINAL_ID")).get(LABEL_SPACE)


def run_argv(name: str, cwd: str, labels: dict[str, str], program: list[str]) -> list[str]:
    """The `hc run` argv (no binary): a background terminal with no parent, so it outlives the launcher's job."""
    args = ["run", "--bg", "--no-parent", "--name", name, "--cwd", cwd]
    for key, value in labels.items():
        args += ["--label", f"{key}={value}"]
    return [*args, "--", *program]


def start(args: list[str]) -> str | None:
    """Run `hc run ...` (from run_argv); the new terminal's address, None when hc refused or printed none."""
    proc = _call(args, timeout=60)
    if proc is None or proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        return None
    address = data.get("address") if isinstance(data, dict) else None
    return address if isinstance(address, str) and address else None


def kill(address: str) -> None:
    _call(["kill", address])


def kill_dispatch_terminal(address: str, dispatch_id: str) -> bool:
    """Kill a live terminal only when it is labelled as this dispatch's. True when a kill was sent."""
    info = call_json(["get", address])
    if not info or info.get("state") != "live" or (info.get("labels") or {}).get(LABEL_DISPATCH) != dispatch_id:
        return False
    kill(address)
    return True


def remove_dispatch_terminal(address: str, dispatch_id: str) -> bool:
    """Kill (when live) and remove a terminal, only when it is labelled as this dispatch's. True when it was removed."""
    info = call_json(["get", address])
    if not info or (info.get("labels") or {}).get(LABEL_DISPATCH) != dispatch_id:
        return False
    if info.get("state") == "live":
        kill(address)
    proc = _call(["rm", address])
    return proc is not None and proc.returncode == 0


def labelled_terminals(run_id: str) -> list[dict]:
    """Every terminal (live or finished) carrying office.run=<run_id>, as `hc get` shows it.
    Only the label selects: a terminal Office did not start is never listed."""
    data = call_json(["ls", "--all", "--label", f"{LABEL_RUN}={run_id}"])
    out = []
    for row in (data or {}).get("terminals") or []:
        address = row.get("address")
        info = call_json(["get", address]) if address else None
        # ls --label is the selector, but the label is re-checked on the terminal itself before anything is removed.
        if info and (info.get("labels") or {}).get(LABEL_RUN) == run_id:
            out.append(info)
    return out


def remove_run_terminals(run_id: str, *, keep_dispatches: set[str] | None = None) -> list[str]:
    """Remove the terminals labelled office.run=<run_id>: a finished one is removed, a live one is killed first (the
    run is closing or cancelled). Terminals without that label are never touched. Returns the addresses removed."""
    if not binary():
        return []
    removed = []
    for info in labelled_terminals(run_id):
        address = info.get("address")
        if (info.get("labels") or {}).get(LABEL_DISPATCH) in (keep_dispatches or set()):
            continue  # OFFICE_KEEP_PANES: the dispatch's terminal stays open
        if info.get("state") == "live":
            kill(address)
        proc = _call(["rm", address])
        if proc is not None and proc.returncode == 0:
            removed.append(address)
    return removed


def core_path() -> str | None:
    """PATH as programs started by the hc core see it (the core inherits its launcher's environment)."""
    proc = _call(["exec", "/bin/sh", "-c", 'printf %s "$PATH"'], timeout=15)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def path_is_minimal(core: str, user: str) -> bool:
    """The core's PATH holds only system directories while the user's PATH has more (Homebrew, ~/.local/bin, ...)."""
    wanted = {p for p in user.split(":") if p and p not in _SYSTEM_PATH}
    have = {p for p in core.split(":") if p and p not in _SYSTEM_PATH}
    return bool(wanted) and not have


def doctor_lines() -> list[str]:
    """Read-only hc status for `office doctor`. Never a failure: hc is optional."""
    exe = binary()
    if not exe:
        return ["hc: not installed (optional: herdr-core launcher backend)"]
    version = _call(["--version"], timeout=10)
    shown = (version.stdout.strip() if version and version.returncode == 0 else "") or "version unknown"
    lines = [f"hc: {exe} ({shown})"]
    status = call_json(["server", "status"], timeout=10)
    if status is None:
        lines.append("hc core: not reachable (hc server status failed); Office does not start it")
        return lines
    lines.append(f"hc core: reachable (pid {status.get('pid', '?')}, {status.get('live', '?')} live terminal(s))")
    core = core_path()
    if core is None:
        lines.append("hc core PATH: could not be read (hc exec failed)")
    elif path_is_minimal(core, os.environ.get("PATH", "")):
        lines.append(f"hc core PATH is minimal ({core}); new terminals miss your tools. Office passes PATH explicitly, but "
                     "other launchers may not: run 'hc server restart --fresh' from a normal terminal outside Herdr "
                     "(running terminals keep going)")
    else:
        lines.append(f"hc core PATH: {core}")
    lines.append("launcher: decided per run by the orchestrator's own terminal (a herdr pane: herdr; an hc terminal: hc); "
                 "its agents follow that record, and OFFICE_LAUNCHER=herdr|hc applies only when neither names one"
                 + ("; this terminal is an hc terminal" if os.environ.get("HC_TERMINAL_ID") else ""))
    if os.environ.get(STALE_HERDR_PANE):
        lines.append(f"hc: this terminal inherited HERDR_ENV and HERDR_PANE_ID={os.environ[STALE_HERDR_PANE]} from the "
                     "process that started the hc core, and herdr has no such pane; Office ignores them here. "
                     "Restarting the core from a normal terminal stops the inheritance")
    return lines
