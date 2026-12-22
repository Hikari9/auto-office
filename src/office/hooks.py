"""Harness hook shim: `office hook <event> --harness <h> --office-managed`.

Hooks only nudge and inject; explicit office commands are the contract. A hook
never starts or binds a run, never mints a pass, and fails open (except the
tool.pre hard stop for a bound worker on harnesses with a verified denial).

The unbound path reads environment variables and stats files only, so it
stays within the architecture's 50 ms budget before the runtime is imported.
"""
from __future__ import annotations

import json
import os
import re
import hashlib
import sys
import threading
import time
from pathlib import Path

# prompt.submit blocks the user's prompt until the hook exits or the host kills it, so it gets a tight timeout
# (`office install` writes PROMPT_HOOK_TIMEOUT_S; every other Office hook keeps 20 s) and three nested bounds:
#   process start + imports   PROMPT_HOOK_STARTUP_MARGIN_S, spent before main() runs and not measurable from inside it
#   wall-clock cap on main()  PROMPT_HOOK_WALL_CLOCK_SECONDS = timeout - margin; main() answers 0 at the cap whatever hangs
#   lock-wait budget          PROMPT_HOOK_BUDGET_SECONDS, shared by runs.db and the root-wake flocks, below the cap so
#                             the deferral marker and the output still fit after a lock wait is given up
PROMPT_HOOK_TIMEOUT_S = 5
PROMPT_HOOK_STARTUP_MARGIN_S = 1.5
PROMPT_HOOK_WALL_CLOCK_SECONDS = PROMPT_HOOK_TIMEOUT_S - PROMPT_HOOK_STARTUP_MARGIN_S
PROMPT_HOOK_BUDGET_SECONDS = 2.0
INJECT_MAX_LINES = 12
INJECT_MAX_BYTES = 1024
EVENT_ALIASES = {
    "SessionStart": "session.start", "UserPromptSubmit": "prompt.submit", "PreToolUse": "tool.pre",
    "PostToolUse": "tool.post", "Stop": "turn.stop", "PreCompact": "compact.pre", "SessionEnd": "session.end",
}
DENY_CAPABLE = {"claude"}


def _primary_checkout(start: Path) -> Path | None:
    cur = start.resolve()
    for _ in range(40):
        dotgit = cur / ".git"
        if dotgit.is_dir():
            return cur
        if dotgit.is_file():
            try:
                text = dotgit.read_text().strip()
            except OSError:
                return None
            if text.startswith("gitdir:"):
                gitdir = (cur / text.split(":", 1)[1].strip()).resolve()
                common = gitdir
                cd = gitdir / "commondir"
                if cd.is_file():
                    common = (gitdir / cd.read_text().strip()).resolve()
                return common.parent if common.name == ".git" else common
            return None
        if cur.parent == cur:
            return None
        cur = cur.parent
    return None


def _session_files(primary: Path, harness: str, session: str | None) -> list[Path]:
    base = primary / ".office" / "sessions"
    out = []
    if session:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in session)
        out.append(base / f"{harness}-{safe}.json")
    pane = os.environ.get("HERDR_PANE_ID")
    if pane:
        out.append(base / ("herdr-" + "".join(c if c.isalnum() or c in "-_." else "_" for c in pane) + ".json"))
    return out


def _active_runs(primary: Path) -> list[tuple[str, str]]:
    """(run id, phase) from the fast-path projection and legacy pointers."""
    out = []
    active = primary / ".office" / "active"
    if active.is_dir():
        for p in active.iterdir():
            try:
                phase = p.read_text().split("\t", 1)[0].strip()
            except OSError:
                phase = "?"
            out.append((p.name, phase))
    refs = primary / ".office" / "runs"
    if refs.is_dir():
        for ref in refs.glob("*.ref"):
            try:
                state_json = Path(ref.read_text().strip()) / "state.json"
                phase = json.loads(state_json.read_text()).get("phase", "?")
            except (OSError, ValueError):
                continue
            if phase not in ("closed", "abandoned"):
                out.append((ref.stem, phase))
    return out


# Stat-only index of the native Claude roots (harness='proc' session bindings with a root wake) in this checkout, one
# file per process key under `.office/proc/`. It lets prompt.submit tell an unmanaged pane from a managed one without
# opening runs.db. root_wake writes an entry when `office resume` arms the wake and when the Stop watcher registers, and
# drops it when a prompt finds the binding ended. runs.db decides, never the index: a stale entry only sends the hook
# down the bounded DB path, which finds no binding.
def _proc_index_dir(primary: Path) -> Path:
    return primary / ".office" / "proc"


