"""The repo-declared `worktree.setup` command (#255).

Office never picks a package manager. The repo declares one command in
`.auto-office/config.yaml`, it is pinned into the run policy at `office start`,
and Office runs it once in each new task, integration, and check worktree.
`office resume` moves the run to the value the config files state now (#1754).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import yaml

from office import config as cfg_mod
from office import db, portable, state
from office.state import Refused
from office.util import sha256_bytes

KINDS = ("task", "integration", "check")
DEFAULT_TIMEOUT_S = 600
LOCKFILES = ("pnpm-lock.yaml", "package-lock.json", "yarn.lock", "bun.lock", "bun.lockb", "uv.lock", "poetry.lock",
             "Cargo.lock", "Gemfile.lock", "go.sum", "Pipfile.lock", "composer.lock", "mix.lock", "pubspec.lock",
             "packages.lock.json")
SKIP_DIRS = {"node_modules", ".git", ".office"}
MARKER = Path(".office") / "setup.json"


def settings(run: dict) -> dict:
    """The pinned worktree settings: {setup, timeout, applies_to}. `setup` is '' when unset."""
    raw = state.pinned_config(run).get("worktree") or {}
    applies = raw.get("applies_to")
    applies = [a for a in applies if a in KINDS] if isinstance(applies, list) else list(KINDS)
    try:
        timeout = int(raw.get("setup_timeout_s") or DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_S
    inputs = raw.get("setup_inputs")
    inputs = [str(i) for i in inputs if str(i).strip()] if isinstance(inputs, list) else []
    return {"setup": str(raw.get("setup") or "").strip(), "timeout": timeout, "applies_to": applies,
            "inputs": inputs}


def _stated(files: dict[str, str | None]) -> str | None:
    """The `worktree.setup` the config files state (the repo file over the user file), or None when neither does."""
    value = None
    for tier in ("user", "repo"):
        data = yaml.safe_load(files.get(tier) or "") or {}
        block = data.get("worktree") if isinstance(data, dict) else None
        if isinstance(block, dict) and block.get("setup") is not None:
            if not isinstance(block["setup"], str):
                raise ValueError(f"worktree.setup in the {tier} config is not a command")
            value = block["setup"].strip()
    return value


def adopt_current(con, run: dict) -> str | None:
    """`office resume`: move the run to the `worktree.setup` its repository's config files state now (#1754). Only
    those files are read, in the run's own repository: never a task worktree or branch, and never for a worker. Files
    that state no value, or cannot be read, leave the pinned one. Nothing accepted or reviewed is reopened: only later
    worktrees run the new command. Returns the line to show, or None when nothing moved. Caller holds the tx."""
    if os.environ.get("OFFICE_DISPATCH_ID") or os.environ.get("OFFICE_ROLE"):
        return None
    old = settings(run)["setup"]
    try:
        new = _stated(cfg_mod.read_files(Path(run["repo_root"])))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        why = " ".join(str(exc).split())[:200]
        return f"worktree.setup could not be read from the config files ({why}); the run keeps {old or 'none'}"
    if new is None or new == old:
        return None
    policy = dict(run.get("policy") or {})
    policy["worktree"] = {**(policy.get("worktree") or {}), "setup": new}
    said = f"worktree.setup now {new or 'none'} (was {old or 'none'}), from the config files"
    state.update_run(con, run["id"], policy=policy)
    state.emit(con, run, "run.setup_applied", said, payload={"from": old, "to": new})
    return said


def _input_files(wt: Path, patterns: list[str]) -> list[Path]:
    """The files whose content decides whether setup is stale: exactly `setup_inputs` when set,
    else the known lockfiles at the root and one directory deep. Never walks node_modules or .git."""
    wt = Path(wt)
    if patterns:
        found = {p for pat in patterns if not Path(pat).is_absolute() for p in wt.glob(pat)}
    else:
        found = {p for name in LOCKFILES for p in (wt / name, *wt.glob(f"*/{name}"))}
    keep = []
    for p in found:
        rel = p.relative_to(wt) if p.is_relative_to(wt) else None
        if rel is not None and not SKIP_DIRS.intersection(rel.parts) and p.is_file():
            keep.append(p)
    return sorted(keep)


def lock_hash(run: dict, wt: Path) -> str:
    """A hash of the setup command and its input files, so a changed dependency set or an edited
    `setup` re-runs setup."""
    cfg = settings(run)
    parts = [b"setup\0" + cfg["setup"].encode()]
    for f in _input_files(wt, cfg["inputs"]):
        parts.append(str(f.relative_to(wt)).encode() + b"\0" + f.read_bytes())
    return sha256_bytes(b"\0\0".join(parts))


def _marker(wt: Path) -> dict:
    try:
        return json.loads((Path(wt) / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def should_run(run: dict, wt: Path, kind: str, *, created: bool) -> bool:
    cfg = settings(run)
    if not cfg["setup"] or kind not in cfg["applies_to"]:
        return False
    if created:
        return True
    # Only a finished setup leaves a marker, so a missing one means setup never completed (an
    # interrupted launch, or a failed run) and it runs before the agent starts. A completed
    # marker suppresses reruns until a lockfile changes.
    marker = _marker(wt)
    return not marker.get("ok") or marker.get("lock_hash") != lock_hash(run, wt)


def tail(log: Path, lines: int = 5) -> str:
    try:
        return " | ".join(log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-lines:])
    except OSError:
        return ""


def execute(run: dict, wt: Path, log: Path, *, marker: bool = False,
            environment: dict[str, str] | None = None) -> dict:
    """Run the setup command in `wt`, output to `log`. Returns command, exit, seconds, timed_out, lock_hash, log."""
    cfg = settings(run)
    log.parent.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in (os.environ if environment is None else environment).items()
           if not (k.startswith("OFFICE_") and k not in ("OFFICE_DATA_HOME", "OFFICE_STATE_HOME"))}
    started, timed_out = time.time(), False
    with log.open("w", encoding="utf-8") as fh:
        proc = subprocess.Popen(**portable.shell_run_args(cfg["setup"], env), cwd=str(wt), stdout=fh,
                                stderr=subprocess.STDOUT, **portable.session_kwargs())
        try:
            code = proc.wait(timeout=cfg["timeout"])
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                portable.killpg(proc.pid, portable.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
            code = 124
            fh.write(f"\nsetup timed out after {cfg['timeout']}s\n")
    os.chmod(log, 0o600)
    result = {"command": cfg["setup"], "exit": code, "seconds": round(time.time() - started, 2),
              "timed_out": timed_out, "lock_hash": lock_hash(run, wt), "log": str(log)}
    if not marker or code != 0:  # only task worktrees outlive one run (and ignore .office/); only success marks done
        return result
    try:
        (Path(wt) / MARKER).parent.mkdir(parents=True, exist_ok=True)
        (Path(wt) / MARKER).write_text(json.dumps({**result, "ok": True}), encoding="utf-8")
    except OSError:
        pass
    return result


COMMAND_NOT_FOUND = 127  # /bin/sh: the setup command (or a program it starts) is not on PATH


def not_found_refusal(result: dict, task_id: str | None) -> Refused:
    """Setup that cannot start at all (#364): it fails the same way in every worktree, so the executor would
    work without its dependencies and its checks would fail confusingly. The dispatch stops instead."""
    task = task_id or "<task>"
    return Refused("worktree-setup-not-found",
                   "worktree setup command not found (exit 127), so every worktree's setup would fail the same way; "
                   f"office doctor names the missing program; install it or fix worktree.setup (office resume takes the new "
                   f"value), then office rerun {task} --fresh; log {result['log']}",
                   scope=task_id, preserved="the worktree and setup log; no agent was started",
                   next_step=f"office doctor; install the program or fix worktree.setup in .auto-office/config.yaml and run "
                             f"office resume to take it, then office rerun {task} --fresh")


def failure_text(result: dict) -> str:
    why = f"timed out after {result['seconds']:.0f}s" if result.get("timed_out") else f"exit {result['exit']}"
    note = tail(Path(result["log"]))
    return f"worktree setup failed ({why}); log {result['log']}" + (f"; last lines: {note}" if note else "")


def record(run: dict, kind: str, result: dict, *, task_id: str | None = None, dispatch_id: str | None = None) -> None:
    """Emit setup.done (runtime audience) or setup.failed (orchestrator audience, shown by office wait)."""
    con = db.connect()
    try:
        ok = result["exit"] == 0
        summary = (f"{kind} worktree setup ok in {result['seconds']}s" if ok
                   else f"{kind} {failure_text(result)}")
        payload = {k: result[k] for k in ("command", "exit", "seconds", "log")}
        with db.transaction(con, run["id"]):
            state.emit(con, run, "setup.done" if ok else "setup.failed", summary,
                       audience="runtime" if ok else "orchestrator", task_id=task_id, dispatch_id=dispatch_id,
                       payload={**payload, "kind": kind})
    finally:
        con.close()


def prepare(run: dict, wt: Path, kind: str, log: Path, *, created: bool, task_id: str | None = None,
            dispatch_id: str | None = None, environment: dict[str, str] | None = None) -> dict | None:
    """Run setup when due and record it. Returns the result, or None when nothing ran."""
    if not should_run(run, wt, kind, created=created):
        return None
    result = execute(run, wt, log, marker=kind == "task", environment=environment)
    record(run, kind, result, task_id=task_id, dispatch_id=dispatch_id)
    return result
