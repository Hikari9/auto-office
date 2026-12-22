"""Hermes access: which providers Hermes can reach, how to launch it, and what a run reports back.

Nothing here reads a secret value. `hermes auth list` is parsed for provider names and credential status only; a
credential's label, id and source are dropped at the parser.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from office import db, paths, portable, util

AUTH_LIST_TIMEOUT_S = 20
# Every HERMES_* variable steers Hermes (model, provider, config, session). A launch clears them so a dispatch
# runs the route Office pinned, not whatever the operator's shell exported; HERMES_HOME names the profile.
ENV_PREFIX = "HERMES_"
ENV_KEEP = frozenset({"HERMES_HOME"})

_PROVIDER = re.compile(r"^(?P<name>[A-Za-z0-9][\w.-]*) \((?P<count>\d+) credentials?\):\s*$")
_CREDENTIAL = re.compile(r"^\s+#\d+\s+\S+\s+\S+\s+(?P<rest>.*)$")


def parse_auth_list(text: str) -> dict[str, dict[str, int]]:
    """provider -> {"credentials", "usable", "exhausted"} from `hermes auth list` output.

    A `name (N credentials):` heading opens a provider; each `#n` line under it is one credential, exhausted when
    the line says so. A provider that is only mentioned (`nous: ... Run hermes auth upgrade`) holds no credential.
    """
    out: dict[str, dict[str, int]] = {}
    current: dict[str, int] | None = None
    for line in (text or "").splitlines():
        heading = _PROVIDER.match(line)
        if heading:
            current = out.setdefault(heading["name"], {"credentials": 0, "usable": 0, "exhausted": 0})
            continue
        cred = _CREDENTIAL.match(line)
        if cred and current is not None:
            current["credentials"] += 1
            current["exhausted" if re.search(r"\bexhausted\b", cred["rest"]) else "usable"] += 1
        elif line.strip() and not line.startswith(" "):
            current = None
    return out


def auth_status(*, hermes: str | None = None) -> dict[str, dict[str, int]]:
    """With `hermes`: `parse_auth_list` of a live `hermes auth list` ({} when it is absent, slow or errors).
    Without: the stored result, which runs no process and is {} while unknown (#1700)."""
    if not hermes:
        return stored()["providers"] or {}
    return _probe(hermes)[1] or {}


def _probe(exe: str) -> tuple[str, dict[str, dict[str, int]] | None]:
    """One live `hermes auth list`: ("ok", providers), ("timeout", None) or ("error", None).

    Output goes to an anonymous file, not a pipe: on Windows a timed-out launcher's child can keep a pipe open, and
    reading it would block past the timeout."""
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.run([exe, "auth", "list"], stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL,
                                  timeout=AUTH_LIST_TIMEOUT_S, env=launch_env(os.environ))
        except subprocess.TimeoutExpired:
            return "timeout", None
        except (OSError, subprocess.SubprocessError):
            return "error", None
        if proc.returncode != 0:
            return "error", None
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
        providers = parse_auth_list(text)
        # Output with no provider heading that is not blank is not an empty store Office understands: keep the last good.
        if not providers and text.strip():
            return "error", None
        return "ok", providers


# The last probe, shared by every Office process: provider names with credential counts, the outcome and timestamps.
# No credential value, label or id is written. Only `refresh` writes it, one process at a time.
STATE_FILE = "hermes-providers.json"
STATE_LOCK = "hermes-providers.lock"
STALE_AFTER_S = 600  # a result this old is probed again on the next Hermes launch
BACKOFF_S = 300  # after a timeout or error, no new probe for this long; the last good providers stay


def state_dir() -> Path:
    """The directory of the stored result and its lock: the state home. One helper, so tests/conftest.py can point it at a
    session directory instead of the host's own state home."""
    return paths.state_home()


def stored() -> dict:
    """The stored probe result. Reads the file only; no process runs.

    `providers` is None while no probe has succeeded: unknown, which is not a missing credential. `good_at` is the last
    success, `outcome` the last attempt's, and `retry_at` the time before which no new probe runs."""
    try:
        data = json.loads((state_dir() / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    data = data if isinstance(data, dict) else {}
    return {"providers": _valid_providers(data.get("providers")),
            "good_at": _number(data.get("good_at")), "outcome": data.get("outcome"),
            "retry_at": _number(data.get("retry_at"))}


def _valid_providers(value) -> dict[str, dict[str, int]] | None:
    """The stored provider counts, or None when the file does not hold the shape this version writes (unknown)."""
    if not isinstance(value, dict):
        return None
    if all(isinstance(info, dict) and all(isinstance(info.get(k), int) for k in ("credentials", "usable", "exhausted"))
           for info in value.values()):
        return value
    return None


def _number(value) -> float | None:
    """A finite number from the stored file, or None: a huge integer or NaN reads as no time."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def refresh(*, hermes: str | None = None, force: bool = False) -> str:
    """Probe `hermes auth list` into the stored result when it is due.

    Returns "absent" (no Hermes; nothing written), "busy" (another process holds the refresh), "fresh" or "backoff"
    (not due), or the probe's outcome: "ok", "timeout" or "error". A failed probe keeps the last good providers and
    waits BACKOFF_S. The lock is taken without waiting: a busy caller reads the stored result. A write error propagates."""
    exe = hermes or shutil.which("hermes")
    if not exe:
        return "absent"
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / STATE_LOCK).open("a+") as fh:
        try:
            portable.lock_exclusive(fh, blocking=False)
        except BlockingIOError:
            return "busy"
        try:
            now, prior = time.time(), stored()
            due = None if force else _not_due(prior, now)
            if due:
                return due
            outcome, providers = _probe(exe)
            _write(outcome, providers, prior, now)
            return outcome
        finally:
            portable.unlock(fh)


def _fresh(state: dict, now: float) -> bool:
    """A good result this old or younger, with providers that read. A time after `now` (a clock stepped back) is not fresh."""
    return (state["providers"] is not None and state["good_at"] is not None
            and 0 <= now - state["good_at"] < STALE_AFTER_S)


def _not_due(state: dict, now: float) -> str | None:
    if state["retry_at"] is not None and now < state["retry_at"] <= now + BACKOFF_S:
        return "backoff"
    if _fresh(state, now):
        return "fresh"
    return None


def _write(outcome: str, providers: dict | None, prior: dict, now: float) -> None:
    if outcome == "ok":
        record = {"providers": providers, "good_at": now, "outcome": outcome, "attempt_at": now, "retry_at": None}
    else:
        record = {"providers": prior["providers"], "good_at": prior["good_at"], "outcome": outcome,
                  "attempt_at": now, "retry_at": now + BACKOFF_S}
    util.atomic_write_json(state_dir() / STATE_FILE, record)


def refresh_if_stale() -> str | None:
    """`refresh` for a caller that may hold a write transaction (#1700). A probe is a process, so inside one this does
    nothing and returns None. A result that cannot be written is kept as it is: "unwritable"."""
    if db.in_write_transaction() is not None:
        return None
    try:
        return refresh()
    except OSError:
        return "unwritable"


def status_line() -> str:
    """One `office status` line: the stored providers and their age, or that they are unknown (#1700)."""
    state = stored()
    if state["providers"] is None:
        last = f"; last probe {state['outcome']}" if state["outcome"] else ""
        return f"hermes providers: unknown, no successful probe yet{last}"
    age = max(0, int((time.time() - state["good_at"]) // 60)) if state["good_at"] is not None else None
    note = "" if state["outcome"] in (None, "ok") else f"; last probe {state['outcome']}"
    return (f"hermes providers: {', '.join(_usable(state['providers'])) or 'none usable'}"
            f" as of {age if age is not None else '?'}m ago{note}")


def reachable_providers(*, hermes: str | None = None) -> list[str]:
    """Sorted provider names with a usable credential (#1700).

    With `hermes`, a live probe. With none, the stored result and no process: [] when Hermes is absent. While the
    result is unknown, the providers the catalog's Hermes routes pin, so an unknown result blocks no route. A good
    result older than STALE_AFTER_S no longer proves a missing credential, so its usable providers join the pinned ones until the next Hermes launch refreshes it."""
    if hermes:
        return _usable(auth_status(hermes=hermes))
    if not shutil.which("hermes"):
        return []
    state = stored()
    if state["providers"] is None:
        return _pinned_providers()
    usable = _usable(state["providers"])
    if _fresh(state, time.time()):
        return usable
    return sorted(set(usable) | set(_pinned_providers()))


def _usable(auth: dict[str, dict[str, int]]) -> list[str]:
    return sorted(name for name, info in auth.items() if info["usable"] > 0)


def _pinned_providers() -> list[str]:
    """Providers the catalog's Hermes routes pin. Imported here: candidates imports route_policy, which imports this module."""
    from office import candidates
    pinned = {expected_route(row.get("invocation_model_id") or "")[0] for row in candidates.catalog_rows()
              if row.get("invocation_harness") == "hermes"}
    return sorted(p for p in pinned if p)


def launch_env(env) -> dict[str, str]:
    """`env` without any HERMES_* variable but HERMES_HOME."""
    return {k: v for k, v in env.items() if not k.startswith(ENV_PREFIX) or k in ENV_KEEP}


def scrub_shell_line() -> str:
    """A POSIX line for a pane shell (its environment is not ours) that unsets the same variables."""
    keep = " ".join(sorted(ENV_KEEP))
    return (f"for _v in $(env | sed -n 's/^\\({ENV_PREFIX}[A-Za-z0-9_]*\\)=.*/\\1/p'); do "
            f"case \" {keep} \" in *\" $_v \"*) ;; *) unset \"$_v\";; esac; done; unset _v")


_EXEC = re.compile(r"^exec\s+(?:'([^']+)'|\"([^\"]+)\"|(\S+))\s", re.M)
# A forwarding wrapper: its exec line hands every argument straight to another file (`exec <path> "$@"`), as an
# installer's ~/.local/bin/hermes does in front of the git checkout's own wrapper (#1321).
_FORWARD = re.compile(r"^exec\s+(?:'([^']+)'|\"([^\"]+)\"|(\S+))\s+\"\$@\"\s*$", re.M)
_MAX_WRAPPER_HOPS = 4
_ROOT = re.compile(r"sys\.path\.insert\(0,\s*(?:'\"'\"')?([^'\"\s,)]+)")


def resolve_launcher(hermes: str | None = None) -> list[str] | None:
    """argv prefix that starts Hermes as a process Herdr's `hermes` agent kind recognises.

    A git-installed Hermes puts a shell wrapper on PATH that execs `python3 -I -c '<inline script>'`: the running
    process then carries no `hermes` in its argv and Herdr cannot detect it. The checkout holds the real launcher
    script (`<install>/hermes`), which runs under the same interpreter, so the resolved form is
    `[interpreter, <install>/hermes]`. A wrapper that only forwards (`exec <path> "$@"`, as an installer's
    ~/.local/bin/hermes does) is followed, up to a few hops, to the wrapper it forwards to (#1321). Any other
    `hermes` (a console script, a binary) is returned as itself; None when Hermes is not installed.
    """
    exe = hermes or shutil.which("hermes")
    if not exe:
        return None
    current, seen = exe, set()
    for _ in range(_MAX_WRAPPER_HOPS):
        seen.add(current)
        try:
            head = Path(current).read_bytes()[:65536]
        except OSError:
            return [exe]
        if not head.startswith(b"#!/bin/sh"):
            return [exe]
        text = head.decode("utf-8", "replace")
        found = _EXEC.search(text)
        interpreter = next((g for g in found.groups() if g), None) if found else None
        root = _ROOT.search(text)
        script = Path(root[1]) / "hermes" if root else None
        if interpreter and script and Path(interpreter).is_file() and script.is_file():
            return [interpreter, str(script)]
        forward = _FORWARD.search(text) if root is None else None
        target = next((g for g in forward.groups() if g), None) if forward else None
        if not target or target in seen or not Path(target).is_file():
            return [exe]
        current = target
    return [exe]


def write_launcher_shim(directory: Path, hermes: str | None = None) -> dict[str, str]:
    """Env that puts a detectable `hermes` first on PATH; {} when the PATH one is already detectable.

    `herdr agent start --kind hermes` runs the PATH `hermes`. The shim execs the resolved launcher, so the
    foreground process in the pane is `python3 <install>/hermes ...`.
    """
    launcher = resolve_launcher(hermes)
    if not launcher or len(launcher) < 2:
        return {}
    shim = Path(directory) / "hermes"
    shim.parent.mkdir(parents=True, exist_ok=True)
    quoted = " ".join("'" + part.replace("'", "'\"'\"'") + "'" for part in launcher)
    shim.write_text(f"#!/bin/sh\nexec {quoted} \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    return {"PATH": f"{shim.parent}{os.pathsep}{os.environ.get('PATH', '')}"}


def read_usage(path: str | Path) -> dict | None:
    """The `--usage-file` report, or None when it is missing or not a JSON object."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _norm(value: object) -> str:
    return str(value or "").strip().lower()


def expected_route(slug: str) -> tuple[str | None, str]:
    """(provider, model) a pinned slug names: `provider:model` pins both, a bare id only the model."""
    provider, sep, model = slug.partition(":")
    return (provider, model) if sep and provider and model else (None, slug)


def readback_problem(slug: str, usage: dict | None, *, require_completed: bool = False) -> str | None:
    """Why the usage report is not the route the dispatch pinned, or None when it matches.

    A missing report is a problem too: with no readback the model that ran is unknown. A model matches exactly
    or as the tail of a vendor-qualified id (`anthropic/claude-x` reports `claude-x`, or the reverse).
    `require_completed` (a clean exit) fails closed unless `completed` is exactly true.
    """
    if usage is None:
        return "Hermes wrote no usage report, so the model that ran is unknown"
    provider, model = expected_route(slug)
    got_model, got_provider = _norm(usage.get("model")), _norm(usage.get("provider"))
    want = _norm(model)
    if not got_model or not (got_model == want or got_model.endswith("/" + want) or want.endswith("/" + got_model)):
        return f"Hermes ran model {usage.get('model')!r}, not the pinned {model!r}"
    if provider and got_provider != _norm(provider):
        return f"Hermes ran provider {usage.get('provider')!r}, not the pinned {provider!r}"
    if require_completed and usage.get("completed") is not True:
        return f"Hermes exited cleanly but reported completed={usage.get('completed')!r}, not true"
    return None
