"""Opt-in, run-scoped root continuation transport (issue #723).

This is not a second lifecycle engine. The Office event log is authority; rows here
are durable notification receipts. No agent is started or user authority minted.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import uuid
import re
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

from office import db, discovery, hooks, paths, portable, state, storage_rules, version
from office.util import now_iso, parse_iso, pid_alive, sha256_obj

# Event families with an actual lifecycle outcome or a possible next step.
# In particular launch.*, setup.*, logs, and wait.* must never wake a root.
ACTIONABLE = frozenset({
    "submit", "submit.refused", "submit.rejected", "task.blocked", "task.paused",
    "task.accepted", "task.findings_queued", "task.restack_needed", "task.scope_requested",
    "task.raised", "task.amend_undelivered", "dispatch.ended", "dispatch.reaped",
    "gate.pass", "gate.approved", "gate.attention", "gate.unavailable",
    "gate.recheck", "gate.changes_required", "gate.brief_defect", "gate.escalated",
    "plan.pass", "plan.ready", "plan.approved", "plan.unavailable", "plan.recheck",
    "plan.changes_required", "plan.questions", "plan.intake_gap", "plan.budget_exhausted",
    "convergence.verdict", "convergence.approved", "convergence.recheck",
    "convergence.unavailable", "convergence.intake_gap", "convergence.escalation",
    "integration.accepted", "integration.failed", "integration.conflict", "integration.stale",
    "pr.error", "pr.merged", "worker.signal", "watchdog.stall", "amendment.applied", "amendment.contract_changed",
    "requirements.changed", "finding.disposition", "authority.plan", "authority.land",
    "ctx.high",
    # an executor reached its context cap, or its requested rotation was skipped (#939)
    "executor.context_cap", "executor.rotate_skipped",
    # review gates past a bound (#919)
    "review.queued_too_long", "review.stalled", "review.closed_unread",
    # the install was rebuilt under a running root wake and is healthy again (#920)
    "office.reinstalled",
    # a route the run fell back from is available again (#921)
    "route.recovered",
})
MIN_POLL = 0.5
LOCK_POLL_SECONDS = 0.02  # retry interval of a flock taken with a wait budget
PENDING_WAIT_SECONDS = 1.0  # budget for applying a deferred marker outside a hook
# A delivered wake the root has not yet observed (`office context`) holds back a newer wake this long. The root reads
# fresh Office state when it handles the first wake, so a second prompt is redundant. If the root never observes, the
# held receipts are delivered once, with the latest event id, when the window ends: the at-least-once guarantee of
# #723 is kept as a timer, not a drop.
COALESCE_SECONDS = 180.0
BUSY_HOLD_SECONDS = 600.0  # how long intents wait for a working root before a stall is recorded (#1563)
BUSY_HOLD_REASON = "root busy; queued for idle"
BUSY_STALL_REASON = "root busy; stalled"
FAILURE_BACKOFF_CAP = 30.0  # a supervisor tick that keeps failing retries no faster than this (#920)
MAX_ATTEMPTS = 4
WATCHDOG_POLL_SECONDS = 15.0  # separate from completion wake
# Herdr reports a Claude agent whose turn finished as `done` until its pane is
# focused, then `idle`. Both mean the turn ended and the composer is free; an
# unattended root that just finished its turn is normally `done`.
IDLE_STATES = frozenset({"idle", "done"})



_LOCAL = threading.local()  # per-thread reentrancy; other threads must block


def _held() -> dict[str, int]:
    if not hasattr(_LOCAL, "held"):
        _LOCAL.held = {}
    return _LOCAL.held


class LockTimeout(OSError):
    """A lock was still held when the caller's wait budget ran out."""


def _acquire(fh, deadline: float | None, label: str) -> None:
    """Take the exclusive lock: blocking without a deadline, otherwise a non-blocking retry loop that gives
    up (LockTimeout) once time.monotonic() passes `deadline`. One try is always made."""
    if deadline is None:
        portable.lock_exclusive(fh)
        return
    while True:
        try:
            portable.lock_exclusive(fh, blocking=False)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LockTimeout(f"{label} lock still held at the wait budget") from None
            time.sleep(LOCK_POLL_SECONDS)


@contextlib.contextmanager
def _flock(key: str, path: Path, deadline: float | None = None):
    """Exclusive file lock, reentrant within one thread; other threads block (or, with a `deadline`, time out)."""
    held = _held()
    if key in held:
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as fh:
        _acquire(fh, deadline, key)
        held[key] = 1
        try:
            yield
        finally:
            del held[key]
            portable.unlock(fh)


def _reinstall_mark(run_id: str) -> Path:
    return paths.run_dir(run_id) / "root-wake-reinstall.mark"