def proc_index_file(primary: Path, key: str) -> Path:
    return _proc_index_dir(primary) / hashlib.sha256(f"proc:{key}".encode()).hexdigest()[:32]


def native_proc_key() -> str | None:
    """Only a real Claude parent process is eligible for native Stop-hook wake. Imports no database code."""
    from office import discovery
    key = discovery.process_key()
    return key if key and key.split(":", 1)[0].lower() == "claude" else None


def proc_index_populated(primary: Path) -> bool:
    try:
        return any(not p.name.endswith(".tmp") for p in _proc_index_dir(primary).iterdir())
    except OSError:
        return False


PROC_INDEX_MAX_AGE_S = 14 * 86400  # a live root refreshes its entry on every Stop; an older one belongs to a dead process


def proc_index_add(primary: Path, key: str, run_id: str) -> None:
    target = proc_index_file(primary, key)
    target.parent.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - PROC_INDEX_MAX_AGE_S
    for old in target.parent.iterdir():
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(f"{run_id}\t{key}\n")
    os.replace(tmp, target)


def proc_index_remove(primary: Path, key: str) -> None:
    proc_index_file(primary, key).unlink(missing_ok=True)


def _disabled(primary: Path) -> bool:
    if (primary / ".office" / "hooks.on").exists():
        return False
    if (primary / ".office" / "hooks.off").exists():
        return True
    return (Path.home() / ".office" / "hooks.off").exists()


def _payload_session(payload: dict) -> str | None:
    return payload.get("session_id") or payload.get("conversationId") or payload.get("sessionId")


def _read_stdin() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        data = sys.stdin.read()
        return json.loads(data) if data.strip() else {}
    except (OSError, ValueError):
        return {}


_CAPPED = threading.Event()  # set when the wall-clock cap passed: nothing the abandoned worker still does may print


def main(argv: list[str]) -> int:
    if not argv:
        return 0
    event = EVENT_ALIASES.get(argv[0], argv[0])
    if event != "prompt.submit":
        return _run(event, argv)
    # The work runs on a daemon thread so a call that hangs (a wedged filesystem, `ps`, a lock the budget cannot
    # reach) cannot hold the prompt: at the cap this returns 0 and the process exits without the thread.
    _CAPPED.clear()
    started = time.monotonic()
    done: list[int] = []

    def work() -> None:
        try:
            done.append(_run(event, argv, started))
        except BaseException as exc:  # fail open: a prompt is never blocked by Office
            _log_error(None, event, "claude", exc)
            done.append(0)

    worker = threading.Thread(target=work, name="office-prompt-hook", daemon=True)
    worker.start()
    worker.join(PROMPT_HOOK_WALL_CLOCK_SECONDS)
    if worker.is_alive():
        _CAPPED.set()
        logger = threading.Thread(target=_log_error, daemon=True, args=(
            None, event, "claude", TimeoutError(f"prompt.submit passed its {PROMPT_HOOK_WALL_CLOCK_SECONDS:g} s wall-clock cap")))
        logger.start()
        logger.join(0.25)
    return 0