def _mark_reinstall(run_id: str) -> bool:
    """Open a recovery episode for this run. True only for the first mark.

    The token goes into a temp file that is hard-linked into place, so the mark never exists without its
    token. Any OSError means the episode cannot be recorded, or one is already open; the caller keeps running."""
    mark = _reinstall_mark(run_id)
    tmp = mark.with_name(f"{mark.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(uuid.uuid4().hex)
        os.link(tmp, mark)
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()
    return True


def _tick_failed(run_id: str, exc: Exception) -> None:
    """A tick raised ImportError or OSError: the signature of an install replaced under this process (#833, #920).

    Only the first failure of an episode prints. A later healthy tick records the recovery."""
    if _mark_reinstall(run_id):
        with contextlib.suppress(OSError):  # a closed stderr must not end the supervisor
            print(f"root wake: tick failed ({type(exc).__name__}: {exc}); retrying", file=sys.stderr)


def _recorded(con, run_id: str, token: str) -> bool:
    """True when an `office.reinstalled` event already carries this mark token."""
    return con.execute("SELECT 1 FROM events WHERE run_id=? AND kind='office.reinstalled' "
                       "AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.mark') END = ?",
                       (run_id, token)).fetchone() is not None


_HEALTH_PROBE = "import office.cli; from office import version; version.current()"


class InstallUnhealthy(OSError):
    """The install is not healthy yet. Raised inside a supervisor tick, so the tick counts as failed and backs off (#920)."""


def _install_healthy() -> bool:
    """True when a fresh interpreter imports the CLI and resolves the version from disk (#920).

    A fresh process is required: this one already holds the modules it loaded before the replacement. `-I` keeps the
    working directory and PYTHONPATH off sys.path, so a stray `office/` there cannot pass or fail the probe."""
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", _HEALTH_PROBE], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _warm_version() -> None:
    """Resolve the Office version before a supervisor or watchdog opens a write transaction (#1700).

    The first event a process writes names the version, and a source checkout resolves it with git processes:
    resolved here, that spawn happens outside the lock, and later events read the memoised answer."""
    version.current()


def _retry_delay(failures: int) -> float:
    """Seconds to sleep before the next supervisor tick: MIN_POLL when healthy, else doubling per consecutive failure."""
    if failures == 0:
        return MIN_POLL
    return min(MIN_POLL * 2 ** min(failures, 16), FAILURE_BACKOFF_CAP)  # 2**16 * MIN_POLL already exceeds the cap


def _recover_reinstall(con, run: dict) -> bool:
    """Record one `office.reinstalled` event after a healthy tick ends an episode opened by `_tick_failed` (#920).

    The event needs a positive health probe. Until it passes the mark stays, and the tick that tried raises
    InstallUnhealthy so it backs off. The event carries the mark's token, and the mark is removed only after the
    event commits. A crash or a failed unlink after commit leaves the token recorded, so the retry removes the mark
    without recording again. A run that has ended gets no wake. The run lock serializes the supervisor and the
    watchdog thread."""
    mark = _reinstall_mark(run["id"])
    if not mark.exists():
        return False
    if not _install_healthy():
        raise InstallUnhealthy("install is not healthy yet; the recovery waits for a passing probe")
    with _flock(f"reinstall:{run['id']}", paths.run_dir(run["id"]) / "root-wake.reinstall.lock"):
        if not mark.exists():
            return False
        token = mark.read_text().strip()
        with db.transaction(con, run["id"]):  # the run check and the emit share one write transaction
            current = state.get_run(con, run["id"])
            if current and not state.is_terminal(current) and not _recorded(con, run["id"], token):
                state.emit(con, current, "office.reinstalled",
                           "Office install was unavailable and is healthy again; resume this run from its current state",
                           payload={"mark": token})
        mark.unlink()
    return True


def _pane_lock(pane: str):
    """Fences everything that can change which run a root pane belongs to
    (office start/resume rebinding, attach) against a wake being sent to it.
    Lock order everywhere: pane lock, then run lock, then SQLite."""
    name = sha256_obj(("herdr", pane))[:32]
    return _flock(f"pane:{pane}", paths.state_home() / "root-wake-locks" / f"{name}.lock")


def _native_proc_lock(key: str, deadline: float | None = None):
    """Fence a native Claude root's process binding across a wake and rebind."""
    name = sha256_obj(("proc", key))[:32]
    return _flock(f"proc:{key}", paths.state_home() / "root-wake-locks" / f"{name}.lock", deadline)


def _delivery_lock(run_id: str, deadline: float | None = None):
    """Serializes the final pre-send check and prompt with --wake-off and attach."""
    return _flock(f"run:{run_id}", paths.run_dir(run_id) / "root-wake.deliver.lock", deadline)


@contextlib.contextmanager
def rebind_fence(con, keys):
    """Held by office start/resume while they move the session binding: locks
    every Herdr pane among the caller's session keys, with no lookup first, so
    no wake to that pane can be between its final check and its send."""
    targets = sorted({(h, s) for h, s in keys if h in ("herdr", "proc") and s})
    with contextlib.ExitStack() as stack:
        for harness, ident in targets:
            stack.enter_context(_pane_lock(ident) if harness == "herdr" else _native_proc_lock(ident))
        yield


def _binding(con, run_id: str) -> dict | None:
    row = con.execute("SELECT * FROM root_wake_bindings WHERE run_id=? AND enabled=1", (run_id,)).fetchone()
    return dict(row) if row else None


def _authoritative_action_signature(con, run: dict) -> str | None:
    """Canonical next action plus durable review/finding/amendment changes.

    `guide._action_signature` intentionally tracks only task/revision/plan
    guidance for `office wait`. A second review verdict or amendment can be
    relevant even if that short guidance remains identical. Keep those *actual*
    SQLite lifecycle records in the wake signature; never hash mere log events.
    """
    from office import guide
    action = guide._action_signature(con, run)
    if action is None:
        return None
    return sha256_obj((action, *_review_records(con, run["id"])))


def _review_records(con, rid: str) -> tuple:
    """Finished gates, findings and amendment deliveries of a run, as stored."""
    # A queued or running gate is progress, not a result: its status flips must not re-wake a root whose next
    # action did not change. Every finished gate (a verdict, stale, cancelled) still changes the signature.
    gates = tuple(tuple(r) for r in con.execute(
        "SELECT id, task_id, revision_id, kind, status, verdict, round, attempt, summary "
        "FROM gates WHERE run_id=? AND status NOT IN ('queued','running') ORDER BY id", (rid,)).fetchall())
    findings = tuple(tuple(r) for r in con.execute(
        "SELECT id, task_id, revision_id, state, severity, blocking, disposition, summary "
        "FROM findings WHERE run_id=? ORDER BY id", (rid,)).fetchall())
    deliveries = tuple(tuple(r) for r in con.execute(
        "SELECT id, task_id, amendment_id, status, target_version FROM deliveries "
        "WHERE run_id=? ORDER BY id", (rid,)).fetchall())
    return gates, findings, deliveries


def _agent_in_pane(pane: str) -> tuple[str, str] | None:
    """Only Herdr's named Claude agent is supported by the pilot, never a shell."""
    from office import dispatch
    registered = (dispatch._herdr_json(["agent", "list"]).get("agents") or [])
    candidates = [a for a in registered if a.get("pane_id") == pane and a.get("agent") == "claude"
                  and isinstance(a.get("name"), str) and a["name"]]
    if len(candidates) != 1:
        return None
    name = candidates[0]["name"]
    current = dispatch._herdr_json(["agent", "get", name])
    agent = current.get("agent") or current
    if not isinstance(agent, dict) or agent.get("pane_id") != pane or agent.get("agent") != "claude":
        return None
    status = agent.get("status") or agent.get("agent_status") or "unknown"
    if status == "working" and _only_background_agents(dispatch._herdr_agent_text(name, "--source", "visible")):
        status = "idle"
    return name, status


# What Claude Code prints right above its prompt box once its turn has ended and only background agents run.
_WAITING_ON_AGENTS = re.compile(r"^\s*\S\s+Waiting for [1-9]\d* background agents? to finish\s*$")
_BOX_RULE = re.compile(r"^\s*─{10,}")


def _only_background_agents(screen: str | None) -> bool:
    """Whether a pane Herdr calls `working` has ended its turn and only waits for its background agents (#1748).

    Herdr reports both alike. The proof is the pane itself: the last line above the prompt box says so, the box is empty
    (nothing unsent would be typed over) and no footer offers to interrupt a turn. Anything else stays busy."""
    lines = [line for line in (screen or "").splitlines() if line.strip()]
    rules = [i for i, line in enumerate(lines) if _BOX_RULE.match(line)]
    if len(rules) < 2:
        return False
    top, bottom = rules[-2], rules[-1]
    return (top > 0 and _WAITING_ON_AGENTS.match(lines[top - 1]) is not None
            and [line.strip() for line in lines[top + 1:bottom]] == ["❯"]
            and not any("esc to interrupt" in line.lower() for line in lines[bottom + 1:]))


def _on_account(run: dict, pane: str):
    """Audit each account-switch dialog step answered in the root pane (#1483)."""
    from office import dispatch
    return lambda step, choice: dispatch._record_account_answer(run, None, pane, step, choice)


def _clear_account_dialog(run: dict, pane: str) -> bool:
    """Answer Claude's account-switch dialog in the root pane before a wake is typed there (#1483): the
    user's standing order is to accept the switch (Copy, never Exit). True when a step was answered."""
    from office import dispatch
    read = lambda: dispatch._pane_visible(pane)  # noqa: E731
    if not dispatch._account_menu(read()):
        return False
    with _pane_lock(pane):
        return bool(dispatch._answer_account(pane, read, dispatch._herdr_quiet, _on_account(run, pane)))


def _session_live(con, binding: dict) -> bool:
    """The wake target's session is still bound to its run as the orchestrator (#1237). `discovery.bind` moves a
    pane to the run it last resumed or started, so a pane that left is no wake target: delivery already reports
    it detached; status and guidance must not call it armed."""
    return con.execute("SELECT 1 FROM session_bindings WHERE run_id=? AND harness=? AND session_id=? "
                       "AND ended_at IS NULL", (binding["run_id"], binding["harness"],
                                                binding["session_id"])).fetchone() is not None


def armed(con, run: dict) -> bool:
    binding = _binding(con, run["id"])
    return binding is not None and _session_live(con, binding) and not _unserved(run, binding)


def _unserved(run: dict, binding: dict) -> str | None:
    """Why no supervisor serves this Herdr binding (#1786). The native Claude hook is its own watcher."""
    from office import supervisor
    return None if binding["harness"] == "proc" else supervisor.unserved(run)


def _off_marker(run_id: str) -> Path:
    """`--wake-off` is sticky: a plain resume must not re-arm wake until `office resume --auto-wake`."""
    return paths.run_dir(run_id) / "root-wake.off"


def _native_proc_key() -> str | None:
    return hooks.native_proc_key()


def _index_proc(run: dict, key: str) -> None:
    """Record this native root in the checkout's stat-only index (hooks.proc_index_*) so prompt.submit can skip an
    unmanaged pane without opening runs.db. Best effort and idempotent: runs.db stays the authority, and a failed
    write is repaired by the next Stop watcher registration."""
    try:
        hooks.proc_index_add(paths.primary_checkout(Path(run["git_common_dir"])), key, run["id"])
    except (OSError, TypeError):
        pass


def _native_hook_installed() -> bool:
    """Do not promise a wake the Claude Code host has not been configured to run."""
    from office import install
    status = install.integration_status("claude")
    return any(i["id"] == "turn.stop" and i["state"] == "current"
               for i in status.get("items", []))


def _newest_event(con, run_id: str) -> int:
    """Read before a baseline signature is derived: an event that lands meanwhile then still becomes a receipt."""
    return con.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE run_id=?", (run_id,)).fetchone()[0]


def _attach_native(con, run: dict) -> str:
    """Register this already-bound Claude root, never an arbitrary shell or worker."""
    from office.state import Refused
    key = _native_proc_key()
    if not key:
        raise Refused("wake-no-pane", "no verified Claude process for the native Stop wake path",
                      next_step="office wait")
    if not _native_hook_installed():
        raise Refused("wake-hook-missing", "Claude Stop/asyncRewake hook is not installed",
                      next_step="office install --only claude --item turn.stop, then office resume")
    with _native_proc_lock(key), _delivery_lock(run["id"]):
        seen = _newest_event(con, run["id"])
        baseline = _authoritative_action_signature(con, run)
        with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
            if not con.execute("SELECT 1 FROM session_bindings WHERE run_id=? AND harness='proc' "
                               "AND session_id=? AND ended_at IS NULL", (run["id"], key)).fetchone():
                raise Refused("wake-unbound", "this Claude process is not bound to the run as its orchestrator")
            if discovery.executor_session_dispatch(con, [("proc", key)]):
                raise Refused("wake-worker", "an executor cannot attach root wake")
            con.execute("INSERT INTO root_wake_bindings(run_id, harness, session_id, pane_id, agent_name, enabled, "
                        "generation, registered_at, last_event_seq, last_action_signature) VALUES(?, 'proc', ?, '', '', 1, 1, ?, ?, ?) "
                        "ON CONFLICT(run_id) DO UPDATE SET harness='proc', session_id=excluded.session_id, "
                        "pane_id='', agent_name='', enabled=1, generation=root_wake_bindings.generation+1, "
                        "registered_at=excluded.registered_at, supervisor_pid=NULL, "
                        "last_action_signature=excluded.last_action_signature",
                        (run["id"], key, now_iso(), seen, baseline))
            # Re-arm receipts that were not confirmed by a previous transport;
            # a claimed prompt remains ambiguous and is not replayed.
            con.execute("UPDATE root_wake_intents SET state='pending', token=NULL, lease_until=NULL, "
                        "not_before=NULL WHERE run_id=? AND state='awaiting_attachment'",
                        (run["id"],))
            con.execute("UPDATE root_wake_intents SET state='awaiting_attachment', token=NULL, "
                        "lease_until=NULL, last_error='root binding replaced; inspect original session' "
                        "WHERE run_id=? AND state='claimed'", (run["id"],))
    _index_proc(run, key)
    return "auto-wake enabled for Claude native Stop/asyncRewake (starts when this root turn ends)"


def arm_on_resume(con, run: dict, *, explicit: bool = False) -> str:
    """Default wake for `office resume`. Never refuses: a root that cannot be verified resumes unarmed.
    `explicit` is `--auto-wake`, the only way to re-arm after `--wake-off`."""
    from office.state import Refused
    if _off_marker(run["id"]).exists() and not explicit:
        return "root auto-wake is off (--wake-off); office resume --auto-wake re-arms it"
    try:
        text = attach(con, run)
    except Refused as exc:
        return f"root auto-wake not armed: {exc.message}"
    _off_marker(run["id"]).unlink(missing_ok=True)
    ensure(run)
    return text


def attach(con, run: dict, *, off: bool = False) -> str:
    """Explicit orchestrator opt-in only; fail closed if the pane is ambiguous."""
    from office.state import Refused
    if os.environ.get("OFFICE_DISPATCH_ID"):
        raise Refused("wake-worker", "an executor cannot attach the root wake supervisor")
    pane = os.environ.get("HERDR_PANE_ID")
    if not off and not pane:
        return _attach_native(con, run)
    if off:
        _off_marker(run["id"]).touch()
        with _delivery_lock(run["id"]), db.transaction(con, run["id"]):
            con.execute("UPDATE root_wake_bindings SET enabled=0, generation=generation+1 WHERE run_id=?", (run["id"],))
        return "root auto-wake disabled (pending receipts preserved)"
    # Pane lock, then run lock, then reads: nothing that moves this pane or
    # delivers to it can interleave with verification and registration.
    with _pane_lock(pane), _delivery_lock(run["id"]):
        binding = con.execute("SELECT 1 FROM session_bindings WHERE run_id=? AND harness='herdr' AND session_id=? "
                              "AND ended_at IS NULL", (run["id"], pane)).fetchone()
        if not binding:
            raise Refused("wake-unbound", "this Herdr pane is not bound to the run as its orchestrator")
        verified = _agent_in_pane(pane)
        if verified is None:
            raise Refused("wake-unsupported", "Herdr did not verify exactly one named Claude agent in the bound root pane; "
                          "no autonomous prompt will be sent", next_step="office status; use office wait manually")
        name, _ = verified
        # Capture existing guidance as an initial baseline. A later event that leaves
        # the same human decision or unchanged next action is not a wake trigger.
        seen = _newest_event(con, run["id"])
        initial_action = _authoritative_action_signature(con, run)
        with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
            # The pane may have moved to another run since the check above.
            if not con.execute("SELECT 1 FROM session_bindings WHERE run_id=? AND harness='herdr' AND session_id=? "
                               "AND ended_at IS NULL", (run["id"], pane)).fetchone():
                raise Refused("wake-unbound", "this Herdr pane was rebound to another run before auto-wake registered")
            con.execute("INSERT INTO root_wake_bindings(run_id, harness, session_id, pane_id, agent_name, enabled, "
                        "generation, registered_at, last_event_seq, last_action_signature) VALUES(?,?,?,?,?,1,1,?,?,?) "
                        "ON CONFLICT(run_id) DO UPDATE SET harness=excluded.harness, session_id=excluded.session_id, "
                        "pane_id=excluded.pane_id, agent_name=excluded.agent_name, enabled=1, "
                        "generation=root_wake_bindings.generation+1, registered_at=excluded.registered_at, "
                        "last_event_seq=root_wake_bindings.last_event_seq, last_action_signature=NULL, "
                        "supervisor_pid=NULL", (run["id"], "herdr", pane, pane, name, now_iso(), seen, initial_action))
            # Explicit opt-in after inspecting the pane safely retries undelivered
            # receipts. An in-flight claim's outcome is *ambiguous* on rebind and
            # must remain stopped for a further operator inspection.
            con.execute("UPDATE root_wake_intents SET state='pending', token=NULL, lease_until=NULL, "
                        "not_before=NULL WHERE run_id=? AND state='awaiting_attachment'", (run["id"],))
            con.execute("UPDATE root_wake_intents SET state='awaiting_attachment', token=NULL, "
                        "lease_until=NULL, last_error='binding replaced during delivery; inspect pane' "
                        "WHERE run_id=? AND state='claimed'", (run["id"],))
        from office import supervisor
        supervisor.record_socket(run["id"])  # the root's own Herdr server: the supervisor serving it talks to that one
        return f"auto-wake enabled for the verified Claude agent {name} in pane {pane}"


def reconcile(con, run: dict) -> int:
    """Turn committed authoritative transitions into idempotent notification receipts."""
    from office import ctx_alert
    ctx_alert.notice(con, run)
    binding = _binding(con, run["id"])
    if not binding:
        return 0
    if state.is_terminal(state.get_run(con, run["id"])):
        with db.transaction(con, run["id"]):
            con.execute("UPDATE root_wake_intents SET state='retired' WHERE run_id=? "
                        "AND state IN ('pending','retry','claimed')", (run["id"],))
        return 0
    from office import routechange
    routechange.sweep_recovered(con, run)  # before the events read below, so a recovery is a receipt this pass
    rows = con.execute("SELECT seq, kind FROM events WHERE run_id=? AND seq>? ORDER BY seq",
                       (run["id"], binding["last_event_seq"])).fetchall()
    if not rows:
        return 0
    with db.transaction(con, run["id"]):
        # Re-read the generation while holding the writer lock: an old supervisor
        # cannot resurrect receipts for a binding that has since changed.
        live = _binding(con, run["id"])
        if not live or live["generation"] != binding["generation"]:
            return 0
        for row in rows:
            if row["kind"] in ACTIONABLE or row["kind"].endswith(".failed"):
                con.execute("INSERT INTO root_wake_intents(run_id, event_seq, kind, state, "
                            "created_at) VALUES(?,?,?,'pending',?) ON CONFLICT DO NOTHING",
                            (run["id"], row["seq"], row["kind"], now_iso()))
        con.execute("UPDATE root_wake_bindings SET last_event_seq=? WHERE run_id=? AND generation=?",
                    (rows[-1]["seq"], run["id"], binding["generation"]))
    return len(rows)


def _human_only(action: str) -> bool:
    """Guidance that involves the user, decided conservatively.

    Every Office command that records user authority takes `--quote`, and
    guidance that needs a person names "the user" (ask the user, still needs
    the user, only the user may, stays with the user, ...). A false positive
    costs one ask-the-user round trip; a false negative could let the root
    mint authority, so any user mention except user-visible behaviour counts."""
    low = action.lower().replace("user-visible", "")
    return ("--quote" in low or "authorization" in low or "intake_gap" in low
            or re.search(r"\buser", low) is not None)


def _actionable_now(con, run: dict, seqs: list[int]) -> tuple[str, str, bool] | None:
    """(signature, action, human-only) for the root right now, or None. See `_derive_action`."""
    found = _derive_action(con, run, seqs)
    return found and found[:3]


def _derive_action(con, run: dict, seqs: list[int]) -> tuple[str, str, bool, bool] | None:
    """Derive a fresh reason to notify from the *current* Office authority.

    Event names are a cheap candidate filter, not a permission to prompt. The
    actual next action comes from Office's canonical guide, except for a live,
    durable worker-stop signal or confirmed watchdog episode that Office may
    show as a blocker while other work is running. No pane/network reads here, but it
    runs git: never call it inside a transaction. The last value is True for a reason of
    its own (a stall, stop signal, context alert or reinstall), which is never coalesced.
    """
    from office import guide
    current = state.get_run(con, run["id"])
    if not current or state.is_terminal(current):
        return None
    keys = ",".join("?" for _ in seqs)
    candidates = con.execute(
        f"SELECT seq, kind, task_id, dispatch_id, summary, payload_json FROM events "
        f"WHERE run_id=? AND seq IN ({keys}) ORDER BY seq",
        (run["id"], *seqs)).fetchall()
    if not candidates:
        return None
    # Human-only guidance is derived first so every wake reason below carries
    # the stop-and-ask guard; a signal or stall never bypasses it.
    action = guide.next_action(con, current)
    human = _human_only(action)

    for e in reversed(candidates):
        if e["kind"] == "ctx.high":
            return (sha256_obj(("ctx.high", e["seq"], e["summary"])), e["summary"], human, True)
    for e in reversed(candidates):
        if e["kind"] in ("executor.context_cap", "executor.rotate_skipped"):
            return (sha256_obj((e["kind"], e["seq"], e["summary"])), e["summary"], human, True)
    for e in reversed(candidates):
        if e["kind"] == "office.reinstalled":
            return (sha256_obj(("office.reinstalled", e["seq"])),
                    f"office.reinstalled: {e['summary']}. Run `office --run {run['id']} context` first.", human, True)

    # A confirmed stall is only live while its fingerprint remains the latest
    # active watchdog state. Clearing the stall makes old event rows inert.
    stall = con.execute("SELECT fingerprint FROM root_wake_stall_state WHERE run_id=?",
                        (run["id"],)).fetchone()
    for e in reversed(candidates):
        if e["kind"] != "watchdog.stall" or not stall or not stall["fingerprint"]:
            continue
        payload = json.loads(e["payload_json"] or "{}")
        if payload.get("fingerprint") == stall["fingerprint"]:
            return (sha256_obj(("watchdog.stall", e["seq"], stall["fingerprint"])),
                    "A confirmed silent stall requires orchestrator attention", human, True)

    # Terminal preflight stops can carry their own durable signal even when
    # guide.next_action still says "exceptions only" for the worker.
    for e in reversed(candidates):
        if e["kind"] != "worker.signal" or not e["task_id"] or not e["dispatch_id"]:
            continue
        task = state.get_task(con, run["id"], e["task_id"])
        if (task and task["status"] not in state.TASK_TERMINAL
                and task.get("current_dispatch_id") == e["dispatch_id"]):
            payload = e["payload_json"] or ""
            return (sha256_obj(("worker.signal", e["task_id"], e["dispatch_id"], payload,
                                task["status"])),
                    f"Worker {e['task_id']} reported an unresolved stop or decision", human, True)

    # The same action-signature mechanism that protects office wait is derived
    # from phase, task/revision status, frozen requirements/plan and next action.
    sig = _authoritative_action_signature(con, current)
    if sig is None:
        return None
    return sig, action, human, False


def _coalesce_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("OFFICE_WAKE_COALESCE_SECONDS", COALESCE_SECONDS)))
    except ValueError:
        return COALESCE_SECONDS