def _run(event: str, argv: list[str], started: float | None = None) -> int:
    deadline = started + PROMPT_HOOK_BUDGET_SECONDS if started is not None else None
    harness = "claude"
    if "--harness" in argv:
        i = argv.index("--harness")
        if i + 1 < len(argv):
            harness = argv[i + 1]
    if os.environ.get("OFFICE_HOOKS", "").lower() in ("off", "0", "false"):
        return 0
    payload = _read_stdin()
    if event == "shell.pre":
        return _shell_guard(harness, payload)
    session = _payload_session(payload)
    cwd = Path(payload.get("cwd") or os.getcwd())
    primary = _primary_checkout(cwd)
    if primary is None:
        return 0
    bound_files = [p for p in _session_files(primary, harness, session) if p.exists()]
    worker = bool(os.environ.get("OFFICE_DISPATCH_ID"))
    native_key = None
    if event == "prompt.submit" and harness == "claude" and not worker and proc_index_populated(primary):
        # Another native root's entry is not this pane's: only an entry for this pane's own process key makes it a
        # native root (the key lookup runs `ps` once, here, and root_wake reuses it).
        key = native_proc_key()
        if key and proc_index_file(primary, key).exists():
            native_key = key
    if event == "prompt.submit" and not worker and not bound_files and native_key is None:
        return 0  # an unmanaged pane: stat-only checks above, no run projection reads, no root_wake, no runs.db
    runs = _active_runs(primary)
    if not runs:
        return 0
    # Claude Stop's asyncRewake hook is deliberately process-bound. The Stop
    # payload has a native session ID, but no pre-existing .office/sessions file
    # for that ID: the verified `office resume` bound the ancestor Claude process.
    # Never select a run merely because it is the sole active run here.
    # prompt.submit blocks the user's prompt behind Claude Code's hook timeout, so every lock it waits on shares the
    # one `deadline` budget; a write it cannot make in time is deferred (root_wake.apply_pending), never waited for.
    # An unmanaged pane (no session file, no dispatch env, no indexed native root) touches nothing but the stat-only
    # indexes above: it never opens runs.db.
    if harness == "claude" and (event == "turn.stop" or native_key) and not _disabled(primary):
        try:
            from office import root_wake
            if event == "turn.stop":
                return root_wake.native_stop_hook(payload)
            root_wake.native_prompt_started(payload, deadline=deadline, primary=primary, key=native_key)
        except Exception as exc:
            _log_error(primary, event, harness, exc)
            if event == "turn.stop":
                return 0  # fail open: never accidentally block Claude's turn
    if not bound_files and not worker:
        if event == "session.start" and not _disabled(primary):
            if len(runs) == 1:
                _say(harness, event, f"Active Office run {runs[0][0][:8]} (phase {runs[0][1]}). office resume to bind.")
            else:
                _say(harness, event, f"{len(runs)} active Office runs here. office list, then office resume <id> to bind.")
        return 0
    if _disabled(primary):
        return 0
    try:
        return _bound(event, harness, payload, bound_files, worker, deadline)
    except Exception as exc:  # fail open, but leave a trace for office doctor
        _log_error(primary, event, harness, exc)
        return 0