def _unobserved_delivery(con, run_id: str, now: str) -> bool:
    """True while a wake delivered inside the coalesce window has not been observed by the root."""
    cutoff = (parse_iso(now) - timedelta(seconds=_coalesce_seconds())).isoformat()
    return con.execute("SELECT 1 FROM root_wake_intents WHERE run_id=? AND state='delivered' "
                       "AND delivered_at>? LIMIT 1", (run_id, cutoff)).fetchone() is not None


def _busy_hold_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("OFFICE_WAKE_BUSY_HOLD_SECONDS", BUSY_HOLD_SECONDS)))
    except ValueError:
        return BUSY_HOLD_SECONDS


def _hold_busy(con, run_id: str, seqs: list[int], token: str) -> str:
    """The root is working: hold the claimed batch for idle, for a bounded time (#1563).

    Past the bound the batch collapses to its newest intent, which stays queued for the next idle root and is
    marked stalled so `office status` can say why nothing arrived. Older intents are settled, never delivered."""
    keys = ",".join("?" for _ in seqs)
    oldest = con.execute(f"SELECT MIN(created_at) FROM root_wake_intents WHERE run_id=? AND event_seq IN ({keys})",
                         (run_id, *seqs)).fetchone()[0]
    age = (parse_iso(now_iso()) - parse_iso(oldest)).total_seconds() if oldest else 0.0
    bound = _busy_hold_seconds()
    if age <= bound:
        _finish(con, run_id, seqs, token, "defer", BUSY_HOLD_REASON)
        return "busy"
    newest = max(seqs)
    older = [s for s in seqs if s != newest]
    with db.transaction(con, run_id):
        con.executemany("UPDATE root_wake_intents SET state='settled', token=NULL, lease_until=NULL, last_error=? "
                        "WHERE run_id=? AND event_seq=? AND token=?",
                        [(f"coalesced into newest intent {newest} after the busy hold", run_id, s, token) for s in older])
        # The survivor inherits the hold's start, so the next poll keeps measuring from it and the stall persists.
        con.execute("UPDATE root_wake_intents SET created_at=? WHERE run_id=? AND event_seq=? AND token=?",
                    (oldest, run_id, newest, token))
    _finish(con, run_id, [newest], token, "defer", f"{BUSY_STALL_REASON} {int(age)}s (hold {int(bound)}s)")
    return "busy"


# Ticks that may find the run changed while they computed before an actionable batch is claimed anyway (#1698).
CLAIM_MISSES = 3
_claim_misses: dict[str, int] = {}


def _due_intents(con, run_id: str, now: str) -> list[int]:
    return [r[0] for r in con.execute(
        "SELECT event_seq FROM root_wake_intents WHERE run_id=? AND state IN ('pending','retry') "
        "AND (not_before IS NULL OR not_before<=?) ORDER BY event_seq LIMIT 100", (run_id, now)).fetchall()]


def _claim_basis(con, run_id: str) -> str:
    """What the next action is derived from, read with SQL alone so it can be compared again under the write lock.
    The newest event seq is part of it: a transition that writes an event always changes it."""
    from office import guide
    stall = con.execute("SELECT fingerprint FROM root_wake_stall_state WHERE run_id=?", (run_id,)).fetchone()
    newest = con.execute("SELECT MAX(seq) FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
    return sha256_obj((guide._snapshot(con, {"id": run_id}), _review_records(con, run_id), stall and stall[0], newest))


def _held_back(con, run_id: str, now: str, urgent: bool) -> bool:
    """The batch waits: an earlier wake is still unobserved, or another claim is in flight."""
    # Coalesce: the actionable receipts stay pending (not settled) and go out as one wake when the root
    # observes the earlier one or the window ends. Settling already dropped non-actionable ones.
    # A confirmed stall, worker stop signal, context alert or reinstall is its own state, never the same
    # guidance again, so it is never held.
    if not urgent and _unobserved_delivery(con, run_id, now):
        return True
    # One claimed batch per run. One other supervisor cannot deliver a competing prompt.
    return con.execute("SELECT 1 FROM root_wake_intents WHERE run_id=? AND state='claimed' "
                       "AND lease_until>? LIMIT 1", (run_id, now)).fetchone() is not None


def _claim(con, run: dict) -> tuple[dict, list[int], str, str, str, bool] | None:
    """Claim the due intents as one batch, or settle them when they carry nothing new.

    The next action is slow to derive (it reads git), so it is computed with no transaction open. The transaction
    then proves nothing it was derived from has changed, and only writes. A tick that lost that race writes nothing
    and the next one tries again; after CLAIM_MISSES of them an actionable batch is claimed regardless, because
    the caller derives the action once more right before it delivers. A batch is never settled on a stale answer."""
    rid = run["id"]
    binding = _binding(con, rid)
    if not binding or state.is_terminal(state.get_run(con, rid)):
        return None
    now = now_iso()
    seqs = _due_intents(con, rid, now)
    if not seqs:
        return None
    basis = _claim_basis(con, rid)
    found = _derive_action(con, run, seqs)
    settle = found is None or found[0] == binding["last_action_signature"]
    urgent = found is not None and found[3]
    if not settle and _held_back(con, rid, now, urgent):
        return None
    with db.transaction(con, rid):
        live, now = _binding(con, rid), now_iso()
        if (not live or live["generation"] != binding["generation"]
                or live["last_action_signature"] != binding["last_action_signature"]
                or state.is_terminal(state.get_run(con, rid))
                or not set(seqs) <= set(_due_intents(con, rid, now))):
            return None
        if _claim_basis(con, rid) != basis:
            _claim_misses[rid] = _claim_misses.get(rid, 0) + 1
            if settle or _claim_misses[rid] <= CLAIM_MISSES:
                return None
        _claim_misses.pop(rid, None)
        if settle:
            # Events may settle before their delayed notification, or be
            # duplicates of guidance the root has already received. Preserve
            # receipts for audit, but do not spend a redundant model turn.
            con.executemany(
                "UPDATE root_wake_intents SET state='settled', last_error=? "
                "WHERE run_id=? AND event_seq=? AND state IN ('pending','retry')",
                [("no new authoritative next action", rid, seq) for seq in seqs])
            return None
        if _held_back(con, rid, now, urgent):
            return None
        token = uuid.uuid4().hex
        con.executemany("UPDATE root_wake_intents SET state='claimed', token=?, "
                        "lease_until=?, attempts=attempts+1 WHERE run_id=? AND event_seq=?",
                        [(token, (parse_iso(now) + timedelta(seconds=30)).isoformat(), rid, seq) for seq in seqs])
    return binding, seqs, token, *found[:3]


def _finish(con, run_id: str, seqs: list[int], token: str, state_name: str, error: str = "",
            *, signature: str | None = None, generation: int | None = None) -> None:
    with db.transaction(con, run_id):
        if state_name == "delivered":
            # The root may already have read `office context` while Herdr was
            # still confirming the landing; keep that stronger `observed` receipt.
            con.executemany("UPDATE root_wake_intents SET state=CASE WHEN state IN "
                            "('observed','root_activity_observed') THEN state ELSE 'delivered' END, delivered_at=?, token=NULL, "
                            "lease_until=NULL, last_error=NULL WHERE run_id=? AND event_seq=? AND token=?",
                            [(now_iso(), run_id, seq, token) for seq in seqs])
            if signature is not None and generation is not None:
                con.execute("UPDATE root_wake_bindings SET last_action_signature=? "
                            "WHERE run_id=? AND enabled=1 AND generation=?",
                            (signature, run_id, generation))
        else:
            # A root that already observed fresh state outranks any transport
            # outcome; only release the claim on those receipts.
            con.executemany("UPDATE root_wake_intents SET token=NULL, lease_until=NULL "
                            "WHERE run_id=? AND event_seq=? AND token=? "
                            "AND state IN ('observed','root_activity_observed')",
                            [(run_id, seq, token) for seq in seqs])
            for seq in seqs:
                row = con.execute("SELECT attempts FROM root_wake_intents WHERE run_id=? AND event_seq=? "
                                  "AND token=?", (run_id, seq, token)).fetchone()
                if not row:
                    continue
                attempts = row[0]
                retry = state_name == "retry" and attempts < MAX_ATTEMPTS
                defer = state_name == "defer"
                until = (parse_iso(now_iso()) + timedelta(seconds=1 if defer else min(2 ** attempts, 16))).isoformat() if (retry or defer) else None
                con.execute("UPDATE root_wake_intents SET state=?, token=NULL, lease_until=NULL, "
                            "last_error=?, not_before=?, attempts=? WHERE run_id=? AND event_seq=? AND token=?",
                            ("retry" if retry or defer else state_name if state_name != "retry" else "awaiting_attachment",
                             error[:300], until, attempts - 1 if defer else attempts, run_id, seq, token))


def _wake_message(run: dict, seqs: list[int], action: str, human: bool, change: str = "new lifecycle transitions") -> str:
    """The same authority-guarded continuation for both verified transports. #1029 (Rico, 2026-11-02): one
    line naming what changed and the authorized next action; the standing rules (follow only that action, a
    submit is not success, a wake may be a duplicate) live in the orchestrator skill, read once."""
    guard = (" HUMAN DECISION REQUIRED: ask the user and stop. No authorization, "
             "waiver, approval, or merge may be inferred." if human else "")
    appendix = action.startswith(("ctx-high:", "office.reinstalled:"))
    msg = wake_line(run["id"], change, "office context" if appendix else action, through=max(seqs)) + guard
    if appendix:
        msg += "\n\n" + action
    return msg


def poll(con, run: dict) -> str:
    """One non-model supervisor tick; no authority or work dispatch happens here."""
    from office import dispatch
    reconcile(con, run)
    batch = _claim(con, run)
    if batch is None:
        return "no-action"
    binding, seqs, token, _, _, _ = batch
    if binding["harness"] != "herdr":
        _finish(con, run["id"], seqs, token, "defer", "not a Herdr root binding")
        return "unsupported"
    try:
        # Revalidate current run, root ownership and registered pane immediately
        # before touching Herdr, never trust a stale session id or an output pane.
        live = _binding(con, run["id"])
        if (not live or live["generation"] != binding["generation"] or
                live["pane_id"] != binding["pane_id"] or
                not con.execute("SELECT 1 FROM session_bindings WHERE run_id=? AND harness='herdr' "
                                "AND session_id=? AND ended_at IS NULL", (run["id"], binding["pane_id"])).fetchone() or
                state.is_terminal(state.get_run(con, run["id"]))):
            _finish(con, run["id"], seqs, token, "awaiting_attachment", "root binding changed or ended")
            return "detached"
        verified = _agent_in_pane(binding["pane_id"])
        if verified is None or verified[0] != binding["agent_name"]:
            _finish(con, run["id"], seqs, token, "awaiting_attachment", "root agent unavailable or mismatched")
            return "detached"
        if verified[1] not in (*IDLE_STATES, "working") and _clear_account_dialog(run, binding["pane_id"]):
            # The account-switch dialog held the root (#1483); answered, so read its state again.
            verified = _agent_in_pane(binding["pane_id"])
            if verified is None or verified[0] != binding["agent_name"]:
                _finish(con, run["id"], seqs, token, "awaiting_attachment", "root agent unavailable or mismatched")
                return "detached"
        if verified[1] not in IDLE_STATES:
            if verified[1] == "working":
                return _hold_busy(con, run["id"], seqs, token)
            _finish(con, run["id"], seqs, token, "awaiting_attachment", "root state not safely idle")
            return "unsupported"
        # The worker/reviewer may have finished, been accepted or been
        # superseded while Herdr was reporting idle. Re-evaluate Office's
        # authoritative action *immediately* before the external prompt.
        # Fence the final check and the prompt against --wake-off and rebinds.
        with _pane_lock(binding["pane_id"]), _delivery_lock(run["id"]):
            # The root may have started a turn since the idle check above.
            again = _agent_in_pane(binding["pane_id"])
            if again is None or again[0] != binding["agent_name"]:
                _finish(con, run["id"], seqs, token, "awaiting_attachment", "root agent unavailable or mismatched")
                return "detached"
            if again[1] not in IDLE_STATES:
                return _hold_busy(con, run["id"], seqs, token)
            current = _actionable_now(con, run, seqs)
            live = _binding(con, run["id"])
            if (not live or live["generation"] != binding["generation"] or
                    live["pane_id"] != binding["pane_id"] or
                    not con.execute("SELECT 1 FROM session_bindings WHERE run_id=? AND harness='herdr' "
                                    "AND session_id=? AND ended_at IS NULL",
                                    (run["id"], binding["pane_id"])).fetchone()):
                _finish(con, run["id"], seqs, token, "awaiting_attachment",
                        "root detached or rebound during actionability check")
                return "detached"
            if current is None or current[0] == live["last_action_signature"]:
                _finish(con, run["id"], seqs, token, "settled", "transition was settled before delivery")
                return "no-action"
            signature, action, human = current
            msg = _wake_message(run, seqs, action, human, _what_changed(con, run["id"], seqs))
            # Herdr prompt landed != root observation. The next `office context`
            # advances the distinct observed cursor; no repeated model keepalives.
            # An open account-switch dialog is answered first, and a wake line it swallowed is sent once more (#1483).
            with dispatch.account_audit(_on_account(run, binding["pane_id"])):
                landed = dispatch.submit_prompt(binding["agent_name"], msg, pane=binding["pane_id"])
            if landed == "landed":
                _finish(con, run["id"], seqs, token, "delivered",
                        signature=signature, generation=binding["generation"])
                return "delivered"
            _finish(con, run["id"], seqs, token, "awaiting_attachment",
                    f"prompt receipt {landed or 'unknown'}; cannot prove delivery; inspect pane before manual recovery")
            return "unknown"
    except Exception as exc:
        # A transport exception can happen *after* Herdr took the prompt. Never
        # issue a second unverified model turn; require explicit inspection.
        _finish(con, run["id"], seqs, token, "awaiting_attachment",
                f"ambiguous prompt transport {type(exc).__name__}: {exc}; inspect pane")
        return "unknown"


WAKE_CHANGE_MAX = 100
WAKE_NEXT_MAX = 160


def _one_line(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _what_changed(con, run_id: str, seqs: list[int]) -> str:
    """The newest triggering event's summary, the transition the root has not seen yet."""
    keys = ",".join("?" for _ in seqs)
    row = con.execute(f"SELECT summary FROM events WHERE run_id=? AND seq IN ({keys}) ORDER BY seq DESC LIMIT 1",
                      (run_id, *seqs)).fetchone() if seqs else None
    return (row[0] if row else None) or "new lifecycle transitions"


def wake_line(run_id: str, change: str, action: str, *, through: int | None = None) -> str:
    """`Run 67dcc801 (through event 812): T4 submitted; next: review L-egress. Run office --run <id> context.`
    The event id is the coalescing contract (#988: one wake carries the latest event); the command names the
    full run id so it never resolves to another run."""
    nxt = _one_line(str(action or "office context").removeprefix("next:").strip(), WAKE_NEXT_MAX).rstrip(".")
    seen = f" (through event {through})" if through is not None else ""
    return (f"Run {run_id[:8]}{seen}: {_one_line(change, WAKE_CHANGE_MAX).rstrip('.')}; next: {nxt}. "
            f"Run `office --run {run_id} context`.")


def observe(con, run: dict) -> None:
    """A bound root actually called office context; transport alone is not this proof."""
    if os.environ.get("OFFICE_DISPATCH_ID"):
        return
    binding = _binding(con, run["id"])
    if not binding or (binding["harness"], binding["session_id"]) not in discovery.session_keys():
        return
    with db.transaction(con, run["id"]):
        # `claimed` too: Herdr's landing confirmation takes seconds, and a root
        # that is already reading context must not lose its observation receipt.
        con.execute("UPDATE root_wake_intents SET state='observed', observed_at=? WHERE run_id=? "
                    "AND state IN ('delivered','claimed')", (now_iso(), run["id"]))


def record_root_activity(con, run: dict, *, before: int, command: str) -> None:
    """Record root activity, NOT completion of any particular wake intent.

    A state-changing authorized root command is evidence that the root resumed,
    but unrelated commands cannot prove the event's requested work is done.
    The authoritative task/gate state remains the only completion evidence.
    """
    binding = _binding(con, run["id"])
    if not binding or os.environ.get("OFFICE_DISPATCH_ID") or (binding["harness"], binding["session_id"]) not in discovery.session_keys():
        return
    latest = con.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE run_id=?", (run["id"],)).fetchone()[0]
    if latest <= before:
        return
    with db.transaction(con, run["id"]):
        con.execute("UPDATE root_wake_intents SET state='root_activity_observed', "
                    "root_activity_at=?, root_activity_command=?, root_activity_event_seq=? "
                    "WHERE run_id=? AND state='observed'",
                    (now_iso(), command, latest, run["id"]))


def metrics(con, run: dict) -> dict:
    """Inspectable durable delivery/observation/continuation receipts in runs.db."""
    binding = _binding(con, run["id"])
    if not binding:
        return {"enabled": False}
    row = con.execute("SELECT i.event_seq, i.kind, e.created_at AS event_at, i.delivered_at, "
                      "i.observed_at, i.acted_at, i.root_activity_at, i.root_activity_command, "
                      "i.root_activity_event_seq, i.last_error "
                      "FROM root_wake_intents i JOIN events e ON e.run_id=i.run_id AND e.seq=i.event_seq "
                      "WHERE i.run_id=? AND i.delivered_at IS NOT NULL ORDER BY i.delivered_at DESC NULLS LAST LIMIT 1",
                      (run["id"],)).fetchone()
    last = dict(row) if row else None
    delay = int((parse_iso(last["delivered_at"]) - parse_iso(last["event_at"])).total_seconds() * 1000) if last else None
    return {"enabled": True, "harness": binding["harness"],
            "transport": "claude-asyncRewake" if binding["harness"] == "proc" else "herdr",
            "listener_active": (bool(binding["supervisor_pid"]) and pid_alive(binding["supervisor_pid"]))
            if binding["harness"] == "proc" else _unserved(run, binding) is None,
            "pane": binding["pane_id"],
            "generation": binding["generation"], "last_event_seq": binding["last_event_seq"],
            "last_delivery": last, "last_delivery_ms": delay}


def _unarmed_line(con, run: dict) -> str:
    if _off_marker(run["id"]).exists():
        return "wake: off (--wake-off); office resume --auto-wake re-arms it"
    if not os.environ.get("HERDR_PANE_ID"):
        if _native_proc_key() and not _native_hook_installed():
            return "wake: unavailable (Claude Stop/asyncRewake hook missing); office install --only claude --item turn.stop"
        return "wake: unavailable (not inside a Herdr pane); use office wait"
    return "wake: unavailable (this pane is not a verified bound Claude root); office resume from it arms wake"


def lines(con, run: dict) -> list[str]:
    """The wake state line `office status` prints for every non-terminal run."""
    if state.is_terminal(run):
        return []
    binding = _binding(con, run["id"])
    if not binding:
        return [_unarmed_line(con, run)]
    counts = dict(con.execute("SELECT state, COUNT(*) FROM root_wake_intents WHERE run_id=? "
                              "GROUP BY state", (run["id"],)).fetchall())
    waiting = counts.get("pending", 0) + counts.get("retry", 0) + counts.get("claimed", 0)
    failed = counts.get("awaiting_attachment", 0)
    delivered = counts.get("delivered", 0)
    if not _session_live(con, binding):
        where = (f"Claude agent {binding['agent_name']} in Herdr pane {binding['pane_id']}"
                 if binding["harness"] != "proc" else "the native Claude session")
        return [f"wake: detached ({where} is no longer bound to this run); awaiting attachment {failed}; "
                "office resume from this run's orchestrator re-arms wake; until then use office wait"]
    if binding["harness"] == "proc":
        pid = binding["supervisor_pid"]
        phase = "listener active" if pid and pid_alive(pid) else "arms on next Claude Stop"
        text = (f"wake: armed (Claude native Stop/asyncRewake; {phase}); "
                f"queued {waiting}, delivered/unobserved {delivered}, awaiting attachment {failed}")
    elif reason := _unserved(run, binding):
        text = (f"wake: not served ({reason}); queued {waiting}, delivered/unobserved {delivered}, "
                f"awaiting attachment {failed}; nothing is lost; use office wait until office status shows wake: armed")
    else:
        text = (f"wake: armed (Claude agent {binding['agent_name']} in Herdr pane {binding['pane_id']}); "
                f"queued {waiting}, delivered/unobserved {delivered}, awaiting attachment {failed}")
    if failed:
        text += ("; next: inspect native Claude session before office resume --auto-wake"
                 if binding["harness"] == "proc" else "; next: inspect pane before office resume")
    stalled = con.execute("SELECT last_error FROM root_wake_intents WHERE run_id=? AND state='retry' "
                          "AND last_error LIKE ? ORDER BY event_seq DESC LIMIT 1",
                          (run["id"], BUSY_STALL_REASON + "%")).fetchone()
    if stalled:
        text += f"; stalled: {stalled[0]}; delivers when the root is idle"
    last_ms = metrics(con, run).get("last_delivery_ms")
    if last_ms is not None:
        text += f"; last completion wake {last_ms}ms"
    return [text]


def watchdog_tick(con, run: dict) -> str:
    """Slow, separate no-model stall pass, persistently deduped by episode.

    The root's fast completion path never reads the agent pane or worktree for
    stalls. A new *confirmed* stalled state emits one ordinary Office event.
    This event only wakes the attached root; it never changes a gate or dispatch.
    """
    if not _binding(con, run["id"]) or state.is_terminal(state.get_run(con, run["id"])):
        return "inactive"
    _warm_version()
    from office import guide, questions, watchdog
    episodes = watchdog.review_episodes(con, run, probe=True)
    if any(not watchdog._recorded(con, run, ep) for ep in episodes):
        with db.transaction(con, run["id"]):
            watchdog.record_review_episodes(con, run, episodes)
    _, _, acts = questions.scan(con, run)
    stalls = guide.stalls(con, run, acts=acts, episodes=episodes)
    stable = tuple(sorted(re.sub(r"\b\d+s\b", "Xs", s) for s in stalls))
    signature = sha256_obj(stable) if stalls else None

    def unchanged() -> bool:
        row = con.execute("SELECT fingerprint FROM root_wake_stall_state WHERE run_id=?", (run["id"],)).fetchone()
        return signature == (row[0] if row else None)
    if unchanged():  # most ticks: no write lock (#1699)
        return "unchanged"
    with db.transaction(con, run["id"]):
        if unchanged():
            return "unchanged"
        con.execute("INSERT INTO root_wake_stall_state(run_id, fingerprint, last_alert_at) VALUES(?,?,?) "
                    "ON CONFLICT(run_id) DO UPDATE SET fingerprint=excluded.fingerprint, "
                    "last_alert_at=excluded.last_alert_at", (run["id"], signature, now_iso() if signature else None))
        if signature:
            state.emit(con, run, "watchdog.stall", f"silent-stall watchdog detected {len(stalls)} blocker(s): "
                       + "; ".join(stalls)[:260], payload={"fingerprint": signature, "count": len(stalls)},
                       audience="orchestrator")
            return "alerted"
    return "cleared"


def _watchdog_loop(run_id: str) -> None:
    """Dedicated slower thread with its own DB connection; cannot hold the wake poll."""
    while True:
        con = None
        try:
            con = db.connect()
            run = state.get_run(con, run_id)
            if not run or state.is_terminal(run) or not _binding(con, run_id):
                return
            watchdog_tick(con, run)  # no recovery here: a healthy watchdog does not show the supervisor is healthy (#920)
        except Exception as exc:
            if isinstance(exc, (ImportError, OSError)):
                _tick_failed(run_id, exc)
            # Monitoring failures never mean a worker is stalled. Keep normal
            # completion notification healthy and retry on the next slow tick.
            print(f"root wake watchdog probe unavailable: {type(exc).__name__}", file=sys.stderr)
        finally:
            if con is not None:
                con.close()
        time.sleep(WATCHDOG_POLL_SECONDS)


_WATCHDOGS: dict[str, threading.Thread] = {}
_WATCHDOGS_LOCK = threading.Lock()


def _start_watchdog(run_id: str) -> None:
    """Start the run's stall watchdog unless one already runs in this process: the shared supervisor (#1460) may serve
    a run again after its loop ended, while the old watchdog thread still sleeps."""
    with _WATCHDOGS_LOCK:
        current = _WATCHDOGS.get(run_id)
        if current is not None and current.is_alive():
            return
        _WATCHDOGS[run_id] = thread = threading.Thread(target=_watchdog_loop, args=(run_id,), daemon=True,
                                                       name=f"office-stall-{run_id[:8]}")
        thread.start()


def ensure(run: dict) -> None:
    """Make sure the shared supervisor (office.supervisor) serves this armed run, starting it after a crash or when
    none runs. One process serves every armed run (#1460); the binding records its pid."""
    from office import supervisor
    con = db.connect()
    try:
        binding = _binding(con, run["id"])
        if not binding or state.is_terminal(state.get_run(con, run["id"])):
            return
        if binding["harness"] == "proc":
            return  # the native Claude Stop hook is itself the async watcher
        # A run armed before #1460 has no record: the caller's Herdr server, as the per-run process inherited it.
        pid = supervisor.ensure_running(supervisor.record_socket(run["id"], replace=False))
        # One that cannot serve this run is not recorded as serving it; after an upgrade it leaves by itself (#1786).
        if pid and pid != binding["supervisor_pid"] and not supervisor.unserved(run):
            with db.transaction(con, run["id"]):
                con.execute("UPDATE root_wake_bindings SET supervisor_pid=? WHERE run_id=? AND generation=?",
                            (pid, run["id"], binding["generation"]))
    finally:
        con.close()


def _supervise_tick(run_id: str) -> bool:
    """One supervisor pass on its own connection. False when the run no longer needs a supervisor."""
    con = db.connect()
    try:
        run = state.get_run(con, run_id)
        if not run or state.is_terminal(run) or not _binding(con, run_id):
            return False
        _warm_version()
        try:  # writes a hook deferred under lock contention; a still-busy lock only postpones them
            apply_pending(con, run_id, deadline=time.monotonic() + PENDING_WAIT_SECONDS)
        except (LockTimeout, sqlite3.OperationalError):
            pass
        # A lost process might have delivered the prompt right before its
        # crash; NEVER automatically replay the ambiguous model turn.
        _expire_claims(con, run_id)
        poll(con, run)
        _recover_reinstall(con, run)
        from office import board_card
        board_card.sweep(con, run)  # the run's board card, if it has one
        return True
    finally:
        con.close()


def _expire_claims(con, run_id: str) -> None:
    expired = "run_id=? AND state='claimed' AND lease_until<=?"
    args = (run_id, now_iso())
    if con.execute(f"SELECT 1 FROM root_wake_intents WHERE {expired} LIMIT 1", args).fetchone() is None:
        return  # every tick asks; only a lost claim needs the write lock (#1699)
    with db.transaction(con, run_id):
        con.execute("UPDATE root_wake_intents SET state='awaiting_attachment', token=NULL, lease_until=NULL, "
                    f"last_error='claim lease expired; inspect pane before re-attach' WHERE {expired}", args)


def supervise(run_id: str, *, once: bool = False, stop: threading.Event | None = None) -> int:
    """Short, single-owner DB watcher. No model polling or fabricated prompts. `stop` ends it between ticks."""
    run_dir = paths.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    lock = (run_dir / "root-wake.lock").open("a+")
    try:
        try:
            portable.lock_exclusive(lock, blocking=False)
        except BlockingIOError:
            return 0
        # Pane/worktree stall probes can be slow or unavailable. Run them off
        # the 0.5s completion-wake critical path, with an independent cadence.
        _start_watchdog(run_id)
        failures = 0
        while not (stop and stop.is_set()):
            try:
                if not _supervise_tick(run_id):
                    return 0
                failures = 0
            except (ImportError, OSError) as exc:
                # The install is being replaced under this process (#833, #920): keep supervising, backing off.
                _tick_failed(run_id, exc)
                failures += 1
            if once:
                return 0
            if stop:
                stop.wait(_retry_delay(failures))
            else:
                time.sleep(_retry_delay(failures))
        return 0
    finally:
        lock.close()


# #940: non-Herdr Claude Code root continuation. Native asyncRewake is a
# *host-managed* idle callback, never a second model client or a shell injection.
# Its Stop hook is a single background process with a bounded lifetime; the
# same event intents, action signatures and receipts as Herdr remain authority.
NATIVE_WATCH_SECONDS = 86380  # below the configured 24h Claude hook timeout


def _native_valid(con, run: dict, key: str, session: str, generation: int) -> bool:
    binding = _binding(con, run["id"])
    return bool(binding and binding["harness"] == "proc"
                and binding["session_id"] == key and binding["agent_name"] == session
                and binding["generation"] == generation and not _off_marker(run["id"]).exists()
                and not state.is_terminal(state.get_run(con, run["id"]))
                and con.execute("SELECT 1 FROM session_bindings WHERE run_id=? AND harness='proc' "
                                "AND session_id=? AND ended_at IS NULL", (run["id"], key)).fetchone())


def _native_poll(con, run: dict, key: str, session: str, generation: int) -> str:
    """One safe native receipt. Only the *caller*'s exit 2 signals Claude Code."""
    reconcile(con, run)
    batch = _claim(con, run)
    if batch is None:
        return "no-action"
    _, seqs, token, _, _, _ = batch
    # The lock fences prompt.started, --wake-off and rebinding against the
    # final check, stderr write and durable receipt (exactly one wake intent).
    with _native_proc_lock(key), _delivery_lock(run["id"]):
        if not _native_valid(con, run, key, session, generation):
            _finish(con, run["id"], seqs, token, "defer", "root resumed or rebound before wake")
            return "detached"
        current = _actionable_now(con, run, seqs)
        live = _binding(con, run["id"])
        if current is None or current[0] == live["last_action_signature"]:
            _finish(con, run["id"], seqs, token, "settled", "transition settled before native wake")
            return "no-action"
        signature, action, human = current
        try:
            # Documented Claude Code asyncRewake contract: exit 2 and stderr
            # become a system reminder in the *existing idle* session.
            sys.stderr.write(_wake_message(run, seqs, action, human, _what_changed(con, run["id"], seqs)) + "\n")
            sys.stderr.flush()
        except OSError as exc:
            _finish(con, run["id"], seqs, token, "awaiting_attachment",
                    f"native hook output ambiguous: {type(exc).__name__}; inspect session")
            return "unknown"
        _finish(con, run["id"], seqs, token, "delivered", signature=signature,
                generation=generation)
        return "delivered"


# A hook that cannot get a lock inside its budget leaves a marker here instead of waiting: the next hook, Stop hook or
# supervisor tick of the same run applies it. Markers are not lifecycle authority; they only defer two idempotent writes
# (the prompt's invalidation of an idle Stop watcher, and an orchestrator cursor advance).
def _pending_dir() -> Path:
    return paths.state_home() / "root-wake-pending"


def _defer(kind: str, run_id: str, **fields) -> None:
    """Record one marker. One file per call, so concurrent hooks never overwrite each other."""
    directory = _pending_dir()
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{kind}.{run_id}.{uuid.uuid4().hex}"
    tmp = directory / f"{name}.tmp"
    tmp.write_text(json.dumps({"kind": kind, "run_id": run_id, **fields}), encoding="utf-8")
    os.replace(tmp, directory / f"{name}.json")


def defer_cursor(run_id: str, consumer: str, seq: int) -> None:
    """Record a cursor advance a hook could not write inside its budget (applied by `apply_pending`)."""
    _defer("cursor", run_id, consumer=consumer, seq=seq)


def _read_markers(run_id: str) -> list[tuple[Path, dict]]:
    out = []
    for path in sorted(_pending_dir().glob(f"*.{run_id}.*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            path.unlink(missing_ok=True)  # unreadable: a foreign or damaged file is not a pending write
            continue
        if isinstance(data, dict) and data.get("run_id") == run_id:
            out.append((path, data))
    return out


def _invalidate_native(con, run_id: str, key: str, session_id: str) -> None:
    """The prompt's effect on the idle Stop watcher: the binding gets a new generation and claimed receipts are
    re-armed. Caller holds the proc and delivery locks and a transaction."""
    binding = _binding(con, run_id)
    if binding and binding["harness"] == "proc" and binding["session_id"] == key \
            and binding["agent_name"] == session_id:
        con.execute("UPDATE root_wake_bindings SET generation=generation+1, "
                    "supervisor_pid=NULL WHERE run_id=? AND generation=?",
                    (run_id, binding["generation"]))
        con.execute("UPDATE root_wake_intents SET state='pending', token=NULL, "
                    "lease_until=NULL, not_before=NULL WHERE run_id=? AND state='claimed'",
                    (run_id,))


def apply_pending(con, run_id: str, *, deadline: float | None = None) -> int:
    """Apply the markers an earlier hook deferred for this run. Returns how many were applied.

    A marker is deleted only after its write committed, so a timeout (LockTimeout, or a locked runs.db on a
    connection opened with a lock budget) leaves it for the next caller. Both writes are safe to repeat."""
    markers = _read_markers(run_id)
    if not markers:
        return 0
    invalidations = [m for _, m in markers if m.get("kind") == "invalidate"]
    cursors = [m for _, m in markers if m.get("kind") == "cursor"]
    with contextlib.ExitStack() as stack:
        if invalidations:
            stack.enter_context(_native_proc_lock(invalidations[-1]["key"], deadline))
            stack.enter_context(_delivery_lock(run_id, deadline))
        stack.enter_context(db.transaction(con, run_id))
        for m in invalidations:
            _invalidate_native(con, run_id, m["key"], m["session_id"])
        for m in cursors:
            state.advance_cursor(con, run_id, m["consumer"], int(m["seq"]))
    for path, _ in markers:
        path.unlink(missing_ok=True)
    return len(markers)


def _apply_pending_quietly(run_id: str) -> None:
    """For the Stop watcher's loop: a busy database or lock only postpones the markers."""
    if not any(_pending_dir().glob(f"*.{run_id}.*.json")):
        return
    deadline = time.monotonic() + PENDING_WAIT_SECONDS
    con = db.connect(busy_timeout=PENDING_WAIT_SECONDS)
    try:
        apply_pending(con, run_id, deadline=deadline)
    except (LockTimeout, sqlite3.OperationalError):
        pass
    finally:
        con.close()


def native_prompt_started(payload: dict, *, deadline: float | None = None, primary: Path | None = None,
                          key: str | None = None) -> None:
    """An actual new user prompt invalidates the former idle Stop watcher.

    Prompt-submit already has a managed Claude hook; no turn is synthesized.
    Its immediate action cannot be mistaken for an idle agent to wake later.

    With a `deadline` (a time.monotonic() value; the prompt hook passes one) no lock is waited on past it: the
    invalidation is recorded as a pending marker instead and applied by the next hook, Stop hook or supervisor tick.

    With the checkout's `primary` (the prompt hook passes it) a process the proc index does not list returns before
    runs.db is opened, and an indexed process whose binding has ended is dropped from the index. The hook has already
    looked the process key up and passes it as `key`.
    """
    if os.environ.get("OFFICE_DISPATCH_ID") or not payload.get("session_id"):
        return
    key = key or _native_proc_key()
    if not key or (primary is not None and not hooks.proc_index_file(primary, key).exists()):
        return
    con = db.connect(busy_timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
    try:
        row = con.execute("SELECT run_id FROM session_bindings WHERE harness='proc' AND session_id=? "
                          "AND ended_at IS NULL", (key,)).fetchone()
        if not row:
            if primary is not None:
                hooks.proc_index_remove(primary, key)
            return
        run_id = row[0]
        try:
            apply_pending(con, run_id, deadline=deadline)
            with _native_proc_lock(key, deadline), _delivery_lock(run_id, deadline), db.transaction(con, run_id):
                _invalidate_native(con, run_id, key, payload["session_id"])
        except (LockTimeout, sqlite3.OperationalError):
            if deadline is None:
                raise
            _defer("invalidate", run_id, key=key, session_id=payload["session_id"])
    finally:
        con.close()


def native_stop_hook(payload: dict, *, timeout: float = NATIVE_WATCH_SECONDS,
                     poll_seconds: float = MIN_POLL) -> int:
    """Wait inside Claude's async Stop hook; exit 2 only for a verified event.

    An executor, a stray shell, a rebound root, and a different Claude session
    cannot select a run from this hook. A duplicate Stop hook exits quietly.
    """
    if os.environ.get("OFFICE_DISPATCH_ID"):
        return 0
    session = payload.get("session_id")
    key = _native_proc_key()
    if not isinstance(session, str) or not session or not key:
        return 0
    con = db.connect()
    try:
        row = con.execute("SELECT run_id FROM session_bindings WHERE harness='proc' AND session_id=? "
                          "AND ended_at IS NULL", (key,)).fetchone()
        if not row:
            return 0
        apply_pending(con, row[0])  # a prompt's deferred invalidation must land before this watcher registers
        run = state.get_run(con, row[0])
        if not run or state.is_terminal(run):
            return 0
        if discovery.executor_session_dispatch(con, [("proc", key)]) or discovery.task_worktree(
                con, Path(payload.get("cwd") or os.getcwd())):
            return 0
        binding = _binding(con, run["id"])
        if not binding or binding["harness"] != "proc" or binding["session_id"] != key or \
                (binding["agent_name"] and binding["agent_name"] != session):
            return 0
        from office import version
        if not version.serves(run["office_version"], version.current()):
            return 0
        # No second background watcher when Claude re-enters and triggers an
        # overlapping Stop. The wait is bounded so a previous hook can retire.
        lock_path = paths.run_dir(run["id"]) / "root-wake.native.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lock:
            for _ in range(20):
                try:
                    portable.lock_exclusive(lock, blocking=False)
                    break
                except BlockingIOError:
                    time.sleep(0.1)
            else:
                return 0
            try:
                with _native_proc_lock(key), _delivery_lock(run["id"]), db.transaction(con, run["id"]):
                    live = _binding(con, run["id"])
                    if not live or live["harness"] != "proc" or live["session_id"] != key or \
                            (live["agent_name"] and live["agent_name"] != session):
                        return 0
                    con.execute("UPDATE root_wake_bindings SET agent_name=?, supervisor_pid=? "
                                "WHERE run_id=? AND generation=?", (session, os.getpid(), run["id"], live["generation"]))
                    generation = live["generation"]
                _index_proc(run, key)  # also restores an entry a runtime without the index never wrote
                # The slow 3.15.0 stall/review watchdog is *reused*, not reimplemented.
                threading.Thread(target=_watchdog_loop, args=(run["id"],), daemon=True,
                                 name=f"office-native-stall-{run['id'][:8]}").start()
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    _apply_pending_quietly(run["id"])
                    if not _native_valid(con, run, key, session, generation):
                        return 0
                    outcome = _native_poll(con, run, key, session, generation)
                    if outcome == "delivered":
                        return 2
                    if outcome in ("detached", "unknown"):
                        return 0
                    time.sleep(poll_seconds)
                return 0
            finally:
                with db.transaction(con, run["id"]):
                    con.execute("UPDATE root_wake_bindings SET supervisor_pid=NULL WHERE run_id=? "
                                "AND harness='proc' AND session_id=? AND agent_name=? AND generation=? "
                                "AND supervisor_pid=?",
                                (run["id"], key, session, generation, os.getpid()))
                portable.unlock(lock)
    finally:
        con.close()