def _bound(event: str, harness: str, payload: dict, bound_files: list[Path], worker: bool,
           deadline: float | None = None) -> int:
    import sqlite3
    from office import db, guide, state
    run_id = os.environ.get("OFFICE_RUN_ID")
    if not run_id and bound_files:
        run_id = json.loads(bound_files[0].read_text()).get("run_id")
    if not run_id:
        return 0
    con = db.connect(busy_timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
    try:
        run = state.get_run(con, run_id)
        if run is None or state.is_terminal(run):
            return 0
        from office import version
        if not version.serves(run["office_version"], version.current()):
            return 0  # a run is served only by a runtime on its release line
        dispatch_id, session = os.environ.get("OFFICE_DISPATCH_ID"), _payload_session(payload)
        if dispatch_id and session:
            # Resume needs the harness session id: take it from the first event that carries one.
            # A failure here must not skip the write guard below.
            try:
                from office import dispatch
                dispatch.record_session(con, run, dispatch_id, str(session), harness=harness, source="hook")
            except Exception as exc:
                _log_error(None, event, harness, exc)
        if event == "session.start":
            source = payload.get("source", "startup")
            if source in ("resume", "compact", "startup"):
                res = guide.status(con, run)
                lines = res.lines[:10] + ([f"next: {res.next}"] if res.next else []) + ["office status --verbose"]
                _say(harness, event, _budget(lines))
            return 0
        if event == "prompt.submit":
            lines = []
            if worker and os.environ.get("OFFICE_DISPATCH_ID"):
                from office import amend
                lines = (amend.pending_block(con, run, os.environ["OFFICE_DISPATCH_ID"])
                         + amend.pending_messages(con, run, os.environ["OFFICE_DISPATCH_ID"]))
            else:
                from office import root_wake
                try:  # a cursor advance an earlier hook deferred, so its events are not shown twice
                    root_wake.apply_pending(con, run["id"], deadline=deadline)
                except (root_wake.LockTimeout, sqlite3.OperationalError):
                    pass
                events = state.unread_events(con, run["id"], "orchestrator", ("orchestrator",), limit=8)
                lines = [f"office: {e['summary']}" for e in events]
                if events:
                    text = _budget(lines)
                    shown = text.count("\n") + 1
                    through = events[min(shown, len(events)) - 1]["seq"]
                    try:
                        with db.transaction(con, run["id"]):
                            state.advance_cursor(con, run["id"], "orchestrator", through)
                    except sqlite3.OperationalError:
                        if deadline is None:
                            raise
                        root_wake.defer_cursor(run["id"], "orchestrator", through)
            if lines:
                _say(harness, event, _budget(lines + ["office status --verbose"]))
            return 0
        if event == "tool.pre" and worker:
            return _guard_write(harness, payload, run, con)
        return 0
    finally:
        con.close()


def _guard_write(harness: str, payload: dict, run: dict, con) -> int:
    """Hard stop: a bound worker writing outside its own worktree."""
    from office import state
    d = state.get_dispatch(con, os.environ.get("OFFICE_DISPATCH_ID", ""))
    if not d or not d.get("worktree"):
        return 0
    tool_input = payload.get("tool_input") or {}
    target = tool_input.get("file_path") or tool_input.get("path") or tool_input.get("notebook_path")
    if not target:
        return 0
    wt = Path(d["worktree"]).resolve()
    try:
        Path(target).resolve().relative_to(wt)
        return 0
    except ValueError:
        pass
    reason = f"Office: this worker may only write inside its worktree ({wt}); {target} is outside it."
    if harness in DENY_CAPABLE:
        sys.stderr.write(reason + "\n")
        return 2
    sys.stderr.write("warning: " + reason + "\n")
    return 0


_SED_I = re.compile(r"(?<![\w./-])sed((?:[ \t]+-[A-Za-z]+)*?)[ \t]+(-[A-Za-z]*i)(?=[ \t])(?![ \t]+(?:''|\"\"))")


def _quoted_at(command: str, pos: int) -> bool:
    """Whether `pos` falls inside a single- or double-quoted string, or at or
    after an unquoted heredoc operator, whose body is data, not commands."""
    quote = None
    i = 0
    while i < pos:
        c = command[i]
        if quote is None and c in "'\"":
            quote = c
        elif c == quote:
            quote = None
        elif c == "\\" and quote != "'":
            i += 1
        elif quote is None and command.startswith("<<", i):
            return True
        i += 1
    return quote is not None


def portable_sed(command: str) -> str | None:
    """`sed -i <script>` rewritten to BSD's `sed -i '' <script>`, or None when
    nothing changes. BSD sed takes the word after -i as a backup suffix, so the
    GNU form either errors or, with `-i -e`, edits and leaves a `<file>-e` copy.
    The script is left byte-identical: translating it to another regex dialect
    (perl -pi) would change what BRE escapes such as \\( and \\{ mean."""
    out, last, changed = [], 0, False
    for m in _SED_I.finditer(command):
        if _quoted_at(command, m.start()):
            continue
        out.append(command[last:m.end()] + " ''")
        last = m.end()
        changed = True
    return "".join(out) + command[last:] if changed else None


def _gnu_sed() -> bool:
    import subprocess
    try:
        return subprocess.run(["sed", "--version"], capture_output=True, timeout=2).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _shell_guard(harness: str, payload: dict) -> int:
    """PreToolUse(Bash): make a GNU-style in-place sed portable on macOS. The
    rewritten command still goes through the harness's permission flow (no
    permissionDecision is returned), and anything unexpected fails open."""
    if harness != "claude" or sys.platform != "darwin":
        return 0
    tool_input = payload.get("tool_input") or {}
    command = tool_input.get("command")
    if not isinstance(command, str) or "sed" not in command:
        return 0
    fixed = portable_sed(command)
    if fixed is None or _gnu_sed():
        return 0
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "updatedInput": {**tool_input, "command": fixed},
        "additionalContext": "Office rewrote `sed -i` to `sed -i ''` (BSD sed on macOS). Check git diff that the edit landed.",
    }}))
    return 0


def _budget(lines: list[str]) -> str:
    out, size = [], 0
    for line in lines[:INJECT_MAX_LINES]:
        line = line.replace("\x1b", "")
        if size + len(line) + 1 > INJECT_MAX_BYTES:
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def _say(harness: str, event: str, text: str) -> None:
    if not text or _CAPPED.is_set():
        return
    if harness in ("claude",):
        print(text)
    elif harness == "codex":
        # No verified injection channel on Codex: say nothing into context.
        sys.stderr.write(text + "\n")
    else:
        sys.stderr.write(text + "\n")


def _log_error(primary: Path | None, event: str, harness: str, exc: Exception) -> None:
    try:
        from office import paths
        log = paths.state_home() / "hook-errors.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as fh:
            fh.write(json.dumps({"event": event, "harness": harness, "error": f"{type(exc).__name__}: {exc}"[:300]}) + "\n")
    except Exception:
        pass
