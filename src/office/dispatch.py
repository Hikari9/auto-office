"""Strategy-owned dispatch with runtime-owned mechanics.

The orchestrator says which tasks run and whether in parallel. The runtime
routes each role, checks dependencies and scope ownership, takes a fenced lease,
creates the worktree, builds the packet (with the run-pinned office_version),
injects the environment, and launches through a durable outbox job.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import itertools
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import threading
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

try:
    import termios
except ImportError:  # not POSIX: a pane's terminal mode cannot be read
    termios = None

from office import (
    adapters, briefs, candidates, contract, cooldowns, db, executor_slates, frontdoor, hc, hermes_access, jobs, lane_repair, pane_labels, paths, planfile, planner_eligibility, planpath, portable, read_scope, review_submit, route_policy, route_probe, routing, scoring, state, storage_rules, task_sizing, version, worktree_setup,
)
from office import config as office_config
from office.result import Result
from office.state import Refused, Usage
from office.util import (DEAD, atomic_write_json, atomic_write_text, claim_signalable, cut_reason, dumps, now_iso, parse_iso,
                         pid_alive, pid_gone, pid_state,
                         process_is, process_start, sha256_obj, short, loads, with_next)

LEASE_TTL_SECONDS = 4 * 3600
# A harness session id lands in a resume argv: plain id characters only, never a leading dash.
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
# Only an agent carries this: the dispatch id it was launched for, which names every process it starts. Kept apart
# from OFFICE_DISPATCH_ID, which authority checks read, so no job, supervisor or other command a worker runs
# passes the tag on to a process that is not the worker's.
_WORKER_TAG = "OFFICE_WORKER_TAG"
# Launchers whose supervisor is a plain process Office tracks by pid: a detached process, its fallback, and an hc
# terminal (the supervisor records its own pid, so liveness is the same).
PROCESS_LAUNCHERS = ("process", "process-fallback", "hc")
IDENTITY_ENV = ("OFFICE_WORKER_TAG", "OFFICE_RUN_ID", "OFFICE_TASK_ID", "OFFICE_DISPATCH_ID", "OFFICE_ROLE", "OFFICE_STATE_DIR",
                "OFFICE_SESSION", "OFFICE_HARNESS", "OFFICE_VERSION", "OFFICE_FRONT_DOOR_HOPS")
PLANNER_TASK = "P1"

# Startup screens that can hold a harness before Herdr sees it ready. Office
# answers only a folder-trust dialog, only while the run's claude.auto_trust is on,
# and only for a directory it created for the run or passed that launch with
# --add-dir (`_trustable`, #1350); hook trust, imports and updates stay the user's (#399).
TRUST_SCREEN = "folder-trust 'Trust this folder'"
EXTERNAL_IMPORTS_SCREEN = "external CLAUDE.md imports dialog"
_STARTUP_SCREEN_MARKERS = (
    ("hooks need review", "Codex 'Hooks need review'"),
    ("trust this folder", TRUST_SCREEN),
    # Claude Code: "Quick safety check: Is this a project you created or one you trust?"
    ("quick safety check", TRUST_SCREEN),
    ("is this a project you created or one you trust", TRUST_SCREEN),
    ("allow external claude.md file imports", EXTERNAL_IMPORTS_SCREEN),
    ("update available", "'Update available' prompt"),
)
# Claude Code's account-switch dialog after a cswap (#1483). Office answers it by label (Copy, never Exit) on the
# user's standing order, whatever claude.auto_trust says; `account_dialog` recognises it.
ACCOUNT_SCREEN = "Claude account-switch dialog"
# Account-dialog answers in a row at one wait: the menu, then its confirm screen, with room for one redraw.
MAX_ACCOUNT_ANSWERS = 3


# A launch receipt must never turn adapter arguments or a prompt into a credential leak.
_LAUNCH_SECRET = re.compile(r"(?i)(?:api[_-]?key|access[_-]?key|private[_-]?key|password|passwd|secret|token(?!s)"
                            r"|credential|authorization|bearer|cookie|session[_-]?key|\bauth\b|\bpat\b|\bpass\b)")
# Flags whose value is a secret or a prompt even though the flag name does not say so.
_HIDE_VALUE_FLAGS = {"--auth", "--key", "--pat", "--pass", "-p", "--prompt"}
_ENV_FLAGS = {"-e", "--env", "--set-env"}
# Credential shapes caught wherever they appear, whatever the flag or key name says.
_SECRET_VALUE = re.compile(r"(?:sk-[A-Za-z0-9_-]{8,}|gh[opsur]_[A-Za-z0-9]{8,}|github_pat_\w{8,}|xox[abpr]-[\w-]{8,}"
                           r"|glpat-[\w-]{8,}|AKIA[0-9A-Z]{16}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+|AIza[\w-]{30,})")
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_REDACTED = "[REDACTED]"
# How long the supervisor waits for the executor monitor's final scan at exit: under stop_dispatch's 5 s wait, so a
# stop never records the end while that scan can still raise.
MONITOR_FINAL_SCAN_S = 3


def _redact_arg(arg: str) -> str:
    named = _LAUNCH_SECRET.search(arg)
    if named:
        # Keep everything before the secret's own separator; whatever follows it is the value.
        sep = re.search(r"[=:]", arg[named.end():])
        if sep is None:
            return _REDACTED
        cut = named.end() + sep.end()
        return arg[:cut] + (" " if arg[cut - 1] == ":" else "") + _REDACTED
    arg = _URL_USERINFO.sub(lambda m: m.group(1) + _REDACTED + "@", arg)
    return _SECRET_VALUE.sub(_REDACTED, arg)


def _redact_launch_argv(argv: list[str]) -> list[str]:
    """Redact an argv for evidence. A secret-named flag hides its next argument;
    `name=value` and `Header: value` keep the name and hide the value; an env
    flag's `NAME=value` keeps only the name."""
    safe: list[str] = []
    hide = None
    for arg in argv:
        if hide == "value":
            safe.append(_REDACTED)
        elif hide == "env":
            safe.append(arg.split("=", 1)[0] + "=" + _REDACTED if "=" in arg else _REDACTED)
        elif arg.startswith("-") and not re.search(r"[=:]", arg) and (arg in _HIDE_VALUE_FLAGS or _LAUNCH_SECRET.search(arg)):
            safe.append(arg)
            hide = "value"
            continue
        elif arg in _ENV_FLAGS:
            safe.append(arg)
            hide = "env"
            continue
        else:
            safe.append(_redact_arg(arg))
        hide = None
    return safe


def write_launch_spec(run: dict, dispatch_id: str, spec: dict) -> None:
    """launch.json is private to the user: it carries argv evidence and paths (#500)."""
    atomic_write_json(paths.run_dir(run["id"]) / "dispatches" / dispatch_id / "launch.json", spec, mode=0o600)


def _record_launch_form(run: dict, dispatch: dict, spec: dict, form: str, argv: list[str],
                        *, transport: str, **fields) -> None:
    """Persist the actual rendered launch form, never the prompt or secret arguments (#500)."""
    adapter = adapters.load_all().get(dispatch.get("adapter_id") or dispatch.get("harness") or "")
    route = dispatch.get("route") or {}
    cand = route.get("candidate") or {}
    spec.setdefault("rendered_launches", {})[form] = {
        "argv": _redact_launch_argv(argv),
        "prompt_transport": transport,
        "adapter_hash": adapters.adapter_hash(adapter) if adapter else None,
        "harness_version": cand.get("harness_version") or dispatch.get("harness_version"),
        **fields,
    }
    write_launch_spec(run, dispatch["id"], spec)


# ------------------------------------------------------------------ planner task

def create_planner_task(con, run: dict, *, contract_request: str | None = None, decision: dict | None = None,
                        fresh: bool = False) -> str:
    """Queue the dedicated planner. Caller holds the transaction.

    A planner queued after an earlier one ended resumes that session when it can (#1459, decided at launch by
    _planner_continuation); `fresh` (office amend --fresh) forces a new session instead."""
    now = now_iso()
    existing = state.get_task(con, run["id"], PLANNER_TASK)
    from office import gates
    live = gates.live_task_session(con, run["id"], PLANNER_TASK)
    if live:
        # A planner cannot be superseded while it is writing PLAN.md. The new
        # amendment is already durable in amendments. A queued planner picks it
        # up when its packet is built; a running one acknowledges only what its
        # packet carried, so the request waits for the next revision (#506).
        if contract_request:
            d = state.get_dispatch(con, live)
            if d and d.get("status") == "running":
                state.enqueue(con, run, "notify_worker",
                              {"dispatch_id": live, "task_id": PLANNER_TASK,
                               "text": f"CONTRACT AMENDMENT QUEUED: {contract_request}. "
                                       "It is not part of your brief; Office plans it in a follow-up "
                                       "revision after you submit. Finish the current revision as briefed."},
                              dedup_key=f"planner-amend:{live}:{contract_request.split(':', 1)[0]}",
                              max_attempts=1)
        if fresh:
            # The follow-up revision starts after this session ends; the request waits on it by dispatch id.
            state.emit(con, run, PLANNER_FRESH_REQUESTED, f"{PLANNER_TASK} next revision starts a fresh session "
                       f"after {live} ends (office amend --fresh)", task_id=PLANNER_TASK, dispatch_id=live)
        return live
    if run.get("plan_version"):
        # #1438: a revision follows intake's eligibility rule; an accepted orchestrator revises the plan itself.
        mode, why = planner_eligibility.revision_mode(run)
        if mode == "inline":
            raise Refused("planner-eligible", f"{why}, so it revises the plan itself; no planner is queued",
                          next_step=f'edit {planpath.display(run)}, then office amend plan --contract -- "<what changed>"')
    if existing is None:
        con.execute(
            "INSERT INTO tasks(run_id, id, title, role, scope_json, depends_json, interfaces_json, accept_json, "
            "checks_json, visual_json, status, introduced_plan_version, contract_version, acceptance_version, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run["id"], PLANNER_TASK, "Plan the run", "planner", dumps([planpath.rel(run)]), dumps([]), dumps([]),
             dumps(["a plan that satisfies the frozen requirements"]), dumps([]), None, "queued", 0, 0, 0, now, now))
    else:
        state.update_task(con, run["id"], PLANNER_TASK, status="queued", pause_reason=None)
    return request_launch(con, run, PLANNER_TASK, role="planner", decision=decision,
                          extra={"contract_request": contract_request, **({"planner_fresh": True} if fresh else {})})


PLANNER_FRESH_REQUESTED = "planner.fresh_requested"
PLANNER_RESUMED = "planner.resumed"
PLANNER_FRESH = "planner.fresh"


def _last_ended_planner(con, run: dict, exclude: str) -> dict | None:
    row = con.execute("SELECT id FROM dispatches WHERE run_id=? AND task_id=? AND role='planner' AND ended_at IS NOT NULL "
                      "AND id<>? ORDER BY ended_at DESC NULLS LAST, started_at DESC NULLS LAST LIMIT 1",
                      (run["id"], PLANNER_TASK, exclude)).fetchone()
    return state.get_dispatch(con, row["id"]) if row else None


def planner_resume_decision(con, run: dict, d: dict, parent: dict, *, forced: bool = False
                            ) -> tuple[dict | None, str, dict | None]:
    """(resume, reason, handoff) for planner dispatch `d` after `parent` ended (#1459).

    Resume through the same native-resume form `office rerun --resume` uses for executors when the parent
    ended successfully with a recorded session, on the same route and model, through an adapter that declares a
    resume form, under the executor_context rotation limit, and its agent is verifiably gone. Otherwise
    `resume` is None and `reason` says why; past the limit, `handoff` is the executor-style summary."""
    from office import executor_context, rerun
    pid = parent["id"]
    if forced:
        return None, "fresh session forced (office amend --fresh)", None
    if parent.get("terminal_classification") != "success":
        return None, f"{pid} ended {parent.get('terminal_classification') or 'without a classification'}, not success", None
    session = parent.get("session_id")
    if not session:
        return None, f"{pid} has no recorded harness session id", None
    before = (parent.get("adapter_id") or parent.get("harness"), parent.get("model"), parent.get("effort"))
    now = (d.get("adapter_id") or d.get("harness"), d.get("model"), d.get("effort"))
    if before != now:
        return None, f"route or model changed ({parent.get('triple')} -> {d.get('triple')})", None
    adapter = adapters.load_all().get(before[0] or "")
    form = adapters.resume_argv(adapter, "worker", session_id=session, model=parent.get("model") or "",
                                effort=parent.get("effort") or "", cwd=Path(parent.get("worktree") or ".")) \
        if adapter else None
    if form is None:
        return None, f"adapter {before[0]} declares no resume form", None
    cap = executor_context.limit(con, run, PLANNER_TASK)
    tokens = executor_context.session_tokens(parent)
    if cap and tokens is not None and tokens >= cap:
        return (None, f"{pid} session context {tokens:,} tokens is past the rotation limit {cap:,}",
                executor_context._handoff(con, run, parent, tokens, cap))
    if pane_backend(run) not in ("herdr", "hc"):
        # launch() leaves a native resume without a pane external (R7): a planner must not stall on that.
        return None, "no herdr or herdr-core session to host a native resume", None
    alive = rerun.agent_alive(parent)
    if alive is None:
        return None, f"cannot tell whether {pid}'s agent is still running", None
    if alive:
        return None, f"{pid}'s agent is still running; resuming it would start a second writer", None
    measured = f"{tokens:,} context tokens" if tokens is not None else "context unmeasured"
    limit_text = f"limit {cap:,}" if cap else "rotation disabled"
    return ({"parent": pid, "session_id": session, "argv": form[0], "herdr_kind": form[1], "findings": ""},
            f"resumes {pid}'s session {session} ({measured}, {limit_text})", None)


def _planner_continuation(con, run: dict, d: dict, payload: dict) -> dict | None:
    """Decide, record and return the native resume of a planner queued after an earlier one ended, or None.

    The first planner of a run has nothing to continue. Every later one records why it resumed or started fresh
    (event planner.resumed | planner.fresh, shown by office inspect task P1). A fresh session past the rotation
    limit gets the executor-style handoff in its brief."""
    parent = _last_ended_planner(con, run, d["id"])
    if parent is None:
        return None
    forced = bool(payload.get("planner_fresh")) or bool(con.execute(
        "SELECT 1 FROM events WHERE run_id=? AND kind=? AND dispatch_id=?",
        (run["id"], PLANNER_FRESH_REQUESTED, parent["id"])).fetchone())
    resume, reason, handoff = planner_resume_decision(con, run, d, parent, forced=forced)
    if handoff:
        payload["context_handoff"] = handoff
    kind = PLANNER_RESUMED if resume else PLANNER_FRESH
    with db.transaction(con, run["id"]):
        if resume:
            from office import rerun
            rerun._set_resumed_from(con, d["id"], parent["id"], resume["session_id"])
        if not con.execute("SELECT 1 FROM events WHERE run_id=? AND kind IN (?,?) AND dispatch_id=?",
                           (run["id"], PLANNER_RESUMED, PLANNER_FRESH, d["id"])).fetchone():  # a retried launch job
            state.emit(con, run, kind, f"{PLANNER_TASK} {d['id']} " + (reason if resume else f"fresh session: {reason}"),
                       task_id=PLANNER_TASK, dispatch_id=d["id"],
                       payload={"parent": parent["id"], "reason": reason, "resumed": bool(resume),
                                "forced": forced, "handoff": bool(handoff)})
    return resume


# ------------------------------------------------------------------ dispatch command

def _reroute_live_guard(con, run: dict, tid: str) -> None:
    """A live dispatch cannot silently acknowledge a reroute it did not perform (#860)."""
    from office import gates
    if live := gates.live_task_session(con, run["id"], tid):
        raise Refused("worker-live", f"{tid} still has live worker {live}; --reroute did not dispatch anything",
                      scope=tid, preserved="the live session, its lease and worktree",
                      next_step=f"office revoke {tid}, then office rerun {tid} --fresh --reroute --stash-wip")


def dispatch(con, run: dict, task_ids: list[str], *, parallel: bool = False, route: str | None = None,
             as_model: str | None = None, quote: str | None = None, cli: str | None = None, external: bool = False,
             review_as: str | None = None, review_cli: str | None = None, review_external: bool = False,
             reroute: bool = False) -> Result:
    if not task_ids:
        raise Usage("no-task", "name at least one task", next_step="office dispatch T1 [T2 ...] [--parallel]")
    if as_model and route:
        raise Usage("invalid-override", "use --as or --route, not both")
    if reroute and (as_model or route):
        raise Usage("invalid-override", "--reroute routes from evidence; --as/--route name the route yourself")
    validate_route_quote(quote, as_model or route)
    if cli and external or review_cli and review_external:
        raise Usage("invalid-override", "a CLI launch and an external launch are mutually exclusive")
    if cli and not as_model:
        raise Usage("invalid-override", "--cli needs --as <harness>/<model>[@effort] so the dispatch records what runs")
    if (review_cli or review_external) and not review_as:
        raise Usage("invalid-override", "--review-cli/--review-external need --review-as <harness>/<model>[@effort]")
    launch_prefs = {k: v for k, v in (("cli", cli), ("external", external)) if v}
    if review_as:
        candidates.declared_decision(review_as, flag="--review-as", role="code_reviewer",
                                    config=state.pinned_config(run), run_id=run["id"])  # validates shape and role fit
    if state.is_terminal(run):
        raise Refused("run-terminal", f"run is {run['phase']}")
    from office import guide, plan_view, plans, prs, queuecmd
    for tid in task_ids:  # before the plan's own gates: none of their next steps would relaunch a planner (#1540)
        if (named := state.get_task(con, run["id"], tid)) and named["role"] == "planner":
            raise Usage("planner-task", f"{tid} is the planner, not a task in plan p{run['plan_version']}",
                        next_step=f"office rerun {tid} --fresh relaunches it once its session has ended")
    plans.require_dispatchable(con, run)
    for tid in task_ids:
        held = queuecmd.paused_block(con, run["id"], tid)
        if held:
            raise Refused("scheduler-paused", f"{held['id']} is paused by the operator",
                          next_step=queuecmd.resume_command(held))
    prs.settings(con, run)  # detected once, outside the transaction (it asks GitHub)
    # Route before the write transaction: routing reads evidence and probes quota.
    routes = {}
    starts: dict[str, str] = {}  # a lane repair's start commit, composed here: no git runs inside the transaction
    counted = routing.launch_counts(con)
    for index, tid in enumerate(task_ids):
        task = state.get_task(con, run["id"], tid)
        if task is None:
            raise Usage("unknown-task", f"{tid} is not a task in plan p{run['plan_version']}",
                        next_step="office status lists the ready tasks")
        if lane_repair.is_repair(task):
            if task["status"] == "cancelled":
                raise Refused("task-done", f"{tid} is cancelled: {task.get('pause_reason') or ''}", scope=tid,
                              next_step="office status")
            if task["status"] not in ("running", "launching", "submitted", "changes_required", "queued", "accepted"):
                lane_repair.require_members_accepted(con, run, task)
                starts[tid] = lane_repair.start_commit(con, run, task)
        if reroute:
            _reroute_live_guard(con, run, tid)
        from office import gates
        block = gates.unavailable_review_block(con, run, task)
        if block and (as_model or route or cli or external):
            # The submitted revision is final and only its review is missing: an executor would not unblock it.
            raise Refused("review-only-block", f"{tid} is blocked only on its code review of {block['revision_id']} "
                          f"({block['verdict'] or block.get('review_status')}); an executor would not unblock it and "
                          "its submission is kept", scope=tid, preserved="the submitted revision",
                          next_step=f"office review {tid} [--as <harness>/<model>[@effort]] re-runs only the review; "
                                    f"office review {tid} --report <file> reviews it as the orchestrator")
        if block:
            continue
        if as_model or route:
            routes[tid] = named_executor_route(con, run, task, as_model or route, quote=quote,
                                                flag="--as" if as_model else "--route")
        else:
            routes[tid] = planned_route(con, run, task, override=route, reroute=reroute)
            if not (route or launch_prefs) and (parallel or index == 0):  # a stacked task launches later, not now
                routes[tid] = preflight_discovery(con, run, task, routes[tid], reroute=reroute)
        if routes[tid].get("status") != "selected" and not (as_model or route or cli or external):
            routes[tid] = _fastlane_led_route(con, run, task) or routes[tid]
        if routes[tid].get("status") == "selected":
            _apply_execution_mode(con, run, task, routes[tid], launch_prefs, explicit=bool(as_model or route or cli or external))
    res = Result()
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        for tid, chosen in routes.items():  # before any insert: only what other commands dispatched counts
            if chosen.get("status") == "selected" and (full := routing.filled_since(con, chosen.get("candidate"), counted)):
                raise Refused("route-full", full, scope=tid, next_step=f"office dispatch {' '.join(task_ids)} again")
        run = state.get_run(con, run["id"])
        rows = state.TaskRows(con, run["id"])  # read under the locks, and again after any write to a task
        graph = {t["id"]: t["depends"] for t in rows.first if t["role"] != "planner"}
        launched: list[tuple[int, str]] = []  # (line of `res`, dispatch) for the instructions built after the locks
        if len(task_ids) > 1:
            from office import delegation_shadow
            shadow = delegation_shadow.propose([rows.get(tid) for tid in task_ids], parallel_requested=parallel)
            state.emit(con, run, "delegation.shadow",
                       f"shadow proposal {shadow['proposal']} vs actual {shadow['actual']}; no policy effect",
                       audience="runtime", payload=shadow)
        previous = None
        waiting_on: str | None = None  # a task of this call that waits for a benched route
        no_launch: set[str] = set()
        if run.get("gear"):
            gates = run.get("gates") or {}
            for line in plan_view.run_dispatch_lines(run["gear"], gates.get("run_gear_rationale"), gates,
                                                     gates.get("run_gear_recommendation")):
                res.add(line)
        for tid in task_ids:
            task = rows.get(tid)
            if reroute:
                _reroute_live_guard(con, run, tid)  # recheck inside transaction, not just preflight
            if tid not in routes:
                # A submitted revision blocked only by an UNAVAILABLE code
                # review needs its review re-run, not a fresh executor.
                from office import gates
                gid = gates.rerun_unavailable_review(con, run, task,
                                                     pin=gates.review_pin(review_as, review_cli, review_external, quote=quote))
                if gid is None:
                    raise Refused("state-changed", f"{tid} is no longer blocked on its code review; re-run dispatch",
                                  scope=tid, next_step=f"office dispatch {tid}")
                res.add(f"{tid} code review re-run on {task['current_revision_id']} (gate {gid}"
                        + (f", reviewer {review_as}" if review_as else "") + "); the submission is kept, no executor "
                        f"launched (office review {tid} --as <harness>/<model>[@effort] names another reviewer)")
                previous = tid
                continue
            after = task.get("stack_after")
            released = (stack_released(con, run, after, rows=rows)
                        if task["status"] == "queued" and after else None)
            if released:
                # Stacked after a task that was accepted, or that submitted and whose session
                # ended, before this dispatch: nothing else starts it, so launch it now.
                state.update_task(con, run["id"], tid, stack_after=None, pause_reason=None)
                task = rows.get(tid)
                decision = routes.get(tid) if (routes.get(tid) or {}).get("status") == "selected" else None
                if decision:
                    decision = settle_discovery(con, run, task, decision, launching=True)
                    _record_routing(con, run, decision, rows=rows)
                    note_route(con, run, task, decision)
                parts: list = []
                did = request_launch(con, run, tid, role="executor", decision=decision,
                                     base=_base_for(con, run, task, graph, after, parents=parts, rows=rows),
                                     extra={"base_parents": parts}, rows=rows)
                if decision:
                    record_discovery(con, run, task, decision, did)
                res.add(f"{tid} was stacked after {after}, which {released} -> {did} launching")
                previous = tid
                continue
            if task["status"] in ("running", "launching", "submitted", "changes_required", "queued"):
                res.add(f"{tid} already {task['status']}")
                previous = tid
                continue
            if task["status"] == "accepted":
                res.add(f"{tid} already accepted")
                no_launch.add(tid)
                previous = tid
                continue
            if waiting_on and not parallel:
                # A stacked task starts from its predecessor's work: it stays planned until that task launches.
                res.add(f"{tid} not started: it stacks after {waiting_on}, which waits for a route")
                no_launch.add(tid)
                continue
            plans.require_scope_clear(con, run, tid, rows=rows)
            repair = lane_repair.is_repair(task)  # its members are accepted: it launches now, from its own start commit
            if repair and tid not in starts:
                raise Refused("state-changed", f"{tid} changed while it was being routed", scope=tid,
                              next_step=f"office dispatch {tid} again")
            stack_after = None if parallel or previous is None or repair else previous
            holder = (rows.get(stack_after) if stack_after else None) or {}
            holder_accepted = holder.get("status") == "accepted"
            parts = []
            base = starts[tid] if repair else _base_for(
                con, run, task, graph, stack_after, queued=bool(stack_after) and not holder_accepted,
                parents=parts, rows=rows)
            if holder_accepted:
                # Nothing would release a stack on an accepted task: launch now,
                # based on its accepted revision (base above).
                stack_after = None
            decision = routes[tid]
            if decision.get("status") != "selected":
                if not (as_model or route or cli or external) and _defer_for_benches(con, run, task, decision, res):
                    no_launch.add(tid)
                    waiting_on = waiting_on or tid
                    continue
                raise Refused("no-route", _route_failure(tid, decision) + _fastlane_route_note(con, run, task), scope=tid,
                              preserved="plan and other dispatches", next_step=_route_next(decision, tid, run))
            decision = settle_discovery(con, run, task, decision, launching=not stack_after)
            _record_routing(con, run, decision, rows=rows)
            if review_as:
                from office import gates
                gates.store_review_pin(con, run, tid, [tid], gates.review_pin(review_as, review_cli, review_external, quote=quote))
                inert = gates.review_pin_inert(run)
                if inert:
                    res.notices.append(f"{tid} --review-as {review_as} recorded, but {inert}")
                task = rows.get(tid)  # the pin wrote it
            if stack_after:
                state.update_task(con, run["id"], tid, status="queued", stack_after=stack_after,
                                  pause_reason=f"stacked after {stack_after}")
                task = rows.get(tid)
                con.execute("INSERT INTO artifact_versions(id, run_id, kind, version, content_hash, created_at) "
                            "VALUES(?,?,?,?,?,?)", (uuid.uuid4().hex, run["id"], "stack", 0,
                                                     sha256_obj({"task": tid, "after": stack_after, "route": decision["selected"]}), now_iso()))
                note_route(con, run, task, decision)
                res.add(f"{tid} stacked after {stack_after}")
            else:
                # A planned slate reports its own fallback; drift is for legacy previews.
                drift = None if decision.get("route_source") in ("plan", "fallback") else plan_view.drift(con, run, tid, decision)
                if drift:
                    res.add(drift)
                note_route(con, run, task, decision)
                did = request_launch(con, run, tid, role="executor", decision=decision, base=base,
                                     extra={"repair_start": base} if repair else {"base_parents": parts}, rows=rows)
                record_discovery(con, run, task, decision, did)
                mode = decision.get("execution_mode") or {}
                if mode.get("mode") == "inline":
                    verb = "orchestrator-inline lease/worktree prepared (no model launched)"
                elif external:
                    verb = "prepared for you to start (external; nothing launched)"
                else:
                    verb = "launching"
                sizing = task.get("descriptor") or {}
                res.add(f"{tid} {sizing.get('task_size') or 'unclassified'} | profile "
                        f"{sizing.get('profile') or 'legacy'} | why: "
                        f"{sizing.get('task_size_rationale') or 'legacy plan has no task size'}")
                res.add(f"EXECUTION {tid}: {plan_view.execution_line(mode)}")
                if mode.get("mode") == "inline":
                    res.add(f"ACTUAL DISPATCH {tid}: orchestrator-inline (no model launched); continue in the fenced "
                            f"task worktree, then office preflight + office submit; qualified candidate preview: "
                            f"{decision['selected']}")
                else:
                    res.add(f"ACTUAL DISPATCH {tid}: {decision['selected']} | "
                            f"{(decision.get('selection_disclosure') or {}).get('reason') or 'qualified route'}")
                for skip in executor_slates.skip_lines(decision.get("ideal_route_order")):
                    res.add(f"  ideal route skipped: {skip}")
                res.add(f"{tid} -> {did} executor/{decision['selection_disclosure']['triple']} {verb}"
                        + (" (user override)" if decision.get("override") else "")
                        + (f" ({decision['route_note']})" if decision.get("route_note") else ""))
                launched.append((len(res.lines), did))
            previous = tid
        if run["phase"] == "planning":
            state.update_run(con, run["id"], phase="executing")
        started = [tid for tid in task_ids if tid not in no_launch]
        if started:  # an already-accepted task launched nothing: no "dispatched" claim for it (#1220)
            state.emit(con, run, "dispatch", f"dispatched {' '.join(started)}{' in parallel' if parallel else ''}",
                       payload={"tasks": started, "parallel": parallel})
    for at, did in reversed(launched):  # reads adapter files and no row another command decides by
        res.lines[at:at] = [f"  {line}" for line in launch_instructions(run, state.get_dispatch(con, did))]
    jobs.kick(con, run["id"])
    res.next = "exceptions only; office status"
    return res


def _economics_on(run: dict) -> bool:
    from office import economics
    return economics.enabled(run)


def _fastlane_mode(con, run: dict, task: dict) -> dict | None:
    from office import fastlane
    gate = fastlane.gate(run)
    if gate is None:
        return None
    live = [t for t in state.tasks(con, run["id"]) if t["status"] not in ("superseded", "cancelled")]
    return task_sizing.execution_mode(task_sizing.execution_gear(run), candidates._effective_task_descriptor(run, task),
                                      run.get("risk"), task_count=len(live), fastlane=gate,
                                      parallel=fastlane.parallel(live))


def _fastlane_led_route(con, run: dict, task: dict) -> dict | None:
    """#1297: a task fastlane hands to the orchestrator does not depend on an executor route qualifying. When none
    does, the pinned fastlane decision is checked and the task is recorded on the orchestrator's own route (the one
    its inline_quality names), which is also the overflow handoff target. None when fastlane would not lead the
    task, or no usable orchestrator route is named."""
    mode = _fastlane_mode(con, run, task)
    if not mode or mode["mode"] != "inline":
        return None
    text = (candidates._effective_task_descriptor(run, task) or {}).get("inline_quality") or ""
    route = text.partition(":")[0].strip()
    parsed = candidates.parse_route_override(route) if "/" in route and "@" in route else {}
    if not (parsed.get("harness") and parsed.get("model_id") and parsed.get("effort")):
        return None
    try:
        cand = candidates.declared_candidate(parsed["harness"], parsed["model_id"], parsed["effort"], role="executor",
                                             repo_root=run.get("repo_root"), run_id=run["id"], scope=task["id"])
    except (Usage, Refused):
        return None
    return {"status": "selected", "selected": routing.candidate_id(cand), "candidate": cand,
            "request": {"role": "executor", "task_id": task["id"]}, "route_source": "fastlane",
            "selection_disclosure": {"triple": routing.candidate_id(cand),
                                     "reason": "fastlane: no executor route qualified; recorded on the orchestrator's "
                                               "own route, which is also the overflow handoff target"}}


def _fastlane_route_note(con, run: dict, task: dict) -> str:
    """#1297: the refusal note when fastlane would lead a task but neither an executor route nor the orchestrator's
    named route can be recorded. That route is the overflow handoff target (delegate_after_overflow)."""
    mode = _fastlane_mode(con, run, task)
    if not mode or mode["mode"] != "inline":
        return ""
    return ("; fastlane would let the orchestrator lead this task, but no executor route qualifies and its "
            "inline_quality names no usable orchestrator route (<harness>/<model>@<effort>: <why>) to record as the "
            "overflow handoff target")


def _apply_execution_mode(con, run: dict, task: dict, decision: dict, launch_prefs: dict, *, explicit: bool) -> None:
    """Record who executes the task (#809 R11) on its route decision. An inline task is an EXTERNAL Office
    worker in the normal isolated worktree and fenced lease: no model is launched, but scope, self-review,
    checks, convergence review and landing apply unchanged. An explicit --as/--route/--cli/--external always
    delegates (or prepares the external worker the user asked for)."""
    from office import fastlane
    live = [t for t in state.tasks(con, run["id"]) if t["status"] not in ("superseded", "cancelled")]
    gate = fastlane.gate(run)
    mode = task_sizing.execution_mode(task_sizing.execution_gear(run), candidates._effective_task_descriptor(run, task),
                                      run.get("risk"), task_count=len(live), fastlane=gate,
                                      parallel=fastlane.parallel(live) if gate is not None else False)
    if mode["mode"] == "inline" and not explicit:
        decision["launch"] = {"external": True, "inline": True}
        decision["execution_mode"] = mode
    else:
        if launch_prefs:
            decision["launch"] = launch_prefs
        decision["execution_mode"] = (mode if mode["mode"] == "delegated" else
                                      {**mode, "mode": "delegated", "owner": "executor",
                                       "why": "dedicated executor: an explicit route or launch override was given"})


def validate_route_quote(quote: str | None, route: str | None) -> None:
    if quote is not None and (not quote.strip() or not route):
        raise Usage("invalid-quote", "--quote needs the user's nonempty words and an explicit --as/--route")


def _effort_rank(effort: str | None) -> int | None:
    from office import onboarding
    order = onboarding.EFFORT_ORDER
    return order.index(effort) if effort in order else None


def _prior_override_ceiling(task: dict) -> dict | None:
    """The user-quoted effort ceiling on the task's recorded route (#817): {model, effort, quote}."""
    rec = state.recorded_route(task)
    ceiling = rec.get("override_ceiling")
    if isinstance(ceiling, dict) and ceiling.get("quote") and ceiling.get("effort"):
        return ceiling
    authority = rec.get("route_authority") or {}
    cand = rec.get("candidate") or {}
    if authority.get("actor") == "user" and _route_quote(rec) and cand.get("effort"):
        return {"model": cand.get("model_id"), "effort": cand["effort"], "quote": _route_quote(rec)}
    return None


def _refuse_above_ceiling(task: dict, what: str, prior: dict, effort: str) -> None:
    new, old = _effort_rank(effort), _effort_rank(prior["effort"])
    if new is None or old is None or new <= old:
        return
    raise Refused("effort-above-user-quote",
                  f"{task['id']}: {what} raises {prior.get('model')} from the @{prior['effort']} the user's quote "
                  f"set ({prior['quote'][:80]!r}); re-using that quote is not authorization for @{effort}",
                  scope=task["id"], preserved="the recorded route",
                  next_step=f"ask the user for new words and pass them as --quote, or stay at or below "
                            f"@{prior['effort']}")


def enforce_effort_ceiling(task: dict, text: str, quote: str | None, *, flag: str = "--as",
                           effort: str | None = None) -> dict | None:
    """Refuse a higher effort on the same model than a quoted user override set, unless the
    quote is new (#817). Returns the ceiling to record on the route, or None."""
    want = candidates.parse_route_override(text)
    model = want.get("model_id")
    prior = _prior_override_ceiling(task)
    effort = effort or want.get("effort")
    if not effort and prior and prior.get("model") == model and want.get("harness"):
        # An omitted effort resolves to the catalog's own, which can sit above the ceiling.
        try:
            effort = candidates.declared_candidate(want["harness"], model, None).get("effort")
        except (Refused, Usage):
            effort = None
    same_quote = bool(prior and quote is not None and quote.strip() == prior["quote"].strip())
    # An unquoted raise on the same model, or a re-used quote on any model, is not new user authority.
    if prior and effort and (same_quote or (quote is None and prior.get("model") == model)):
        _refuse_above_ceiling(task, f"{flag} {text}", prior, effort)
    if quote is None or same_quote:
        return prior
    return {"model": model, "effort": effort, "quote": quote} if effort else None


def size_inferred_effort(task: dict, text: str) -> dict | None:
    """For `--as harness/model` with no effort on a sized task: the effort size inference picks (#1378).

    None when the route names its effort, names no harness or model, or the task is unsized (today's catalog
    default applies). A sized task whose size gives no effort for that route is refused with the choices."""
    want = candidates.parse_route_override(text)
    size = state.task_size(task)
    if want["effort"] or not want["harness"] or not want["model_id"] or size not in state.TASK_SIZES:
        return None
    return candidates.infer_route(size, "executor", want["harness"].partition("@")[0], want["model_id"])


def named_executor_route(con, run: dict, task: dict, text: str, *, quote: str | None = None,
                         flag: str = "--as") -> dict:
    """An unquoted name is the orchestrator's selection, with ordinary safety gates.

    Only the user's verbatim words confer override authority. Keep that origin in
    the decision itself so queued starts and later reruns cannot upgrade authority.
    """
    validate_route_quote(quote, text)
    inferred = size_inferred_effort(task, text) if flag == "--as" else None
    if inferred:
        text = f"{text}@{inferred['effort']}"
    ceiling = enforce_effort_ceiling(task, text, quote, flag=flag)
    config = state.pinned_config(run)
    actor = "user" if quote is not None else "orchestrator"
    reason = f'user override ({flag} {text}): "{quote}"' if quote is not None \
        else f"orchestrator choice ({flag} {text})"
    if inferred:
        reason += f"; {inferred['why']}"
    authority = {"actor": actor, "reason": reason, "flag": flag,
                 **({"quote": quote} if quote is not None else {})}
    if quote is not None:
        decision = candidates.declared_decision(text, flag=flag, role="executor", config=config,
                                                repo_root=run.get("repo_root"), run_id=run["id"], scope=task["id"],
                                                claim=True)
        decision["selection_disclosure"]["reason"] = reason
    else:
        # --route historically allows a model-only selector and is exempt from
        # the default model-family version floor. Neither exception grants trust.
        selection = {"override": text} if flag == "--route" else {
            "exact": candidates.declared_decision(text, flag=flag, role="executor", config=config,
                                                  repo_root=run.get("repo_root"), run_id=run["id"],
                                                  scope=task["id"], claim=True)["selected"]}
        decision = candidates.route_role(con, config, run, "executor", task_id=task["id"],
                                         **selection, manual=True,
                                         dispatch_kind="fix" if task.get("current_dispatch_id") else "fresh")
        if decision.get("status") == "selected":
            decision["selection_disclosure"] = {**(decision.get("selection_disclosure") or {}), "reason": reason}
            decision["route_note"] = "orchestrator choice"
            granted = (decision.get("request") or {}).get("policy_overrides") or {}
            if receipt := granted.get(decision.get("selected")):
                authority["policy_override_receipt"] = receipt
                decision["selection_disclosure"]["reason"] = f"{reason}; deny overridden by user receipt {receipt}"
    decision.update(route_authority=authority, route_source="override" if quote is not None else "orchestrator",
                    _qualified=True)
    if inferred:  # the effort is Office's inference from the task size, never the user's or orchestrator's choice
        decision["effort_inferred"] = f"size {state.task_size(task)}"
        authority["effort_inferred"] = decision["effort_inferred"]
    resolved = (decision.get("candidate") or {}).get("effort")
    if resolved:  # a model-only selector or catalog default can resolve above the ceiling
        ceiling = enforce_effort_ceiling(task, text, quote, flag=flag, effort=resolved)
    if ceiling:
        decision["override_ceiling"] = ceiling
    return decision


def _route_quote(route: dict) -> str | None:
    quote = (route.get("route_authority") or {}).get("quote") or (route.get("route_change") or {}).get("quote")
    return quote if isinstance(quote, str) and quote.strip() else None


def _route_origin(route: dict) -> dict:
    """Authority for a new decision, without rewriting old producer evidence."""
    quote = _route_quote(route)
    authority = route.get("route_authority") or {}
    keep = {"override_ceiling": route["override_ceiling"]} if route.get("override_ceiling") else {}
    if not authority and route.get("route_source") == "override" and not route.get("override"):
        authority = {"actor": "orchestrator", "flag": "--route", "reason": "orchestrator choice (recorded --route)"}
    if quote:
        return {"route_authority": {**authority, "actor": "user", "quote": quote,
                                    "reason": authority.get("reason") or f'user route change: "{quote}"'},
                "override": True, "declared": True, **keep,
                **({"route_change": route["route_change"]} if route.get("route_change") else {})}
    if authority or route.get("override") or route.get("declared"):
        return {"route_authority": {"actor": "orchestrator", "reason": (authority.get("reason")
                                    if authority.get("actor") == "orchestrator" else None) or
                                    "orchestrator choice (legacy route has no recorded user quote)",
                                    **({"flag": authority["flag"]} if authority.get("flag") else {})}, **keep}
    return {}


USER_DENY_CATEGORIES = ("denied", "role-deny")  # routing.py: the legacy denied_models list, or a role deny


def _user_denied_reason(decision: dict, triple: str) -> str | None:
    """Why a user deny policy rejected `triple` in this routing decision, or None (#1106)."""
    return next((r.get("reason") for r in decision.get("rejected") or []
                 if r.get("candidate") == triple and r.get("category") in USER_DENY_CATEGORIES), None)


def route_denial(con, run: dict, task: dict, route: dict) -> str | None:
    """The user deny reason that now rejects this reused executor route, or None (#1106).
    It requalifies the route as a relaunch does, so the task size and override receipts count."""
    try:
        qualify_recorded_route(con, run, task, route, observe=True)
    except Refused as exc:
        if exc.category == "route-denied":
            return (exc.data or {}).get("reason") or exc.message
    return None


def user_denies(con, run: dict, task: dict, route: dict) -> bool:
    """Whether the next rerun would find this reused executor route denied by user policy (#1106)."""
    return route_denial(con, run, task, route) is not None


def replan_from_slate(con, run: dict, task: dict, *, denied: tuple[str, str] | None = None,
                      observe: bool = False) -> dict:
    """The route from the approved plan slate, ignoring any reused route (#1106). `denied` is the
    reused route and the user's deny reason; the decision carries it so the dispatch records the change."""
    tid = task["id"]
    decision = planned_route(con, run, {**task, "route_json": None}, observe=observe)
    if decision.get("status") != "selected":
        failure = _route_failure(tid, decision).removeprefix(f"{tid}: ")
        why = f"{denied[0]} is denied ({denied[1]}); " if denied else ""
        raise Refused("no-route", f"{tid}: {why}{failure}", scope=tid, next_step=_route_next(decision, tid, run))
    if denied:
        decision["denied_route"] = {"route": denied[0], "reason": denied[1]}
    return decision


def qualify_recorded_route(con, run: dict, task: dict, route: dict, *, observe: bool = False) -> dict:
    """Revalidate a reused executor route before its new lease/outbox is written.

    A quoted --as keeps the explicit unknown-model override contract. An amend
    route pin waives only unverified trust; all its other factual gates apply.
    Historical unquoted overrides grant no authority to a new dispatch.
    """
    cand = route.get("candidate") or {}
    if not cand:
        raise Refused("no-route", f"{task['id']}: no recorded executor candidate", scope=task["id"])
    text = f"{cand['harness']}/{cand['model_id']}@{cand['effort']}"
    triple = routing.candidate_id(cand)
    config = state.pinned_config(run)
    origin = _route_origin(route)
    quote = _route_quote(route)
    authority = origin.get("route_authority") or {}
    if quote:
        decision = candidates.declared_decision(text, role="executor", config=config, repo_root=run.get("repo_root"),
                                                run_id=run["id"], scope=task["id"])
        triple = routing.candidate_id(decision["candidate"])
        # F4 (#1106): the user deny policy reads a quoted route as it reads a routed one: the effective
        # policy, the task's size, a receipt. Only a deny refuses here; quota, capability and trust keep
        # the quoted-route contract below.
        # probe=False: the deny reads policy only, and the quota gate below is the one that probes.
        verdict = candidates.route_role(con, config, run, "executor", task_id=task["id"], exact=triple,
                                        dispatch_kind="fix", manual=True, declared=triple, probe=False,
                                        observe=observe)
        if denied := _user_denied_reason(verdict, triple):
            raise Refused("route-denied", f"{triple} is denied ({denied})", scope=task["id"],
                          next_step=_route_next(verdict, task["id"], run), data={"reason": denied})
        if until := candidates.route_cooldown_until(con, decision["candidate"]):
            # A declared route that hit a quota wall or failed at runtime is benched like any other (#1454): the
            # dispatch falls through to the next allowed rung instead of launching it into the same failure.
            raise Refused("route-unavailable", f"{triple} is benched until {until[:16]}Z", scope=task["id"])
        # Historical adapter trust is audit-only under #837. Actual quota and
        # capability checks still apply to this explicitly selected route. A read-only
        # observer (status) asks only the policy deny above, so it probes no quota.
        if not observe:
            quota = candidates.quota_for_candidate(
                decision["candidate"], candidates.probe_quota(adapters.load_all()[cand["harness"]]))
            decision["candidate"]["quota"] = quota
            reserve = office_config.quota_reserve_percent(config, "executor")
            if (quota.get("status") == "ok" and quota.get("tightest_remaining_percent") is not None
                    and float(quota["tightest_remaining_percent"]) - float(quota.get("projected_burn_percent") or 0) < reserve):
                raise Refused("route-unavailable", f"{triple}: its quota would cross the protected reserve", scope=task["id"])
    else:
        selection = {"override": text} if authority.get("flag") == "--route" else {"exact": triple}
        options = {**selection, "task_id": task["id"], "dispatch_kind": "fix",
                   "manual": bool(authority), "declared": triple if quote else None}
        decision = candidates.route_role(con, config, run, "executor", **options, observe=observe)
        if decision.get("status") != "selected":
            denied = _user_denied_reason(decision, triple)
            raise Refused("route-denied" if denied else "route-unavailable", _route_failure(task["id"], decision),
                          scope=task["id"], next_step=_route_next(decision, task["id"], run),
                          data={"reason": denied} if denied else None)
    decision.update(origin)
    # The exact-route re-qualification above ranks one route; the dispatch keeps the ranking it was first given.
    for key in ("preferred_route", "fallback_routes"):
        if route.get(key) is not None:
            decision[key] = route[key]
    ideal = (route.get("selection_disclosure") or {}).get("ideal_route_order")
    # Records from before #1851 called every route this check left out not-in-catalog; those are not carried on.
    if ideal and not any(row.get("status") in ("not-in-catalog", "not-rechecked") for row in ideal):
        decision["ideal_route_order"] = ideal
        decision["selection_disclosure"] = {**(decision.get("selection_disclosure") or {}), "ideal_route_order": ideal}
    decision["route_source"] = route.get("route_source") or "router"
    if authority.get("actor") == "orchestrator":
        decision["route_source"], decision["route_note"] = "orchestrator", "orchestrator choice"
    if authority:
        decision["selection_disclosure"] = {**(decision.get("selection_disclosure") or {}),
                                             "reason": authority["reason"]}
    from office import fastlane
    kept = route.get("execution_mode") or {}
    # #1297: once fastlane overflowed, a relaunch of an orchestrator-led task goes to an Office executor.
    handoff = kept.get("mode") == "inline" and fastlane.overflowed(run)
    if route.get("launch") and not (handoff and (route["launch"] or {}).get("inline")):
        decision["launch"] = route["launch"]
    if kept:  # a relaunch keeps who executes the task, and why
        decision["execution_mode"] = {k: v for k, v in kept.items() if k != "outcome"}
        if handoff:
            decision["execution_mode"] = fastlane.delegate_after_overflow(decision["execution_mode"])
    decision["_qualified"] = True
    return decision


def _planned_slate(con, run: dict, tid: str) -> dict | None:
    """The approved plan's route plan for `tid` (#300), or None for a legacy preview."""
    from office import plan_view
    pv = plan_view.stored(con, run["id"], run["plan_version"]) if run.get("plan_version") else None
    entry = ((pv or {}).get("tasks") or {}).get(tid) or {}
    plan = entry.get("route_plan")
    return {**plan, "audit_id": entry.get("audit_id"), "decision_hash": entry.get("decision_hash")} \
        if plan and plan.get("primary") else None


def planned_route(con, run: dict, task: dict, *, override: str | None = None, reroute: bool = False,
                  exclude: set[str] | None = None, discovery_input: dict | None = None,
                  observe: bool = False) -> dict:
    """Route an executor dispatch: the planner's primary, else its fallbacks in order.

    Live evidence (quota, availability, trust, learned eligibility) is refreshed
    by routing again now; the planned routes are then tried in their recorded
    order and the first one that still qualifies runs. A route is never swapped
    for an unplanned one: when every planned route fails, the result is
    `slate_exhausted` and the orchestrator reroutes (`--reroute`). Without a
    planned slate (`--route`, `--reroute`, a pre-#300 plan) the fresh decision stands.

    `discovery_input` is the preflight's recompute handle (#494): a decision that comes back
    with `intent: "trial"` stands whole, because the trial route is the one route a planned
    slate cannot name. `exclude` keeps routes out of the decision (the trial route, when the
    known-working fallback is wanted). `observe` is the read-only selection `office status`
    shows: no quota probe, no notice, no write, and the same order a launch would take."""
    tid = task["id"]
    kind = "fix" if task.get("current_dispatch_id") else "fresh"
    if not observe:
        release_recovered_cooldowns(con)
    planned = None if (override or reroute) else _effective_slate(con, run, task)
    # A declared route is a manual one: overkill rules never remove it. Denial, quarantine,
    # capability, permission, archive and quota gates still apply to the fresh evidence.
    declared = planned["primary"] if planned and planned.get("chooser") == "declared" else None
    if declared and not exclude and not discovery_input:
        # A route the user quoted qualifies as their `--as` does (#858): by `declared_decision`, keeping the deny,
        # quota and capability gates, not by a routing row that may carry no allow. A refusal falls through so the
        # fresh routing below reports why it cannot run.
        try:
            return qualify_recorded_route(con, run, task, state.recorded_route(task), observe=observe)
        except Refused:
            pass
    fresh = candidates.route_role(con, state.pinned_config(run), run, "executor", task_id=tid, override=override,
                                  dispatch_kind=kind, manual=bool(declared), declared=declared,
                                  exclude=exclude, discovery_input=discovery_input,
                                  probe=not observe, observe=observe)
    fresh["_qualified"] = True
    if reroute and fresh.get("status") == "selected":
        _hold_quote_ceiling(task, f"--reroute (selected {fresh.get('selected')})", fresh)
        fresh["route_source"], fresh["route_note"] = "reroute", "rerouted from current evidence"
    if discovery_input and fresh.get("status") == "selected" and (fresh.get("discovery") or {}).get("intent") == "trial":
        fresh.setdefault("route_source", "router")
        return fresh
    if not planned:
        fresh.setdefault("route_source", "override" if override else "router")
        return fresh
    if stale := _outdated_slate(planned, fresh):
        fresh["route_source"], fresh["route_note"] = "reroute", stale
        return fresh
    qualifying = fresh.get("qualifying_candidates") or {}
    reasons = {r["candidate"]: r["reason"] for r in fresh.get("rejected") or []}
    order = [planned["primary"], *(planned.get("fallbacks") or [])]
    taken = []
    for i, rid in enumerate(order):
        if rid in qualifying:
            break
        taken.append({"route": rid, "reason": reasons.get(rid) or "no longer a candidate (harness unavailable, "
                                                                 "excluded, or removed from the catalog)"})
    else:
        if fresh.get("status") == "selected":
            _hold_quote_ceiling(task, f"falling through to {fresh.get('selected')}", fresh)
            return _fall_through(fresh, planned, taken)
        return {"status": "slate_exhausted", "selected": None, "rejected": fresh.get("rejected") or [],
                "skipped": fresh.get("skipped") or [], "fallbacks_taken": taken, "fresh_status": fresh.get("status"),
                "request": fresh.get("request"), "routing": fresh.get("routing")}
    cand = qualifying[rid]
    req = fresh.get("request") or {}
    disclosure = routing.selection_disclosure("executor", cand, req.get("preferred_seed"),
                                              (req.get("policy") or {}).get("cost_policy", "balanced"))
    chooser = planned.get("chooser")
    label = {"declared": "declared route", "recorded": "recorded route"}.get(chooser, "planned primary") if i == 0 \
        else f"planned fallback {i}"
    note = label if i == 0 else f"{label}; " + "; ".join(f"{t['route']}: {t['reason']}" for t in taken)
    disclosure["reason"] = f"{disclosure['reason'].split('; ')[0]}; {note}"
    disclosure["adaptive"] = True
    disclosure["route_plan"] = {k: planned.get(k) for k in ("primary", "fallbacks", "chooser", "audit_id")}
    ideal = executor_slates.with_selected(fresh.get("ideal_route_order"), rid)
    if ideal:
        disclosure["ideal_route_order"] = ideal
        fresh = {**fresh, "ideal_route_order": ideal}
    rec = state.recorded_route(task)
    origin = _route_origin(rec) if i == 0 and rec else {}
    return {**fresh, "status": "selected", "selected": rid, "candidate": cand, "selection_disclosure": disclosure,
            "route_source": "plan", "route_note": None if i == 0 else note, "fallbacks_taken": taken,
            "planned": planned, **origin,
            "decision_hash": sha256_obj({"planned": planned.get("decision_hash"), "fresh": fresh.get("decision_hash"),
                                         "dispatched": rid, "fallbacks_taken": taken})}


def _hold_quote_ceiling(task: dict, what: str, fresh: dict) -> None:
    """A user-quoted effort ceiling on the recorded route binds the route that replaces it (#817)."""
    prior = _prior_override_ceiling(task)
    cand = fresh.get("candidate") or {}
    if prior and cand.get("model_id") == prior.get("model") and cand.get("effort"):
        _refuse_above_ceiling(task, what, prior, cand["effort"])


def _fall_through(fresh: dict, planned: dict, taken: list[dict]) -> dict:
    """Every planned route is out (quota, usage limit, outage, deny): the fresh decision's next allowed rung of
    the size slate runs, cooldown-aware, with a `route.fallback` notice. No route question is asked (#1454)."""
    why = "; ".join(f"{t['route']}: {t['reason']}" for t in taken)
    note = f"planned routes unavailable, fell through to the next allowed rung; {why}"
    disclosure = {**(fresh.get("selection_disclosure") or {})}
    disclosure["reason"] = f"{str(disclosure.get('reason') or '').split('; ')[0]}; {note}".lstrip("; ")
    disclosure["route_plan"] = {k: planned.get(k) for k in ("primary", "fallbacks", "chooser", "audit_id")}
    return {**fresh, "selection_disclosure": disclosure, "route_source": "fallback", "route_note": note,
            "fallbacks_taken": taken, "planned": planned,
            "decision_hash": sha256_obj({"planned": planned.get("decision_hash"), "fresh": fresh.get("decision_hash"),
                                         "dispatched": fresh.get("selected"), "fallbacks_taken": taken})}


def _outdated_slate(planned: dict, fresh: dict) -> str | None:
    """Why an unpinned planned slate gives way to the fresh decision, or None to keep the plan (#846).

    A slate the router drew before the policy changed (an old flat seed, a size slate that was not yet
    applied) must not outlive it: when the current seed names routes and the planned primary is none of
    them, the fresh decision stands. A declared, recorded or planner-chosen primary is a deliberate choice."""
    if planned.get("chooser") != "router" or fresh.get("status") != "selected":
        return None
    req = fresh.get("request") or {}
    seed = req.get("preferred_seed")
    primary = planned.get("primary")
    # Only the automatic size slate of a sized XS-XL run: a legacy-pinned run or a user seed keeps its plan.
    if not req.get("slate_anchor") or not seed or not primary:
        return None
    cand = next((c for c in req.get("candidates") or [] if routing.candidate_id(c) == primary), None)
    if cand is not None and routing.preferred_rank(cand, seed) is not None:
        return None
    return f"planned primary {primary} is outside the current preferred routes; rerouted from current policy"


def _effective_slate(con, run: dict, task: dict) -> dict | None:
    """The slate dispatch tries in order (#426). A route already recorded on the
    task (an earlier dispatch, a stack, or a deliberate `office amend route`) is
    the primary, so a re-dispatch restores it instead of recomputing; a declared
    one has no fallbacks, because a deliberate choice is never swapped silently.
    Otherwise the approved plan's slate."""
    plan = _planned_slate(con, run, task["id"])
    rec = state.recorded_route(task)
    if not rec:
        return plan
    primary = routing.candidate_id(rec["candidate"])
    declared = bool(rec.get("declared") and _route_quote(rec))
    order = [] if declared else [r for r in [(plan or {}).get("primary"), *((plan or {}).get("fallbacks") or [])]
                                 if r and r != primary]
    return {**(plan or {}), "primary": primary, "fallbacks": order, "chooser": "declared" if declared else "recorded",
            "planned_primary": (plan or {}).get("primary")}


def _route_failure(tid: str, decision: dict) -> str:
    status = decision.get("status")
    if status == "slate_exhausted":
        tried = "; ".join(f"{t['route']}: {t['reason']}" for t in decision.get("fallbacks_taken") or [])
        return f"{tid}: every planned route and every other allowed rung is unavailable now ({tried})"
    rejected = decision.get("rejected") or []
    top = "; ".join(f"{r['candidate']}: {r['reason']}" for r in rejected[:3])
    skipped = "; ".join(f"{s['candidate']}: {s['reason']}" for s in (decision.get("skipped") or [])[:2])
    return f"{tid}: no qualifying executor route ({status}){': ' + top if top else ''}{' | ' + skipped if skipped else ''}"


def _route_next(decision: dict, tid: str, run: dict | None = None) -> str:
    if decision.get("status") == "slate_exhausted":
        return (f"no allowed rung qualifies now: office inspect route {tid} shows each rung's rejection; the "
                "allow/deny rules are office route policy --effective --role executor")
    for r in decision.get("rejected") or []:
        if r.get("category") == "role-deny":
            return "check the user-owned allow/neutral/deny policy: office route policy --effective --role executor"
    if decision.get("status") == "protected_quota_would_be_consumed":
        remedy = candidates.protected_quota_remedy(run, "executor", tid) if run else ""
        return ("wait for quota, choose a cheaper strategy, or obtain explicit user authority"
                + (f"; {remedy}" if remedy else ""))
    return f"office inspect route {tid}"


BUDGET_WARNING_KIND = "route.budget_warning"


def note_daily_budget(con, run: dict, cand: dict | None, *, task_id: str | None = None) -> None:
    """Once a day per route, tell the orchestrator a dispatch reached 80% of the route's daily dispatch budget
    (#831). At the budget itself routing already treats the route as quota-exhausted. Caller holds the tx."""
    b = ((cand or {}).get("quota") or {}).get("daily_budget")
    if not b:
        return
    used = int(b["used"]) + 1  # this dispatch
    if used < routing.BUDGET_WARN_AT * int(b["budget"]):
        return
    today = con.execute("SELECT payload_json FROM events WHERE kind=? AND created_at>=?",
                        (BUDGET_WARNING_KIND, routing.local_midnight_utc())).fetchall()
    if any((loads(r[0], {}) or {}).get("key") == b["key"] for r in today):
        return
    state.emit(con, run, BUDGET_WARNING_KIND, f"route {routing.candidate_id(cand)} used {used}/{b['budget']} of its daily "
               f"dispatch budget ({b['key']}); at {b['budget']} it reads as quota-exhausted until local midnight",
               task_id=task_id, payload={"key": b["key"], "used": used, "budget": b["budget"]})


def _record_routing(con, run: dict, decision: dict, *, rows: state.TaskRows | None = None) -> None:
    note_daily_budget(con, run, decision.get("candidate"))
    req = decision.get("request") or {}
    con.execute("INSERT INTO routing_decisions(id, run_id, role, request_hash, selected_triple, decision_hash, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, run["id"], req.get("role"), sha256_obj({k: v for k, v in req.items() if k != "candidates"}),
                 decision.get("selected"), decision.get("decision_hash"), now_iso()))
    if decision.get("routing"):
        from office import plan_view
        planned = decision.get("planned") or {}
        source = decision.get("route_source") or "router"
        tid = req.get("task_id")
        task = state.read_task(con, run["id"], tid, rows) if tid else None
        sizing = (task or {}).get("descriptor") or {}
        preferred, fallbacks = _preferred_routes(decision)
        audit = {**decision["routing"], "phase": "reroute" if source == "reroute" else "dispatch",
                 "run_gear": run.get("gear"),
                 "plan_version": run.get("plan_version"),
                 "wave": plan_view.task_wave(con, run, req.get("task_id")),
                 "dispatch_version": len(state.task_dispatches(con, run["id"], req["task_id"])) + 1
                                     if req.get("task_id") else None,
                 "run_gear_rationale": (run.get("gates") or {}).get("run_gear_rationale"),
                 "task_size": sizing.get("task_size") or (req.get("context") or {}).get("size_class"),
                 "task_size_rationale": sizing.get("task_size_rationale"),
                 "profile": sizing.get("profile"), "profile_version": sizing.get("profile_version"),
                 "effective_gates": {k: (run.get("gates") or {}).get(k) for k in
                                     ("plan_review", "code_review", "visual", "review_floor", "review_contract")},
                 "preferred_route": preferred, "preferred_route_reason": (decision.get("selection_disclosure") or {}).get("reason"),
                 "fallback_routes": fallbacks,
                 "selected_route": (task_sizing.INLINE_ROUTE if (decision.get("execution_mode") or {}).get("mode") == "inline"
                                    else decision.get("selected")),
                 "execution_mode": (decision.get("execution_mode") or {}).get("mode"),
                 "execution_owner": (decision.get("execution_mode") or {}).get("owner"),
                 "execution_reason": (decision.get("execution_mode") or {}).get("why"),
                 "estimated_savings": (decision.get("execution_mode") or {}).get("estimated_savings"),
                 # #1297: an orchestrator-led task's spend is measured only by the opt-in economics ledger;
                 # without it the cost is unknown, never zero.
                 "cost_measured": (_economics_on(run) if (decision.get("execution_mode") or {}).get("mode") == "inline"
                                   else None),
                 "selection_reason": (decision.get("selection_disclosure") or {}).get("reason"),
                 "task_id": req.get("task_id"), "role": req.get("role"), "decision_hash": decision.get("decision_hash"),
                 "planner": planned or {"chooser": "router", "primary": decision.get("selected")},
                 "dispatch": {"source": source, "dispatched": decision.get("selected"),
                              "fallbacks_taken": decision.get("fallbacks_taken") or [],
                              "planned_audit_id": planned.get("audit_id")}}
        if decision.get("hydrogen_counter"):
            audit["hydrogen_counter"] = decision["hydrogen_counter"]
        link, record = decision.get("discovery_link"), decision.get("trial_record")
        if link:
            audit["dispatch"]["discovery"] = {
                "attempt_id": link["attempt_id"], "probe_key": link["probe_key"], "policy_digest": link["policy_digest"],
                "intent": "trial" if record else "none", "blocked": link.get("blocked"),
                "trial_reason": record["reason"] if record else None,
                "fallback_route": record["fallback_route"] if record else decision.get("selected")}
        explored = source != "plan" and (audit.get("exploration") or {}).get("picked") == decision.get("selected")
        decision["audit_id"] = plan_view.record_audit(con, run, audit, plan_version=run.get("plan_version"),
                                                      dispatched=decision.get("selected"), explored=explored)


def _preferred_routes(decision: dict) -> tuple[str | None, list]:
    """The route the plan or router ranked first, and the ranked fallbacks behind it, whatever was dispatched.
    A relaunch rebuilds its decision from the stored route, which already carries both."""
    planned = decision.get("planned") or {}
    if planned.get("primary"):
        return planned["primary"], planned.get("fallbacks") or []
    if decision.get("preferred_route"):
        return decision["preferred_route"], decision.get("fallback_routes") or []
    slate = [e.get("route") for e in (decision.get("routing") or {}).get("slate") or []]
    return (slate[0], slate[1:]) if slate else (decision.get("selected"), [])


def _route_payload(decision: dict) -> dict:
    """What a dispatch keeps of its decision, so a stacked start or a relaunch
    reproduces the same route, override, and launch form."""
    preferred, fallbacks = _preferred_routes(decision)
    mode = decision.get("execution_mode") or {
        "mode": "inline" if (decision.get("launch") or {}).get("inline") else "delegated",
        "owner": "orchestrator" if (decision.get("launch") or {}).get("inline") else "executor",
        "why": "fenced orchestrator-inline worker" if (decision.get("launch") or {}).get("inline")
               else "dedicated executor default or route requalification"}
    out = {"candidate": decision.get("candidate"), "selection_disclosure": decision.get("selection_disclosure"),
           **({"hydrogen_counter": decision["hydrogen_counter"]} if decision.get("hydrogen_counter") else {}),
           "execution_mode": mode,
           "selected_route": (task_sizing.INLINE_ROUTE if mode["mode"] == "inline" else decision.get("selected")),
           "selection_reason": (decision.get("selection_disclosure") or {}).get("reason"),
           "preferred_route": preferred, "fallback_routes": fallbacks,
           "size_decision": decision.get("size_decision")}
    for key in ("override", "launch", "benchmark_snapshot", "route_source", "fallbacks_taken", "audit_id",
                "route_authority", "route_change", "override_ceiling", "effort_inferred"):
        if decision.get(key):
            out[key] = decision[key]
    unknown = candidates.quota_unknown_record(decision.get("candidate"))
    if unknown and decision.get("candidate"):
        out["quota_unknown"] = unknown
    if (decision.get("planned") or {}).get("chooser") == "declared" or decision.get("declared") \
            or decision.get("override"):
        out["declared"] = True  # a deliberate route survives the next dispatch of the task
    link = decision.get("discovery_link")
    if link:
        record = decision.get("trial_record") or {}
        out["discovery"] = {"attempt_id": link["attempt_id"], "intent": "trial" if record else "none",
                            "blocked": link.get("blocked"), "probe_key": link["probe_key"],
                            "candidate": link["candidate"], "policy_digest": link["policy_digest"],
                            "reason": record.get("reason"), "fallback_route": record.get("fallback_route"),
                            "fallback": record.get("fallback")}
    return out


def note_route(con, run: dict, task: dict, decision: dict) -> None:
    """Record the effective route on the task before its agent runs (#426), and a
    `route.changed` event when it differs from what Office would have run:
    a fallback (quota, unavailable), `--reroute`, or an explicit `--as`/`--route`.
    Caller holds the transaction."""
    tid = task["id"]
    after = decision["selected"]
    norm = scoring.normalize_triple
    rec = state.recorded_route(task)
    recorded = routing.candidate_id(rec["candidate"]) if rec else None
    source = decision.get("route_source") or ("override" if decision.get("override") else "router")
    planned = decision.get("planned") or {}
    taken = decision.get("fallbacks_taken") or []
    why = "; ".join(f"{t['route']}: {t['reason']}" for t in taken)
    if denied := decision.get("denied_route"):
        before = denied["route"]
        change = (before, "denied", denied["reason"], "office")
    elif taken:
        before = planned.get("primary")
        kind = "quota" if any("quota" in t["reason"] for t in taken) else "unavailable"
        change = (before, kind, f"fallback: {why}", "office")
    elif decision.get("trial_record"):
        before = decision["trial_record"]["fallback_route"]
        change = (before, "trial", decision["trial_record"]["reason"], "office")
    elif source == "reroute":
        before = recorded or ((state.task_dispatches(con, run["id"], tid) or [{}])[-1].get("triple"))
        change = (before, "reroute", "rerouted from current evidence", "orchestrator")
    elif source in ("override", "orchestrator"):
        before = recorded or (_planned_slate(con, run, tid) or {}).get("primary")
        authority = decision.get("route_authority") or {}
        change = (before, "override" if source == "override" else "reroute",
                  authority.get("reason") or (decision.get("selection_disclosure") or {}).get("reason") or "route choice",
                  authority.get("actor") or "orchestrator")
    else:
        before, change = None, None
    if change and before and norm(before) != norm(after):
        state.record_route_change(con, run, tid, before, after, kind=change[1], reason=change[2], actor=change[3],
                                  extra=({"quote": decision["route_authority"]["quote"]}
                                         if (decision.get("route_authority") or {}).get("quote") is not None else None))
        if taken:  # #1454: the planned route was out, the next allowed rung runs; the task never stops to ask
            state.emit(con, run, "route.fallback", f"{tid} fell back from {before} to {after}: {why}", task_id=tid,
                       payload={"before": before, "after": after, "reason": why, "kind": change[1]})
    sizing = task.get("descriptor") or {}
    decision["size_decision"] = {k: sizing.get(k) for k in
                                 ("task_size", "task_size_rationale", "profile", "profile_version")}
    payload = _route_payload(decision)
    ceiling = decision.get("override_ceiling") or _prior_override_ceiling(task)
    if ceiling:  # a reroute or relaunch never drops the user's quoted effort ceiling (#817)
        payload["override_ceiling"] = ceiling
    state.update_task(con, run["id"], tid, route_json=dumps(payload))


# ------------------------------------------------------------------ route discovery (#494)

TRIAL_OPEN = ("reserved", "launched")
PINNED_CHOOSERS = ("planner", "declared", "recorded")  # a route a person or an approved plan chose is never traded for a trial
_TRIAL_EVENTS = {"launched": "trial-launched", "launch-failed": "trial-launch-failed", "fell-back": "trial-fell-back",
                 "submitted": "trial-submitted", "abandoned": "trial-abandoned"}
_TRIAL_FROM = {"launched": ("reserved",), "launch-failed": TRIAL_OPEN, "abandoned": TRIAL_OPEN,
               "submitted": TRIAL_OPEN, "fell-back": ("launch-failed",)}


def _policy_digest(config: dict) -> str:
    return config.get(route_policy.DIGEST_KEY) or route_policy.policy_digest(config)


def _annotated(decision: dict, link: dict, *, blocked: str | None = None) -> dict:
    """`decision` with what discovery did to it: the audit's `discovery` block and the link the
    dispatch transaction records. Never a trial: a decision that carries a link without a
    `trial_record` dispatches its known-working route."""
    out = {k: v for k, v in decision.items() if k not in ("trial", "trial_record")}
    if link.get("attempt_id"):
        out["discovery_link"] = {**link, "intent": "none", "blocked": blocked}
    audit = out.get("routing")
    if audit:
        block = {**(audit.get("discovery") or {}), "intent": "none", "blocked": blocked}
        if link.get("attempt_id"):
            block.update(attempt_id=link["attempt_id"], candidate=link["candidate"], probe_key=link["probe_key"])
        out["routing"] = {**audit, "discovery": block}
    return out


def preflight_discovery(con, run: dict, task: dict, decision: dict, *, reroute: bool = False) -> dict:
    """D5 (#494): turn a `probe` intent into a trial or a known-working dispatch, before any lease,
    worktree claim or session exists. The attempt id is minted first, so the probe's events exist before
    a dispatch row does. `route_probe.ensure` reserves atomically and then probes (outside any
    transaction). The route is then decided again with the attempt's handle, and only that recomputed
    decision is used: a probe that failed or was refused, or a quota, permission or fingerprint that
    changed since, comes back as a route without a trial, and that route is dispatched."""
    disc = decision.get("discovery") or {}
    if decision.get("status") != "selected" or disc.get("intent") != "probe":
        return decision
    candidate = next((c for c in (decision.get("request") or {}).get("candidates") or []
                      if routing.candidate_id(c) == disc.get("candidate")), None)
    if (decision.get("planned") or {}).get("chooser") in PINNED_CHOOSERS or candidate is None:
        return _annotated(decision, {}, blocked="pinned-route" if candidate else "candidate-gone")
    config = state.pinned_config(run)
    link = {"attempt_id": route_policy.new_attempt_id(), "candidate": disc["candidate"],
            "probe_key": disc.get("probe_key"), "policy_digest": _policy_digest(config), "primary": decision["selected"]}
    context = {"origin": "preflight", "role": "executor", "task_id": task["id"],
               "reason": f"discovery: untried route {link['candidate']} drawn for an exact probe; "
                         f"{decision['selected']} stays the known-working fallback",
               "primary_route": decision["selected"], "fallback_route": decision["selected"]}
    try:
        outcome = route_probe.ensure(con, run, candidate, attempt_id=link["attempt_id"], context=context)
        if isinstance(outcome, route_probe.Refused):
            return _annotated(decision, link, blocked=outcome.reason)
        handle = {"candidate": link["candidate"], "probe_key": link["probe_key"], "reservation_id": link["attempt_id"],
                  "attempt_id": link["attempt_id"]}
        fresh = planned_route(con, run, task, reroute=reroute, discovery_input=handle)
        block = fresh.get("discovery") or {}
        if fresh.get("status") != "selected" or block.get("intent") != "trial":
            return _annotated(fresh, link, blocked=block.get("blocked") or "no-trial")
        fallback = planned_route(con, run, task, reroute=reroute, exclude={link["candidate"]})
    except Refused as refused:
        if refused.category == "policy-unreadable":  # nothing is offered while a denial cannot be ruled out
            raise
        return _annotated(decision, link, blocked=f"probe-error: {type(refused).__name__}")
    except Exception as exc:  # discovery never costs the dispatch: the known-working decision stands
        return _annotated(decision, link, blocked=f"probe-error: {type(exc).__name__}")
    if fallback.get("status") != "selected":
        return _annotated(fallback, link, blocked="no-fallback")
    reason = (f"discovery trial: a fresh exact conformance probe passed for {link['candidate']} (attempt "
              f"{link['attempt_id']}); falls back to known-working {fallback['selected']}")
    return {**fresh, "discovery_link": {**link, "intent": "trial", "blocked": None},
            "trial": {"fallback": fallback, "reason": reason}}


def settle_discovery(con, run: dict, task: dict, decision: dict, *, launching: bool) -> dict:
    """Atomically settle discovery and book an eligible Hydrogen or Helium opportunity.

    A general discovered route cannot reserve Hydrogen or Helium without the independent
    safety gate, a genuine exact probe receipt and an existing same-size fallback.
    The append-only 20-opportunity ledger is written under the same writer lock
    as the dispatch, so parallel Office processes cannot both take the last slot.
    """
    from office import hydrogen_trials
    config = state.pinned_config(run)
    trial = decision.get("trial")
    manual = (decision.get("route_source") in ("override", "orchestrator")
              or bool(decision.get("override"))
              or bool((decision.get("route_authority") or {}).get("quote")))
    eligible = bool(launching and not manual and decision.get("status") == "selected"
                    and (decision.get("execution_mode") or {}).get("mode") != "inline"
                    and hydrogen_trials.run_safe(config, run, task))
    blocked = None
    gated = hydrogen_trials.gated_model(decision.get("candidate"))
    if trial:
        fallback, link = trial["fallback"], decision["discovery_link"]
        blocked = "not-launching" if not launching else _trial_blocked(con, run, decision, fallback, task)
        if not blocked and gated:
            blocked = hydrogen_trials.trial_refusal(con, run, task, decision["candidate"], fallback, config)
    # A trial is a separate admission path. Even if a future catalog switches
    # Hydrogen or Helium to dispatchable, it must never launch through ordinary scoring.
    elif gated and not manual and not (decision.get("candidate") or {}).get("hydrogen_user_allow"):
        raise Refused(hydrogen_trials.code(gated, "trial-required"),
                      f"automatic {hydrogen_trials.label(gated)} requires an atomic qualified trial reservation")
    reservation = None
    canary = (decision.get("hydrogen_canary") if eligible and not trial and gated
              and (decision.get("candidate") or {}).get("hydrogen_user_allow") else None)
    if canary:
        # #1168: the S canary books its own append-only row; the budget is re-checked under this lock.
        reservation = hydrogen_trials.book_canary(con, run["id"], task["id"], decision.get("selected"),
                                                  hydrogen_trials.live_budget(run), gated)
        return {**decision, "hydrogen_counter": reservation}
    if eligible:
        wants_gated = bool(trial and not blocked and gated)
        chosen = trial["fallback"]["selected"] if trial and blocked else decision.get("selected")
        reservation = hydrogen_trials.book(con, run["id"], task["id"], chosen, experiment=wants_gated,
                                            fallback_route=trial["fallback"]["selected"] if trial else None,
                                            model=gated if trial else None)
        if wants_gated and not reservation["experimental"]:
            blocked = reservation["blocked"] or hydrogen_trials.code(gated, "cap")
    if blocked:
        changed = _annotated(trial["fallback"], decision["discovery_link"], blocked=blocked)
        return {**changed, **({"hydrogen_counter": reservation} if reservation else {})}
    if not trial:
        return {**decision, **({"hydrogen_counter": reservation} if reservation else {})}
    record = {"id": link["attempt_id"], "route": link["candidate"], "probe_key": link["probe_key"],
              "fallback_route": fallback["selected"], "policy_digest": link["policy_digest"],
              "reason": trial["reason"], "fallback": _route_payload(fallback)}
    return {**{k: v for k, v in decision.items() if k != "trial"}, "trial_record": record,
            **({"hydrogen_counter": reservation} if reservation else {})}


def _known_working(con, cand: dict) -> bool:
    """An available, factual invocation is a fallback; legacy trust is not a gate.

    The fallback already passed role capability and task gates when selected.
    A candidate with a pending/failed probe is not an available invocation.
    """
    return cand.get("route_status", "available") == "available"


def _trial_blocked(con, run: dict, decision: dict, fallback: dict, task: dict | None = None) -> str | None:
    """Why no trial may be reserved now (a routing `blocked` token), or None."""
    config = state.pinned_config(run)
    settings = route_policy.discovery_settings(config)
    cand, link = decision["candidate"], decision["discovery_link"]
    risk = run.get("risk") or {}
    if not (settings["enabled"] and "executor" in settings["roles"]):
        return "discovery-disabled"
    if route_policy.trial_risk_blocked(
            settings, risk, task_sizing.planner_declared((task or {}).get("descriptor"))):
        return "risk"
    alloc = route_probe.allocation(con, run["id"], settings)
    if alloc["trials"]["used"] >= alloc["trials"]["max"]:
        return "trial-cap"
    if alloc["rolling"]["used"] >= alloc["rolling"]["max"]:
        return "rolling-cap"
    if route_probe._quota_refusal(cand, config, "executor"):
        return "quota-reserve"
    probe = route_probe.status(con, cand)
    if not probe or probe.get("result") != "pass" or cand.get("probe_key") != link["probe_key"]:
        return "probe-stale"
    from office import candidates as candidate_builder
    policies = candidate_builder.required_user_policies(run.get("repo_root"))
    size = ((task or {}).get("descriptor") or {}).get("task_size")
    if route_policy.effective_role_state(cand, "executor", policies, size)["state"] == "deny":
        return "role-deny"
    # No trial without a known-working fallback on record, whoever launched this dispatch.
    if (fallback.get("status") != "selected" or not fallback.get("candidate")
            or routing.candidate_id(fallback["candidate"]) == link["candidate"]
            or not _known_working(con, fallback["candidate"])
            or route_policy.effective_role_state(fallback["candidate"], "executor", policies, size)["state"] == "deny"):
        return "no-fallback"
    return None


def _discovery_event(con, kind: str, attempt_id: str, *, origin: str, run_id: str, task_id: str | None,
                     dispatch_id: str | None, reason: str, outcome: str | None = None, detail: str | None = None,
                     primary: str | None = None, fallback: str | None = None) -> None:
    """Append one immutable event to an attempt, in the caller's transaction. Identity (fingerprint,
    candidate, probe key, policy digest) is read off the attempt's own earlier events; no event is updated."""
    base = con.execute("SELECT * FROM route_discovery_events WHERE attempt_id=? ORDER BY seq DESC LIMIT 1",
                       (attempt_id,)).fetchone()
    if base is None:
        return
    run = state.get_run(con, run_id)
    settings = route_policy.discovery_settings(state.pinned_config(run))
    route_policy.record_event(
        con, kind=kind, attempt_id=attempt_id, origin=origin, policy_digest=base["policy_digest"],
        probe_key=base["probe_key"], reason=reason, run_id=run_id, plan_version=run.get("plan_version"),
        task_id=task_id, dispatch_id=dispatch_id, role="executor", fingerprint_json=base["fingerprint_json"],
        candidate_route=base["candidate_route"], primary_route=primary or base["primary_route"],
        fallback_route=fallback or base["fallback_route"], probe_freshness=base["probe_freshness"],
        allocation_json=route_probe.allocation(con, run_id, settings), outcome=outcome, detail=detail)


def record_discovery(con, run: dict, task: dict, decision: dict, dispatch_id: str) -> None:
    """In the dispatch transaction, right after the dispatch row: `dispatch-linked` names the dispatch an
    attempt ended in (the fallback's, after a failed or refused probe), and a trial adds its `route_trials`
    row and `trial-reserved`. Earlier events are never touched. Caller holds the transaction."""
    link = decision.get("discovery_link")
    if not link:
        return
    record = decision.get("trial_record")
    tid = task["id"]
    now = now_iso()
    if record:
        con.execute("INSERT INTO route_trials(id, run_id, task_id, dispatch_id, role, route, probe_key, fallback_route, "
                    "policy_digest, reason, status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (record["id"], run["id"], tid, dispatch_id, "executor", record["route"], record["probe_key"],
                     record["fallback_route"], record["policy_digest"], record["reason"], "reserved", now, now))
    dispatched = decision.get("selected")
    detail = (record["reason"] if record else
              f"no trial: {link.get('blocked') or 'none'}; dispatched known-working {dispatched}")
    _discovery_event(con, "dispatch-linked", link["attempt_id"], origin="dispatch", run_id=run["id"], task_id=tid,
                     dispatch_id=dispatch_id, reason=f"attempt linked to dispatch {dispatch_id}",
                     outcome="trial" if record else "fallback", detail=detail, primary=link.get("primary"),
                     fallback=record["fallback_route"] if record else dispatched)
    if record:
        _discovery_event(con, "trial-reserved", link["attempt_id"], origin="dispatch", run_id=run["id"], task_id=tid,
                         dispatch_id=dispatch_id, reason=record["reason"], outcome="reserved", detail=record["reason"],
                         primary=link.get("primary"), fallback=record["fallback_route"])


def open_trial(con, dispatch_id: str | None) -> dict | None:
    """The live trial this dispatch is, or None (an ordinary dispatch, or a trial already settled)."""
    row = con.execute(f"SELECT * FROM route_trials WHERE dispatch_id=? AND status IN ({','.join('?' * len(TRIAL_OPEN))})",
                      (dispatch_id, *TRIAL_OPEN)).fetchone() if dispatch_id else None
    return dict(row) if row else None


def set_trial_status(con, trial: dict, status: str, *, origin: str = "dispatch", detail: str = "",
                     outcome: dict | None = None, dispatch_id: str | None = None) -> bool:
    """Move a trial to `status` and append its `trial-*` event in the same transaction. A trial that is not
    in a state this move is allowed from is left alone (False): every status change happens once."""
    cur = con.execute(f"UPDATE route_trials SET status=?, outcome=COALESCE(?, outcome), updated_at=? WHERE id=? "
                      f"AND status IN ({','.join('?' * len(_TRIAL_FROM[status]))})",
                      (status, dumps(outcome) if outcome is not None else None, now_iso(), trial["id"],
                       *_TRIAL_FROM[status]))
    if cur.rowcount != 1:
        return False
    _discovery_event(con, _TRIAL_EVENTS[status], trial["id"], origin=origin, run_id=trial["run_id"],
                     task_id=trial["task_id"], dispatch_id=dispatch_id or trial["dispatch_id"],
                     reason=detail or f"trial {status}", outcome=status, detail=detail or None,
                     fallback=trial["fallback_route"])
    return True


def trial_submitted(con, dispatch_id: str) -> bool:
    """A trial dispatch's revision exists. Caller holds the transaction."""
    trial = open_trial(con, dispatch_id)
    return bool(trial) and set_trial_status(con, trial, "submitted", detail="a revision was submitted")


def abandon_trial(con, dispatch_id: str, why: str) -> bool:
    """A trial that ends without a revision and without a recovery (revoked, re-routed by the user, ended
    on a question). Caller holds the transaction."""
    trial = open_trial(con, dispatch_id)
    return bool(trial) and set_trial_status(con, trial, "abandoned", detail=why)


def _trial_launched(con, dispatch_id: str) -> None:
    trial = con.execute("SELECT * FROM route_trials WHERE dispatch_id=? AND status='reserved'", (dispatch_id,)).fetchone()
    if trial:
        set_trial_status(con, dict(trial), "launched", detail="the dispatch's agent was launched")


def launch_instructions(run: dict, d: dict, *, output: str | None = None) -> list[str]:
    """Where a dispatch's brief and identity live, and the herdr commands that
    start any agent on it by hand (SKILL.md "Herdr agents"). `output` makes it
    a reviewer's: it writes its review there instead of submitting."""
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    wt = d.get("worktree") or str(ddir)
    name = herdr_agent_name(d["id"])
    cli = ((d.get("route") or {}).get("launch") or {}).get("cli")
    if cli:
        argv = shlex.split(cli)
        kind, args = Path(argv[0]).name, argv[1:]
    else:
        adapter = adapters.load_all().get(d.get("adapter_id") or "")
        kind_name = "worker" if output is None else "reviewer"
        inter = adapters.interactive_argv(adapter, kind_name, model=d.get("model") or "",
                                          effort=d.get("effort") or "none", cwd=Path(wt),
                                          output=Path(output) if output else None,
                                          session_id=_assigned_session(d)) if adapter and d.get("model") else None
        if inter is None and adapter and d.get("model") and adapters.profile(adapter, kind_name):
            # No pane-hosted form: show the recorded headless invocation instead
            # of a bare executable, which would run on the harness's default
            # model with none of the pinned trust flags.
            try:
                headless, _ = adapters.build_argv(adapter, kind_name, model=d.get("model") or "",
                                                  effort=d.get("effort") or "none", cwd=Path(wt),
                                                  output=Path(output) if output else None,
                                                  session_id=_assigned_session(d))
            except adapters.AdapterError:
                headless = None
            if headless:
                inter = (headless[1:], d.get("harness") or "<kind>")
        kind, args = (inter[1], inter[0]) if inter else (d.get("harness") or "<kind>", [])
    if output is None:
        pointer = (f"Read and carry out the brief at {ddir / 'brief.md'} exactly. "
                   "When the work and its checks are complete, run: office submit")
    else:
        pointer = (review_submit.pointer(output, prompt_file=ddir / "brief.md") if output else "")
    return [f"brief: {ddir / 'brief.md'}", f"env: {ddir / 'agent.env'}", f"worktree: {wt}",
            *([f"output: {output}"] if output else []),
            f"herdr: herdr pane run <pane> {shlex.quote('. ' + str(ddir / 'agent.env') + ' && cd ' + wt)}",
            "       (a new pane's shell drops a line sent before it is ready: confirm it ran with `herdr pane read`, "
            "else clear the line with `herdr pane send-keys <pane> ctrl+u` and run it again)",
            f"       herdr agent start {name} --kind {kind} --pane <pane> -- {shlex.join(args)}".rstrip(),
            "       (wait until `herdr pane get <pane>` shows the agent and its UI is up; answer a codex "
            "'Trust this folder?' with Enter; send the pointer with `agent prompt`, never `pane run`)",
            f"       herdr agent prompt {name} {shlex.quote(pointer)}"]


def _base_for(con, run: dict, task: dict, graph: dict, stack_after: str | None, *, queued: bool = False,
              parents: list | None = None, rows: state.TaskRows | None = None) -> str | None:
    """Base commit: the run base, or one commit combining every dependency revision this task builds on.

    Each dependency contributes its accepted revision. One with none is not used silently: only the
    `stack_after` holder released while submitted (#398) and a v3.1 run (a dependant may start on a
    submitted revision, Q16) build on its current one, and the brief names that revision unaccepted.
    A dependency with no revision at all refuses. Heads that are ancestors of another drop out and the
    rest combine; heads that conflict refuse naming both tasks and the paths (#489). `queued` is a task
    that only waits for its holder: its base is computed when it starts, so only the existence check runs.
    `parents` receives {"task", "revision", "commit", "accepted"} for each dependency used."""
    from office import integration
    heads = []
    for dep in dict.fromkeys([*task["depends"], *([stack_after] if stack_after else [])]):
        d = state.read_task(con, run["id"], dep, rows) or {}
        rev_id = d.get("accepted_revision_id")
        accepted = bool(rev_id)
        if not accepted and (queued or dep == stack_after or contract.of(run) == contract.LEGACY):
            rev_id = d.get("current_revision_id")
        if not rev_id:
            if dep == stack_after:
                continue
            if d.get("current_revision_id"):
                raise Refused("dependency-not-ready", f"{task['id']} depends on {dep}, which is {d['status']} on "
                              f"{d['current_revision_id']} and not accepted; a base must not carry unreviewed work",
                              scope=task["id"], next_step=f"wait for {dep} to be accepted, or office dispatch {dep} "
                                                          f"{task['id']} (stacked)")
            raise Refused("dependency-not-ready", f"{task['id']} depends on {dep}, which has no submitted revision",
                          scope=task["id"], next_step=f"dispatch {dep} first, or office dispatch {dep} {task['id']} (stacked)")
        sha = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (rev_id,)).fetchone()["commit_sha"]
        heads.append({"task": dep, "revision": rev_id, "commit": sha, "accepted": accepted})
    if queued:
        return None
    if parents is not None:
        parents.extend(heads)
    # A run whose integration moved onto a newer default branch must not
    # spawn new executor work from its original, now-stale base (#580).
    onto = integration.compose_base(run)
    if not heads:
        return onto
    parents_for_base = [(h["task"], h["commit"]) for h in heads]
    if onto != run["base_sha"]:
        parents_for_base.insert(0, ("rebased default branch", onto))
    try:
        return integration.combine(run, parents_for_base, shared={
            h["task"]: integration.shared_paths(state.read_task(con, run["id"], h["task"], rows))
            for h in heads})
    except integration.CombineConflict as exc:
        raise Refused("dependency-conflict", f"{task['id']} cannot build on both {exc.left} and {exc.right}: their "
                      f"accepted revisions conflict on {', '.join(exc.paths[:6])}", scope=task["id"],
                      preserved="both tasks' revisions",
                      next_step=f"amend the plan so {exc.left} and {exc.right} do not edit the same lines, or "
                                f"depend {task['id']} on one of them") from exc


# ------------------------------------------------------------------ launch request

def cli_harness(cli: str | None) -> str | None:
    """The known harness a `--cli` argv launches: its executable matched against adapter ids,
    adapter executables and Herdr kinds. None when the argv names no known harness."""
    try:
        argv = shlex.split(cli or "")
    except ValueError:
        return None
    if not argv:
        return None
    exe = Path(argv[0]).name
    for aid, adapter in adapters.load_all().items():
        kinds = {p.get("herdr_kind") for p in (adapter.get("office_profiles") or {}).values() if isinstance(p, dict)}
        if exe in {aid, Path(adapters.executable(adapter) or "").name, *kinds} - {""}:
            return aid
    return None


# A delivery whose amendment is not a requirements change. A requirements delta is not in the contract, so only a
# requirements delivery may carry one: the others leave it queued, and a relaunch never supersedes it (#1085).
NOT_REQUIREMENTS_DELIVERY = ("NOT EXISTS (SELECT 1 FROM amendments a WHERE a.run_id=deliveries.run_id "
                             "AND a.class='requirements' AND a.id=substr(deliveries.run_id, 1, 8) || ':' || deliveries.amendment_id)")


def request_launch(con, run: dict, task_id: str, *, role: str, decision: dict | None = None,
                   base: str | None = None, extra: dict | None = None, fix_of: str | None = None,
                   replaces: str | None = None, rows: state.TaskRows | None = None) -> str:
    """Create the dispatch row, lease and launch job. Caller holds the tx.

    Routing for executors happens before the transaction; planner and fix
    rounds route here from pinned state because they have no orchestrator turn.
    A caller that passes `rows` read them inside the transaction.
    """
    task = state.read_task(con, run["id"], task_id, rows)
    if role in ("executor", "planner"):
        from office import gates
        live = gates.live_task_session(con, run["id"], task_id, exclude=replaces)
        if live:
            # One session per worktree: amend, rerun and relaunch all come through here.
            raise Refused("planner-live" if role == "planner" else "worker-live",
                          f"{task_id} still has a live {role} ({live})", scope=task_id,
                          next_step=f'office prompt {task_id} -- "<message>" to reach it, or office revoke {task_id} '
                                    "to end it first")
    prior = None
    if task.get("current_dispatch_id"):
        prior = state.get_dispatch(con, task["current_dispatch_id"])
    if decision is None:
        if prior and prior.get("route"):
            decision = {**prior["route"], "status": "selected", "selected": prior.get("triple")}
        elif task.get("route_json"):
            s = json.loads(task["route_json"])
            decision = {**s, "status": "selected", "selected": routing.candidate_id(s["candidate"])}
    if decision is None:
        raise Refused("no-route", f"{task_id}: no route recorded for relaunch", scope=task_id)
    if role == "executor" and lane_repair.is_repair(task) and not base and not (prior or {}).get("base_commit"):
        raise Refused("repair-start-missing", f"{task_id} has no start commit; a lane repair never starts from the run "
                      "base", scope=task_id, next_step=f"office dispatch {task_id}")
    if role == "executor" and not decision.get("_qualified"):
        decision = qualify_recorded_route(con, run, task, decision)
        _record_routing(con, run, decision, rows=rows)
        note_route(con, run, task, decision)
        task = state.read_task(con, run["id"], task_id, rows)  # note_route wrote it
    cand = decision["candidate"]
    # A --cli override runs its own argv: record the harness that executable is, not the routed one.
    executing = cli_harness((decision.get("launch") or {}).get("cli")) or cand["harness"]
    dispatch_id = "D" + uuid.uuid4().hex[:8]
    lease = acquire_lease(con, run, task, dispatch_id, role, rows=rows)
    executor = role == "executor"
    # Evidence links: the executor this one replaces (same run and task only), and the task's
    # first executor, recorded once and left NULL on a task whose earlier executors predate it.
    predecessor = prior["id"] if (executor and prior and prior["run_id"] == run["id"] and prior["task_id"] == task_id
                                  and prior["role"] == "executor") else None
    first = executor and not con.execute(
        "SELECT 1 FROM dispatches WHERE run_id=? AND task_id=? AND role='executor'", (run["id"], task_id)).fetchone()
    worktree = prior["worktree"] if prior and prior.get("worktree") else str(paths.worktrees_dir() / run["id"][:8] / task_id)
    branch = prior["branch"] if prior and prior.get("branch") else f"office/{run['id'][:8]}/{task_id}"
    applied = task["contract_version"] if role != "planner" else run["plan_version"]
    con.execute(
        "INSERT INTO dispatches(id, run_id, role, holder_id, triple, invocation_model_id, selection_reason, task_shape, "
        "started_at, task_id, kind, office_version, status, worktree, branch, base_commit, lease_id, harness, model, effort, "
        "adapter_id, applied_plan_version, route_json, size_class, predecessor_dispatch_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (dispatch_id, run["id"], role, dispatch_id, routing.candidate_id(cand), cand.get("invocation_model_id"),
         (decision.get("selection_disclosure") or {}).get("reason"), run.get("playbook"), now_iso(), task_id, role,
         version.current(), "launching", worktree, branch, base or (prior or {}).get("base_commit") or run["base_sha"],
         lease["id"], executing, cand.get("invocation_model_id"), cand.get("effort"),
         executing if executing != cand["harness"] else cand.get("adapter_id"), applied, dumps(_route_payload(decision)),
         state.task_size(task), predecessor))
    if task.get("descriptor"):
        con.execute("UPDATE dispatches SET descriptor_json=? WHERE id=?",
                    (dumps(task["descriptor"]), dispatch_id))
    if decision.get("override") or decision.get("launch"):
        authority = decision.get("route_authority") or {}
        quote = authority.get("quote") or (decision.get("route_change") or {}).get("quote")
        con.execute("UPDATE dispatches SET override_json=? WHERE id=?",
                    (dumps({"by": authority.get("actor") or ("user" if quote else "orchestrator"),
                            "declared": bool(decision.get("override")), "triple": routing.candidate_id(cand),
                            **({"quote": quote} if quote else {}),
                            **(decision.get("launch") or {})}), dispatch_id))
    # This session starts from the current contract, so an amendment still
    # waiting on an earlier session of the task is already in its brief; left
    # queued, it would hold the new revision at amendment_pending (and its ack
    # would be refused as the wrong holder). A requirements delta is not in the
    # contract, so it is never superseded here: it reaches this brief only as a
    # delivery, and the transfer below hands it over (#1085).
    con.execute("UPDATE deliveries SET status='superseded', superseded_by='relaunch' WHERE run_id=? AND task_id=? "
                f"AND status IN ('queued','delivered') AND dispatch_id IS NOT ? AND target_version<=? AND {NOT_REQUIREMENTS_DELIVERY}",
                (run["id"], task_id, dispatch_id, applied))
    # A newer amendment (a requirements change can target a plan version past
    # the task contract) is not in this brief: hand it to this session, or no
    # session could ever ack it and every submit would stay amendment_pending.
    con.execute("UPDATE deliveries SET dispatch_id=?, status='queued' WHERE run_id=? AND task_id=? "
                "AND status IN ('queued','delivered') AND dispatch_id IS NOT ?",
                (dispatch_id, run["id"], task_id, dispatch_id))
    state.update_task(con, run["id"], task_id, status="launching", current_dispatch_id=dispatch_id,
                      pause_reason=None, stack_after=None,
                      **({"first_executor_dispatch_id": dispatch_id} if first else {}))
    payload = {"dispatch_id": dispatch_id, "task_id": task_id, "role": role, "fix_of": fix_of,
               **(decision.get("launch") or {}), **(extra or {})}
    state.enqueue(con, run, "launch_agent", payload, dedup_key=f"launch:{dispatch_id}", max_attempts=2)
    return dispatch_id


def lease_dormant(con, run_id: str, row) -> bool:
    """A task lease that holds no scope: its task has no live or launching session (the
    worker submitted and ended, an ack-only session ended, an accepted task was reopened
    and its session is gone). Nothing edits the task's files, so an overlapping task may
    run (#398, #307). The lease row stays: a relaunch of the task supersedes it, and that
    relaunch is refused while the overlapping task's session is live. A planner lease, a
    lease with no task, and a task Office still shows running or launching keep holding."""
    if row["role"] == "planner" or not row["task_id"]:
        return False
    task = state.get_task(con, run_id, row["task_id"])
    if task is None or task["role"] == "planner" or task["status"] in ("running", "launching"):
        return False
    from office import gates
    return gates.live_task_session(con, run_id, row["task_id"]) is None


def revoked_without_live_lease(con, run_id: str, task_id: str) -> bool:
    """True when the task's newest lease is revoked (any reason: `revoke_reason` is free text and is not read) and no
    session of the task is live. Such a task has no session on purpose: relaunching it takes a fresh lease on its
    scope and blocks overlapping tasks (#1085)."""
    row = con.execute("SELECT revoked_at FROM leases WHERE run_id=? AND task_id=? "
                      "ORDER BY fencing DESC NULLS LAST LIMIT 1", (run_id, task_id)).fetchone()
    if row is None or row["revoked_at"] is None:
        return False
    from office import gates
    return gates.live_task_session(con, run_id, task_id) is None


def scope_holder(con, run: dict, task: dict, *, rows: state.TaskRows | None = None) -> str | None:
    """The task whose live session holds a scope overlapping `task`'s, or None. Read-only."""
    for row in con.execute("SELECT * FROM leases WHERE run_id=? AND released_at IS NULL AND revoked_at IS NULL "
                           "AND task_id IS NOT ?", (run["id"], task["id"])).fetchall():
        other = state.read_task(con, run["id"], row["task_id"], rows) if row["task_id"] else None
        other_scope = other["scope"] if other else json.loads(row["scope"] or "[]")
        if planfile.scopes_overlap(task["scope"], other_scope) and not lease_dormant(con, run["id"], row):
            return row["task_id"] or row["holder_id"]
    return None


def acquire_lease(con, run: dict, task: dict, holder: str, role: str, *, rows: state.TaskRows | None = None) -> dict:
    """One fenced lease per task scope. Overlapping live scopes are refused; a dormant
    lease (no live session of its task) does not hold its scope."""
    now = datetime.now(timezone.utc)
    other = scope_holder(con, run, task, rows=rows)
    if other:
        raise Refused("scope-held", f"{task['id']} scope overlaps {other}, which holds a live lease",
                      scope=task["id"], preserved="both tasks' work",
                      next_step=f"wait for {other}'s session to end (submit, accept, or office revoke {other}), "
                                f"or office dispatch {other} {task['id']} (stacked)")
    for row in con.execute("SELECT id FROM leases WHERE run_id=? AND task_id=? AND released_at IS NULL "
                           "AND revoked_at IS NULL", (run["id"], task["id"])).fetchall():
        # Handing the task's lease to a new holder (fix round, relaunch):
        # revoke the old one so a late submit from it is fenced out.
        con.execute("UPDATE leases SET revoked_at=?, revoke_reason='superseded' WHERE id=?", (now.isoformat(), row["id"]))
    fencing = (con.execute("SELECT COALESCE(MAX(fencing),0) FROM leases WHERE run_id=?", (run["id"],)).fetchone()[0] or 0) + 1
    lease_id = "L" + uuid.uuid4().hex[:8]
    con.execute("INSERT INTO leases(id, run_id, role, scope, holder_id, acquired_at, expires_at, task_id, fencing, dispatch_id, renewed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (lease_id, run["id"], role, dumps(task["scope"]), holder, now.isoformat(),
                 (now + timedelta(seconds=LEASE_TTL_SECONDS)).isoformat(), task["id"], fencing, holder, now.isoformat()))
    con.execute("INSERT INTO ownership_events(id, run_id, role, scope, prior_holder, new_holder, event, created_at) "
                "VALUES(?,?,?,?,?,?,?,?)", (uuid.uuid4().hex, run["id"], role, task["id"], None, holder, "acquire", now.isoformat()))
    return {"id": lease_id, "fencing": fencing}


def live_lease(con, run_id: str, lease_id: str) -> dict | None:
    row = con.execute("SELECT * FROM leases WHERE id=? AND run_id=? AND released_at IS NULL AND revoked_at IS NULL",
                      (lease_id, run_id)).fetchone()
    return dict(row) if row else None


def renew_lease(con, lease_id: str) -> None:
    """Extend a lease. Submit calls this in the transaction that captures a revision, so it is also where a
    trial dispatch's first revision settles its trial as `submitted`."""
    now = datetime.now(timezone.utc)
    con.execute("UPDATE leases SET expires_at=?, renewed_at=? WHERE id=?",
                ((now + timedelta(seconds=LEASE_TTL_SECONDS)).isoformat(), now.isoformat(), lease_id))
    holder = con.execute("SELECT dispatch_id FROM leases WHERE id=?", (lease_id,)).fetchone()
    if holder and holder[0] and con.execute("SELECT 1 FROM revisions WHERE dispatch_id=?", (holder[0],)).fetchone():
        trial_submitted(con, holder[0])


def revoke(con, run: dict, target: str, reason: str) -> Result:
    """Revoke a task's lease, or end one dispatch (`D...`), or the composed
    result's reviews (`integration`)."""
    task_id = target.upper()
    if task_id == "INTEGRATION":
        return revoke_integration(con, run, reason)
    if state.get_task(con, run["id"], task_id) is None:
        did = target[:1].upper() + target[1:]
        d = state.get_dispatch(con, did)
        if d is not None and d["run_id"] == run["id"]:
            return revoke_dispatch(con, run, d, reason)
        raise Usage("unknown-task", f"no task, dispatch, or scope {target}",
                    next_step="office revoke <task id | dispatch id | integration>")
    return _revoke_task(con, run, task_id, reason)


# Pause reasons of a task reopened without a new revision for work that is still owed: a convergence RECHECK or
# APPROVED-cleanup fix (also open findings), a restack onto a re-accepted dependency, a hold on an amended one.
_REOPENED_FOR_WORK = ("RECHECK", "APPROVED cleanup", "restack:", "waiting for the amended")


def _demoted_by_amendment(con, run_id: str, task: dict, pending: list) -> bool:
    """True when `task` is accepted, or left accepted work only by an amendment delivery and the relaunch or
    refused submit that followed: `pending` (its deliveries past the accepted revision) is the evidence, so a task
    blocked for another reason has none, and it has no open task findings, no `_REOPENED_FOR_WORK` pause reason.
    A launch clears that reason, so `_merge_owed` reads a restack or rebase conflict from the run itself."""
    if task["status"] == "accepted":
        return True
    if not pending:
        return False
    if lane_repair.work_findings(con, {"id": run_id}, task) if lane_repair.is_repair(task) else con.execute(
            f"SELECT 1 FROM findings WHERE run_id=? AND task_id=? AND {contract.TASK_WORK_FINDINGS}",
            (run_id, task["id"])).fetchone():
        return False
    reason = task.get("pause_reason") or ""
    return not any(marker in reason for marker in _REOPENED_FOR_WORK)


def _merge_owed(con, run: dict, task_id: str) -> bool:
    """Whether the reopened task still has to merge a dependency's newer revision or a rebase conflict, whatever its pause
    reason says now. Runs git, so the caller asks before its write transaction."""
    from office import gates, rebase_carry
    task = state.get_task(con, run["id"], task_id)
    if task is None or task["status"] in ("accepted", "cancelled") or not task.get("accepted_revision_id"):
        return False
    return gates.has_superseded_dependency(con, run, task) or bool(rebase_carry.outstanding_repair(con, run, task_id))


_CONTRACT_FIELDS = ("scope", "depends", "interfaces", "accept", "checks", "visual", "title", "phases")


def _contract_owes_work(con, run_id: str, task_id: str, version: int) -> bool:
    """Whether the contract delivery of plan `version` leaves the task owed executor work (#1556). Only a task the
    delivery merely reached is restored: its own entry is unchanged and every changed task it builds on, directly or
    through another task, is a pure scope widening (nothing removed, no other contract field touched) whose added
    paths miss this task's scope. A changed interface, a narrowed or overlapping scope or a new or dropped task among
    those, and an unreadable plan, all stay owed, so a task is never restored on a guess. A changed task it does not
    build on owes it nothing, even when their scopes meet: this task's accepted work came first or stands beside it."""
    plan = state.get_plan(con, run_id, version)
    parent = state.get_plan(con, run_id, plan["parent_version"]) if plan and plan.get("parent_version") else None
    if plan is None or parent is None:
        return True
    old_tasks, new_tasks = ({t.get("id"): t for t in p["tasks"]} for p in (parent, plan))
    mine = new_tasks.get(task_id)
    if mine is None or old_tasks.get(task_id) is None:
        return True
    graphs = [{tid: t.get("depends") or [] for tid, t in tasks.items()} for tasks in (old_tasks, new_tasks)]
    for tid in old_tasks.keys() | new_tasks.keys():
        if tid != task_id and not any(task_id in planfile.dependants(graph, tid) for graph in graphs):
            continue
        old, new = old_tasks.get(tid), new_tasks.get(tid)
        if old is None or new is None:
            return True
        if all(old.get(k) == new.get(k) for k in _CONTRACT_FIELDS):
            continue
        if tid == task_id:
            return True
        old_scope, new_scope = old.get("scope") or [], new.get("scope") or []
        added = [p for p in new_scope if p not in old_scope]
        if (any(p not in new_scope for p in old_scope)
                or any(old.get(k) != new.get(k) for k in _CONTRACT_FIELDS if k != "scope")
                or planfile.scopes_overlap(added, mine.get("scope") or [])):
            return True
    return False


def _revoke_standing(con, run_id: str, task: dict, merge_owed: bool = False) -> tuple[str | None, str | None, list[str], list[str]]:
    """How a revoke leaves a task: (status to set or None to keep it, pause_reason, unapplied ordinary
    amendment ids, contract-class amendment ids that block keeping it accepted).

    A task whose current revision is its accepted revision stays accepted: revoking a worker that only held the
    lease (an amendment relaunch whose submit was refused, an ack-only session) does not undo accepted work.
    Revision identity decides, not status, because `amend._deliver` already demoted the task and a refused submit
    already blocked it. A version bump for prose alone does not demote, and checks-only edits are re-gated.
    Structured acceptance or ownership changes still need executor work, even for an ordinary amendment;
    they and unapplied contract-class amendments leave changes_required naming the amendment.
    A contract amendment owes work only when it changed this task or one it builds on, and not when it just widened
    that one's scope without touching the interfaces or this task's scope (`_contract_owes_work`), so one scope
    widening never costs every dependant a relaunch (#1556).
    A delivery with no amendments row (a planner revision delivered under `P<version>`) is always owed.
    A task that is not accepted now is restored only when an amendment delivery alone demoted it (`_demoted_by_amendment`):
    a task with no such delivery was blocked or paused for something else, open blocking findings (a convergence
    RECHECK, an APPROVED-cleanup fix), a restack or a hold reopened it without a new revision, and that work is still
    owed. A cancelled task keeps its status."""
    if task["status"] == "cancelled":
        return None, None, [], []
    rev_id = task.get("accepted_revision_id")
    rev = con.execute("SELECT applied_version FROM revisions WHERE id=?", (rev_id,)).fetchone() if rev_id else None
    if rev is None or rev_id != task.get("current_revision_id"):
        return "paused", None, [], []
    pending = con.execute("SELECT d.amendment_id, d.target_version, a.class AS class, a.structured_json "
                          "FROM deliveries d "
                          "LEFT JOIN amendments a ON a.run_id=d.run_id AND a.id=substr(d.run_id, 1, 8) || ':' || d.amendment_id "
                          "WHERE d.run_id=? AND d.task_id=? AND d.target_version>? ORDER BY d.target_version",
                          (run_id, task["id"], rev["applied_version"] or 0)).fetchall()
    if merge_owed or not _demoted_by_amendment(con, run_id, task, pending):
        return "paused", None, [], []
    def owes_work(row):
        if row["class"] == "contract":
            return _contract_owes_work(con, run_id, task["id"], row["target_version"])
        if row["class"] != "ordinary":
            return True  # no amendments row, requirements and any other class: the executor still owes the work
        edit = (loads(row["structured_json"], {}).get("changed") or {}).get(task["id"]) or {}
        before, after = edit.get("before") or {}, edit.get("after") or {}
        # Checks-only amendments are independently re-gated; new acceptance or
        # ownership work needs a new accepted revision before revoke can restore it.
        return any(before.get(k) != after.get(k) for k in ("scope", "depends", "interfaces", "accept"))

    contract = list(dict.fromkeys(r["amendment_id"] for r in pending if owes_work(r)))
    ordinary = [i for i in dict.fromkeys(r["amendment_id"] for r in pending) if i not in contract]
    if contract:
        return "changes_required", f"amended by {', '.join(contract)}", ordinary, contract
    return "accepted", None, ordinary, []


def _revoke_task(con, run: dict, task_id: str, reason: str, only: str | None = None) -> Result:
    """Revoke the task's lease and stop its live dispatches; `only` (a revoked
    dispatch id) stops that one and leaves any other live session alone. An accepted task whose accepted
    revision is still current stays accepted and its lease is released instead (`_revoke_standing`)."""
    merge_owed = _merge_owed(con, run, task_id)
    with db.transaction(con, run["id"]):
        task = state.get_task(con, run["id"], task_id)
        if task is None:
            raise Usage("unknown-task", f"no task {task_id}")
        status, pause_reason, unapplied, contract_ids = _revoke_standing(con, run["id"], task, merge_owed)
        kept = status == "accepted"
        now = now_iso()
        if kept:
            con.execute("UPDATE leases SET released_at=? WHERE run_id=? AND task_id=? AND released_at IS NULL "
                        "AND revoked_at IS NULL", (now, run["id"], task_id))
        else:
            con.execute("UPDATE leases SET revoked_at=?, revoke_reason=? WHERE run_id=? AND task_id=? "
                        "AND released_at IS NULL AND revoked_at IS NULL", (now, reason, run["id"], task_id))
            # #1318: acceptance released the lease of a session that is still live (an external or orchestrator-inline
            # worker is not ended by acceptance). Revoking only unreleased leases left it uncounted as revoked, so
            # it stayed live and rerun/dispatch refused worker-live in a loop. Fence the live sessions' leases too.
            con.execute("UPDATE leases SET revoked_at=?, revoke_reason=? WHERE run_id=? AND task_id=? AND revoked_at IS NULL "
                        "AND id IN (SELECT lease_id FROM dispatches WHERE run_id=? AND task_id=? AND ended_at IS NULL "
                        "AND status IN ('launching','running') AND (CAST(? AS TEXT) IS NULL OR id=?))",
                        (now, reason, run["id"], task_id, run["id"], task_id, only, only))
        if status:
            state.update_task(con, run["id"], task_id, status=status,
                              pause_reason=pause_reason or (f"lease revoked: {reason}" if status == "paused" else None))
        state.emit(con, run, "lease.released" if kept else "lease.revoked",
                   f"{task_id} lease {'released' if kept else 'revoked'}", task_id=task_id)
    live = [dict(r) for r in con.execute("SELECT * FROM dispatches WHERE run_id=? AND task_id=? AND ended_at IS NULL "
                                         "AND status IN ('launching', 'running')", (run["id"], task_id)).fetchall()]
    notes: list[str] = []
    others = [d["id"] for d in live if only and d["id"] != only]
    targets = [d for d in live if not only or d["id"] == only]
    cancelled = [d["id"] for d in targets if _cancel_pending_launch(con, run, d, reason)]
    # Re-read: a launch may have recorded its launcher and pid since the snapshot.
    fresh = [state.get_dispatch(con, d["id"]) for d in targets if d["id"] not in cancelled]
    stopped = [d["id"] for d in fresh if stop_dispatch(run, d, notes=notes)]
    # #1318: an orchestrator-inline worker is the orchestrator itself, which is asking for the revoke: there is no
    # process to stop, so its end is recorded here and office rerun --fresh has an ended session to rerun.
    inline_ended = [d["id"] for d in fresh if d["id"] not in stopped and _end_inline(con, run, d, reason)]
    starting = [d["id"] for d in fresh if d["id"] not in stopped and d["status"] == "launching" and not d.get("launcher")]
    if kept:
        lines = [f"{task_id} stays accepted on {task['accepted_revision_id']} | lease released; later submits from its "
                 "holder are rejected"]
        if unapplied:
            lines.append(f"unapplied amendments: {', '.join(unapplied)}")
    else:
        lines = [f"{task_id} lease revoked | later submits from its holder are rejected"]
    if stopped:
        lines.append(f"stopped {', '.join(stopped)} (SIGTERM)")
    if cancelled:
        lines.append(f"cancelled {', '.join(cancelled)} before its agent started")
    if inline_ended:
        lines.append(f"ended {', '.join(inline_ended)} (orchestrator-inline: no process to stop)")
    if starting:
        lines.append(f"{', '.join(starting)} is starting its agent now; it is tracked once up: office revoke "
                     f"{task_id} again to stop it")
    if others:
        lines.append(f"left running: {', '.join(others)} (not the dispatch named; its lease is revoked too, so its "
                     f"submits are rejected; office revoke {task_id} ends it, and office rerun refuses until it ends)")
    lines += notes
    from office import rebase_carry
    rebase_carry.resume_removal_waits(con, run)  # a repair waiting on these files takes them before anything else can
    if kept:
        nxt = (f"no relaunch is needed to stay accepted; office rerun {task_id} --resume to apply {', '.join(unapplied)}"
               if unapplied else f"no relaunch is needed: {task_id} is accepted; office status")
    elif status == "changes_required":
        nxt = f"office rerun {task_id} --resume to apply {', '.join(contract_ids)}"
    elif status is None:
        nxt = "office status"
    else:
        nxt = f"office rerun {task_id} --fresh to relaunch" if task["role"] == "planner" else f"office dispatch {task_id} to relaunch"
    return Result(lines=lines, next=nxt)


def is_inline(d: dict) -> bool:
    """An orchestrator-inline dispatch (#809 R11): an external dispatch whose worker is the orchestrator."""
    return d.get("launcher") == "external" and loads(d.get("override_json"), {}).get("inline") is True


def _end_inline(con, run: dict, d: dict, reason: str) -> bool:
    """Record the end of a revoked orchestrator-inline dispatch (#1318). Other external sessions keep running:
    Office cannot stop them and their revoked lease already fences their submits."""
    if not is_inline(d) or d.get("ended_at") or d["status"] not in ("launching", "running"):
        return False
    with db.transaction(con, run["id"]):
        state.emit(con, run, REVOKED_KIND, f"{d['id']} {d['role']} revoked: {reason}", audience="runtime",
                   task_id=d.get("task_id"), dispatch_id=d["id"])
    _finish(d["id"], None, None, "revoked", 0.0, only_if_open=True)
    return bool(state.get_dispatch(con, d["id"]).get("ended_at"))


def relet_released_lease(con, run: dict, task: dict) -> str | None:
    """#1318: a task reopened after acceptance (a convergence RECHECK) whose current session is still live gets
    a fresh lease, so the fix it is told to submit is not refused as lease-lost. Acceptance released its lease;
    a revoked or superseded lease is never restored, and an overlapping live scope keeps it unleased (revoke and
    rerun then relaunch it). Returns the new lease id, or None. Caller holds the transaction."""
    d = state.get_dispatch(con, task.get("current_dispatch_id")) if task.get("current_dispatch_id") else None
    if not d or d.get("kind") != "executor" or not d.get("lease_id") or d.get("ended_at"):
        return None
    lease = con.execute("SELECT * FROM leases WHERE id=? AND run_id=?", (d["lease_id"], run["id"])).fetchone()
    if lease is None or lease["revoked_at"] or not lease["released_at"] or scope_holder(con, run, task):
        return None
    new = acquire_lease(con, run, task, d["id"], lease["role"])
    con.execute("UPDATE dispatches SET lease_id=? WHERE id=?", (new["id"], d["id"]))
    state.emit(con, run, "lease.relet", f"{task['id']} lease {new['id']} re-let to live {d['id']} for its repair",
               task_id=task["id"], dispatch_id=d["id"])
    return new["id"]


def _cancel_pending_launch(con, run: dict, d: dict, reason: str) -> bool:
    """End a dispatch whose launch job has not been picked up yet: fail the queued job
    and record the end in one transaction. A claimed job may already be starting the
    agent, and cancelling under it would leave an agent nothing tracks; it is left to
    finish its launch (it is then tracked, and a second revoke stops it)."""
    if d["status"] != "launching" or d.get("launcher") or d.get("pid"):
        return False
    key = (run["id"], f"launch:{d['id']}")
    with db.transaction(con, run["id"], rules=storage_rules.TRIAL_EVENTS):
        if not con.execute("SELECT 1 FROM outbox WHERE run_id=? AND kind='launch_agent' AND dedup_key=? "
                           "AND status='queued'", key).fetchone():
            return False
        # Guarded on the row as it is now, not the caller's snapshot: a launch that recorded
        # its launcher or pid meanwhile is running and is stopped, not cancelled.
        ended = con.execute("UPDATE dispatches SET status='cancelled', terminal_classification='revoked', ended_at=? "
                            "WHERE id=? AND ended_at IS NULL AND status='launching' AND launcher IS NULL AND pid IS NULL",
                            (now_iso(), d["id"])).rowcount
        if not ended:
            return False
        con.execute("UPDATE outbox SET status='failed', error=?, finished_at=?, max_attempts=attempts "
                    "WHERE run_id=? AND kind='launch_agent' AND dedup_key=? AND status='queued'",
                    (f"revoked: {reason}"[:200], now_iso(), *key))
        abandon_trial(con, d["id"], f"revoked before its agent started: {reason}"[:200])
        if ended:
            state.emit(con, run, "dispatch.ended", f"{d.get('task_id') or d['role']} {d['role']} ended: revoked before "
                       "its agent started", audience="runtime", task_id=d.get("task_id"), dispatch_id=d["id"],
                       payload={"exit_code": None, "signal": None, "classification": "revoked"})
    return bool(ended)


REVOKED_KIND = "dispatch.revoked"


def was_revoked(con, d: dict) -> bool:
    """The orchestrator revoked this dispatch: its end, however the process exit was classified, is not a failure."""
    return d.get("terminal_classification") == "revoked" or con.execute(
        "SELECT 1 FROM events WHERE dispatch_id=? AND kind=? LIMIT 1", (d["id"], REVOKED_KIND)).fetchone() is not None


def _end_dispatch(con, run: dict, d: dict, classification: str, why: str, *, stop: bool = True,
                  notes: list[str] | None = None) -> bool:
    """Record the end of a dispatch Office can no longer wait on. Closes its
    gate when nothing else can finish it. Returns False when it had ended."""
    if d.get("ended_at") or d["status"] not in ("launching", "running"):
        return False
    version.current()  # every event names it; a source checkout asks git the first time, so before the write lock
    if classification == "revoked":
        # Recorded before the stop: stop_dispatch records the end itself (a signal exit), and the reviewer's own job
        # must still read this end as the orchestrator's revoke, never as a route failure to fall back from (#1007).
        with db.transaction(con, run["id"]):
            state.emit(con, run, REVOKED_KIND, f"{d['id']} {d['role']} revoked: {why}", audience="runtime",
                       task_id=d.get("task_id"), dispatch_id=d["id"])
            if d.get("lease_id") and d.get("kind") == "reviewer":
                # Fences a late `office review submit` from the reviewer this revoke stops.
                con.execute("UPDATE leases SET revoked_at=?, revoke_reason='revoked' WHERE id=? AND released_at IS NULL "
                            "AND revoked_at IS NULL", (now_iso(), d["lease_id"]))
    if stop and _stoppable(d):
        stop_dispatch(run, d, notes=notes)  # stops what is still alive and records the end itself
    if d.get("kind") in ("planner", "executor") and not state.get_dispatch(con, d["id"]).get("ended_at"):
        _finish(d["id"], None, None, classification, 0.0)  # a worker end has its own after-exit steps
    with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
        # The end and the gate close commit together: a crash between them would
        # leave a running gate with nothing to finish it. `repair_orphaned_gates`
        # covers an end recorded elsewhere (stop_dispatch, an older Office).
        if not state.get_dispatch(con, d["id"]).get("ended_at"):
            con.execute("UPDATE dispatches SET status=CASE WHEN status='cancelled' THEN status ELSE 'failed' END, "
                        "terminal_classification=?, ended_at=?, wall_clock_seconds=COALESCE(wall_clock_seconds, 0) "
                        "WHERE id=? AND ended_at IS NULL", (classification, now_iso(), d["id"]))
            state.emit(con, run, "dispatch.ended", f"{d.get('task_id') or d['role']} {d['role']} ended: {classification}",
                       audience="runtime", task_id=d.get("task_id"), dispatch_id=d["id"],
                       payload={"exit_code": None, "signal": None, "classification": classification})
        state.emit(con, run, "dispatch.reaped", f"{d['id']} {d['role']} ended: {why}", task_id=d.get("task_id"),
                   dispatch_id=d["id"])
        _close_orphaned_gate(con, run, d.get("gate_id"), why)
    return True


def orphaned_review_gates(con, run: dict) -> list[str]:
    """Open review gates whose reviewers have all ended and whose own job can no longer finish them. Reads only."""
    rows = con.execute("SELECT id FROM gates g WHERE run_id=? AND status='running' "
                       "AND EXISTS (SELECT 1 FROM dispatches WHERE gate_id=g.id) "
                       "AND NOT EXISTS (SELECT 1 FROM dispatches WHERE gate_id=g.id AND ended_at IS NULL)",
                       (run["id"],)).fetchall()
    return [r["id"] for r in rows if _ownerless(con, run, r["id"])]


def repair_orphaned_gates(con, run: dict) -> list[str]:
    """Close each of `orphaned_review_gates`. Caller holds the transaction."""
    closed = []
    for gate_id in orphaned_review_gates(con, run):
        _close_orphaned_gate(con, run, gate_id, "its reviewer ended and no job is left to finish it")
        if con.execute("SELECT status FROM gates WHERE id=?", (gate_id,)).fetchone()[0] == "done":
            closed.append(gate_id)
    return closed


def _ownerless(con, run: dict, gate_id: str) -> bool:
    """No reviewer is running for the gate and no job may still run or retry its review. Reads only."""
    from office import gates
    if con.execute("SELECT 1 FROM dispatches WHERE gate_id=? AND ended_at IS NULL", (gate_id,)).fetchone():
        return False
    gate = con.execute("SELECT * FROM gates WHERE id=?", (gate_id,)).fetchone()
    return gate is not None and not any(job["status"] == "queued" or jobs.claim_live(job)
                                        for job in gates.owning_jobs(con, run, gate))


def _close_orphaned_gate(con, run: dict, gate_id: str | None, why: str) -> None:
    """A review gate whose reviewer ended and whose job is dead has nothing
    left to finish it. Caller holds the transaction."""
    if gate_id and _ownerless(con, run, gate_id):
        from office import gates
        gates.mark_unavailable(con, run, gate_id, why)


def revoke_dispatch(con, run: dict, d: dict, reason: str) -> Result:
    if d.get("task_id") and d.get("role") in ("executor", "planner"):
        task = state.get_task(con, run["id"], d["task_id"])
        live = not d.get("ended_at") and d["status"] in ("launching", "running")
        if task is None or task.get("current_dispatch_id") != d["id"] or not live:
            why = "ended" if not live else f"not {d['task_id']}'s current dispatch ({task and task.get('current_dispatch_id')})"
            return Result(lines=[f"{d['id']} is {why}; nothing revoked"],
                          next=f"office revoke {d['task_id']} to revoke the task itself")
        return _revoke_task(con, run, d["task_id"], reason, only=d["id"])
    notes: list[str] = []
    ended = _end_dispatch(con, run, d, "revoked", f"revoked: {reason}", notes=notes)
    line = f"{d['id']} {'ended' if ended else 'had already ended'} ({reason})"
    return Result(lines=[line, *notes], next="office status")


def _fence_integrate_jobs(con, run: dict, reason: str) -> list[str]:
    """Stop and cancel the integrate jobs that own the integration reviews, so
    ending a reviewer cannot make a live job start a fallback or retry."""
    with db.transaction(con, run["id"]):
        # The integrate job, and the supervise job of a launched integration reviewer: either would record a result
        # (or queue a fallback) for a review the orchestrator just ended.
        jobs_ = [dict(r) for r in con.execute(
            "SELECT * FROM outbox WHERE run_id=? AND status IN ('queued','claimed') AND (kind='integrate' OR "
            "(kind='review_supervise' AND json_extract(payload_json,'$.gate_id') IN "
            "(SELECT id FROM gates WHERE run_id=? AND subject='integration')))", (run["id"], run["id"])).fetchall()]
        for j in jobs_:
            con.execute("UPDATE outbox SET status='failed', error=?, finished_at=?, claimed_pid=NULL, max_attempts=attempts "
                        "WHERE id=?", (f"revoked: {reason}"[:200], now_iso(), j["id"]))
    unstopped = []
    for j in jobs_:
        if j["status"] != "claimed" or not jobs.claim_live(j):
            continue
        if not claim_signalable(j["claimed_pid"], j["claimed_by"]):
            unstopped.append(f"{j['id']} (pid {j['claimed_pid']})")  # no start time: the pid may be reused
            continue
        _killpg(j["claimed_pid"])
        deadline = time.time() + 5
        while jobs.claim_live(j) and time.time() < deadline:
            time.sleep(0.05)
    return [j["id"] for j in jobs_], unstopped


def revoke_integration(con, run: dict, reason: str) -> Result:
    fenced, unstopped = _fence_integrate_jobs(con, run, reason)
    rows = [dict(r) for r in con.execute(
        "SELECT d.* FROM dispatches d JOIN gates g ON g.id=d.gate_id WHERE d.run_id=? AND g.subject='integration' "
        "AND d.ended_at IS NULL AND d.status IN ('launching','running')", (run["id"],)).fetchall()]
    notes: list[str] = []
    ended = [d["id"] for d in rows if _end_dispatch(con, run, d, "revoked", f"integration revoked: {reason}", notes=notes)]
    from office import gates
    for d in rows:
        if d["id"] in ended:  # no supervise job is left to settle these reviewers
            gates.release_launched_review(con, run, d["gate_id"], d["id"])
    with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
        stale = [r["id"] for r in con.execute("SELECT id FROM gates WHERE run_id=? AND subject='integration' "
                                              "AND status IN ('queued','running','waiting')", (run["id"],)).fetchall()]
        for gid in stale:
            _close_orphaned_gate(con, run, gid, f"integration revoked: {reason}")
        if fenced:  # a compose was cut short; a finished integration keeps its verdict
            from office import integration
            integration._set_integration(con, state.get_run(con, run["id"]), status="blocked",
                                         detail=f"integration revoked: {reason}; office resume re-runs it")
        state.emit(con, run, "integration.revoked", f"integration reviews revoked: {reason}")
    lines = [f"integration revoked | ended {', '.join(ended) if ended else 'no live dispatch'}"
             + (f" | cancelled job {', '.join(fenced)}" if fenced else "")]
    if unstopped:
        lines.append(f"not signalled (claimed by an older Office, so the pid may belong to another process now): "
                     f"{', '.join(unstopped)}; stop it by hand if it is still the integrate job")
    lines += notes
    return Result(lines=lines, next="office status (office resume re-runs a blocked integration)")


# Reap only a reviewer that is certainly gone: its supervisor is dead, herdr
# says its agent does not exist, and it left no reply. Unknown is never gone.
REAP_GRACE_SECONDS = 60


def reap_orphans(con, run: dict) -> list[str]:
    """Settle review dispatches whose supervisor is gone (a host reboot, or a
    reinstall under a running supervisor, leaves them `running` forever): ingest
    a reply that settled, end one whose process and herdr agent are gone. Probes
    herdr, so call it outside a transaction. Returns one note per dispatch settled."""
    notes = []
    for row in con.execute("SELECT * FROM dispatches WHERE run_id=? AND launcher='herdr' AND gate_id IS NOT NULL "
                           "AND ended_at IS NULL AND status='running'", (run["id"],)).fetchall():
        note = settle_dead_supervisor(con, run, dict(row))
        if note:
            notes.append(note)
    # A reviewer whose plain supervisor process (detached, or hosted in an hc terminal) died unrecorded.
    marks = ",".join("?" * len(PROCESS_LAUNCHERS))
    for row in con.execute(f"SELECT * FROM dispatches WHERE run_id=? AND launcher IN ({marks}) AND gate_id IS NOT NULL "
                           "AND ended_at IS NULL AND status IN ('launching','running')", (run["id"], *PROCESS_LAUNCHERS)).fetchall():
        note = settle_dead_process_supervisor(con, run, dict(row))
        if note:
            notes.append(note)
    # Ended reviews can outlive a revoked or crashed supervisor. Retry only once
    # the recorded agent is demonstrably gone; uncertainty keeps the cache.
    for row in con.execute("SELECT * FROM dispatches WHERE run_id=? AND kind='reviewer' AND ended_at IS NOT NULL", (run["id"],)).fetchall():
        d = dict(row)
        if (paths.run_dir(run["id"]) / "pycache" / d["id"]).exists() and _review_process_gone(run, d):
            _clean_review_cache(run, d)
    if orphaned_review_gates(con, run):  # almost never: every status and wait asks, so no write lock to find out (#1699)
        with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
            notes += [f"gate {g} closed: its reviewer had ended" for g in repair_orphaned_gates(con, run)]
    return notes


# A reply untouched this long is the finished review: the dead supervisor was the only thing that would have
# waited for the agent to stop rewriting it.
REPLY_SETTLE_SECONDS = 30
# A live reviewer's reply that stays byte-identical this long is final even while its pane still reads busy (#918).
REPLY_BUSY_SETTLE_S = 60.0
# A reply still not ingested this long after its last write needs an operator action; the status `next:` names it (#918).
REPLY_HARD_BOUND_S = 600.0


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return max(0.0, value) if math.isfinite(value) else default


def reply_hard_bound() -> float:
    return _env_seconds("OFFICE_REPLY_HARD_BOUND_S", REPLY_HARD_BOUND_S)


def _reply_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes() or None
    except OSError:
        return None


def _reply_complete(run: dict, dispatch: dict, data: bytes) -> bool:
    """Whether the reply holds a complete verdict the review contract accepts. A busy pane's reply is ingested
    early only then (#918, A6). `data` is the same read the stability digest was taken from. The reviewer flags
    follow the dispatch role; a mismatch only makes a reply read as incomplete, which holds it back."""
    from office import contract, gates, review_parse
    text = data.decode("utf-8", errors="replace")
    parsed = review_parse.parse(gates._last_block(text), plan_review=dispatch["role"] == "plan_reviewer",
                                visual=dispatch["role"] in ("visual_reviewer", "visual_verifier"),
                                contract=contract.of(run))
    return parsed.valid


def reply_pending(con, run: dict) -> list[dict]:
    """Reviewer replies written to disk whose dispatch is still open, oldest first: `id`, `task_id`, `kind` (its gate
    kind), `scope` (its lane or shared scope, else None), `path` (the reply file) and `quiet` (seconds since the last
    write). A live watch ingests a reply once it settles (#918); this only reads."""
    now = time.time()
    out = []
    for row in con.execute("SELECT d.id, d.task_id, g.kind, g.scope FROM dispatches d JOIN gates g ON g.id=d.gate_id "
                           "WHERE d.run_id=? AND d.launcher='herdr' AND d.ended_at IS NULL AND d.status='running' "
                           "ORDER BY d.started_at NULLS FIRST", (run["id"],)).fetchall():
        path = paths.run_dir(run["id"]) / "dispatches" / row["id"] / "reply.txt"
        try:
            info = path.stat()
        except OSError:
            continue
        if info.st_size:
            out.append({"id": row["id"], "task_id": row["task_id"], "kind": row["kind"], "scope": row["scope"],
                        "path": str(path), "quiet": max(0.0, now - info.st_mtime)})
    return out


def _launch_spec(run: dict, dispatch_id: str) -> dict:
    try:
        return json.loads((paths.run_dir(run["id"]) / "dispatches" / dispatch_id / "launch.json").read_text())
    except (OSError, ValueError):
        return {}


def _pid_reused(run: dict, dispatch_id: str, pid: int) -> bool:
    """The recorded supervisor's pid is now another process (a reboot). Only a readable record and a
    readable start time prove it; anything else is not reuse."""
    try:
        rec = json.loads(_identity_file(run["id"], dispatch_id, "supervisor").read_text())
    except (OSError, ValueError):
        return False
    now = _c_start(pid)
    return rec.get("pid") == pid and bool(rec.get("c_start")) and now is not None and now != rec["c_start"]


def _review_process_gone(run: dict, d: dict) -> bool:
    if d.get("pid") and not pid_gone(d["pid"]) and not _pid_reused(run, d["id"], d["pid"]):
        return False
    if d.get("launcher") == "herdr":
        from office import rerun
        # Herdr's definite not-found is enough: any leftover bytecode is removed at close or gc.
        try:
            return rerun.agent_alive(d) is False
        except Exception:
            return False
    try:
        agent = int(_agent_pgid_file(run, d["id"]).read_text().strip())
    except (OSError, ValueError):
        return False
    # A dead group leader does not imply its descendants have exited. A dead
    # supervisor cannot prove a Windows job is empty, so leave it to run GC.
    return not portable.IS_WINDOWS and pid_gone(agent) and _review_group_gone(agent)


def _review_group_gone(pid: int) -> bool:
    if portable.IS_WINDOWS:
        return True  # release_group has closed the job object
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _clean_review_cache(run: dict, d: dict) -> None:
    from office import pycache_cleanup
    try:
        _, _, error = pycache_cleanup.cleanup(run["id"], d["id"])
        if error:
            _launch_notice(run, d, f"review cache cleanup failed: {error}")
    except Exception:
        pass  # housekeeping must not affect the review


def settle_dead_supervisor(con, run: dict, d: dict) -> str | None:
    """Record the end of a running pane reviewer whose supervisor exited (a zombie counts as exited). A
    settled reply file is the review, so the end is `success` and its reader ingests it; no reply, and an
    agent herdr says is gone, ends it `lost`. Anything else is left: unknown is never gone."""
    from office import rerun
    if d.get("pid") and not pid_gone(d["pid"]) and not _pid_reused(run, d["id"], d["pid"]):
        return None
    started = parse_iso(d.get("launched_at") or d["started_at"])
    if (datetime.now(timezone.utc) - started).total_seconds() < REAP_GRACE_SECONDS:
        return None
    reply = paths.run_dir(run["id"]) / "dispatches" / d["id"] / "reply.txt"
    if reply.is_file() and reply.stat().st_size > 0:
        if time.time() - reply.stat().st_mtime < REPLY_SETTLE_SECONDS:
            return None  # the agent may still be writing it
        sample = _herdr_agent_sample(_launch_spec(run, d["id"]).get("herdr_agent") or d.get("herdr_agent") or "")
        if sample is not None and sample.get("text_busy", sample.get("busy")) is True:
            return None  # still mid-turn: it may rewrite the reply
        _finish(d["id"], 0, None, "success", (datetime.now(timezone.utc) - started).total_seconds(), only_if_open=True)
        return f"{d['id']} reviewer finished; its supervisor was gone, so its reply was ingested"
    if rerun.agent_alive(d) is not False:
        return None  # alive, or herdr could not say
    if _end_dispatch(con, run, d, "lost", "its process and herdr agent are gone (no reply)", stop=False):
        _clean_review_cache(run, d)
        return f"{d['id']} reviewer is gone"
    return None


def settle_dead_process_supervisor(con, run: dict, d: dict) -> str | None:
    """Record the end of a dispatch whose supervisor process (launcher process, process-fallback or hc) is gone
    without having recorded one: a killed hc terminal or core, a crash, a reboot. After REAP_GRACE_SECONDS it ends
    `lost` (status failed), its leftover agent group is stopped and a review gate it held closes as for any lost
    reviewer. None while the supervisor lives or is inside its grace, or when the dispatch already ended."""
    if d.get("ended_at") or d["status"] not in ("launching", "running") or d.get("launcher") not in PROCESS_LAUNCHERS:
        return None
    # The claim names the supervisor from its entry, so one that crashed between claiming and its first mark
    # (the dispatch still 'launching') is found too. No claim and no pid: nothing started yet, leave it.
    pid = int(d["supervisor_claim"]) if d.get("supervisor_claim") else d.get("pid")
    if not pid or (not pid_gone(pid) and not _pid_reused(run, d["id"], pid)):
        return None
    started = parse_iso(d.get("launched_at") or d["started_at"])
    if (datetime.now(timezone.utc) - started).total_seconds() < REAP_GRACE_SECONDS:
        return None
    if state.get_dispatch(con, d["id"]).get("ended_at"):
        return None
    with contextlib.suppress(Exception):
        agent = int(_agent_pgid_file(run, d["id"]).read_text().strip())
        if pid_alive(agent) and _verified(run, d["id"], "agent", agent):
            _killpg(agent, signal.SIGTERM)  # the agent outlived its supervisor
    if d.get("launcher") == "hc" and d.get("pane_id") and hc.binary():
        hc.kill_dispatch_terminal(d["pane_id"], d["id"])
    if _end_dispatch(con, run, d, "lost", f"its supervisor process {pid} is gone and recorded no end", stop=False):
        if _review_process_gone(run, d):
            _clean_review_cache(run, d)
        return f"{d['id']} {d['role']} ({d['launcher']}) supervisor {pid} is gone: ended as lost"
    return None


def _agent_pgid_file(run: dict, dispatch_id: str) -> Path:
    return paths.run_dir(run["id"]) / "dispatches" / dispatch_id / "agent.pgid"


def _pane_group_wait() -> float:
    """How long a pane launch polls for the agent's foreground group (#507)."""
    try:
        return max(0.0, float(os.environ.get("OFFICE_PANE_GROUP_WAIT", "3.0")))
    except ValueError:
        return 3.0


def _record_pane_agent_group(run: dict, dispatch_id: str, pane: str) -> int | None:
    """Record the pane agent's process group and its leader's start time, as a
    headless launch does (`agent.pgid`, `agent.identity`), so a server it leaves
    behind can later be proven Office's (#507). The agent is the pane's
    foreground job, so it leads that group. Nothing is recorded when the group
    is unknown, is the shell's own, or its leader's start cannot be read."""
    deadline = time.time() + _pane_group_wait()
    while True:
        # Right after start the shell may still own the terminal, or a short-lived
        # wrapper may: poll briefly until another group holds the foreground.
        info = _herdr_json(["pane", "process-info", "--pane", pane]).get("process_info") or {}
        pgid = info.get("foreground_process_group_id")
        if (isinstance(pgid, int) and pgid != info.get("shell_pid")
                and process_start(pgid)) or time.time() >= deadline:
            break
        time.sleep(0.2)
    if not isinstance(pgid, int) or pgid <= 1 or pgid == info.get("shell_pid") \
            or pgid in (os.getpid(), portable.getpgrp()) or not process_start(pgid):
        return None
    try:
        if portable.getpgid(pgid) != pgid:
            return None  # not a group leader: not the agent's own job
    except OSError:
        return None
    path = _agent_pgid_file(run, dispatch_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(pgid))
    _record_identity(run["id"], dispatch_id, "agent", pgid)
    return pgid


def _identity_file(run_id: str, dispatch_id: str, which: str) -> Path:
    return paths.run_dir(run_id) / "dispatches" / dispatch_id / f"{which}.identity"


def _c_start(pid: int | None) -> str | None:
    """The process's start time as `ps` prints it in the C locale, whitespace-normalized, or None. Unlike
    `process_start` it reads the same in any locale, so an identity recorded under one locale still matches
    when it is checked under another."""
    if not pid or pid <= 0:
        return None
    if portable.IS_WINDOWS:
        return portable.windows_process_start(pid)
    own = pid == os.getpid()
    if own and pid in _OWN_C_START:
        return _OWN_C_START[pid]
    if portable.IS_WINDOWS:
        return portable.windows_process_start(pid)
    try:
        out = subprocess.run([_system_tool("ps", "/bin/ps", "/usr/bin/ps"), "-o", "lstart=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=10, env={**os.environ, "LC_ALL": "C", "LANG": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    start = " ".join(out.split()) or None
    if own and start:  # this process's own start never changes (#1302); other pids stay live reads
        _OWN_C_START[pid] = start
    return start


_OWN_C_START: dict[int, str] = {}


def _record_identity(run_id: str, dispatch_id: str, which: str, pid: int) -> None:
    """Record which process instance `pid` is (`supervisor` or `agent`), so a
    later stop never signals another process that reused the pid."""
    path = _identity_file(run_id, dispatch_id, which)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, {"pid": pid, "start": process_start(pid), "c_start": _c_start(pid)})


def _verified(run: dict, dispatch_id: str, which: str, pid: int | None) -> bool:
    """Whether `pid` is provably the recorded `which` process of this dispatch.
    No record (an older Office) or another start time means no."""
    try:
        rec = json.loads(_identity_file(run["id"], dispatch_id, which).read_text())
    except (OSError, ValueError):
        return False
    return rec.get("pid") == pid and (_c_start(pid) == rec["c_start"] if rec.get("c_start") else process_is(pid, rec.get("start")))


def _killpg(pid, sig=signal.SIGTERM) -> bool:
    if not pid or pid <= 0 or pid == os.getpid() or pid == portable.getpgrp():
        return False
    try:
        portable.killpg(pid, sig)
    except OSError:
        try:
            portable.kill(pid, sig)
        except OSError:
            return False
    return True


def _stoppable(d: dict) -> bool:
    """A dispatch Office can stop: one with a launcher it controls, or whose supervisor has claimed it (the claim
    can land before the launcher is recorded, as when an hc terminal's supervisor starts first)."""
    launcher = d.get("launcher")
    if launcher in ("external", "sync"):
        return False
    return bool(launcher or d.get("supervisor_claim"))


def stop_dispatch(run: dict, d: dict, *, wait: float = 5.0, notes: list[str] | None = None) -> bool:
    """SIGTERM a live dispatch's supervisor and agent process groups, close its
    herdr pane, and make sure the end is recorded as `signal`. A saved pid is
    signalled only when its recorded start time proves it is still that
    process; otherwise nothing is sent and `notes` names the pid to recover
    by hand."""
    if not _stoppable(d):
        return False  # not under Office's process control
    sup = d.get("pid") if pid_alive(d.get("pid")) else None
    pgid_file = _agent_pgid_file(run, d["id"])
    agent = None
    # A pane agent is stopped by snapshot plus close (reclaim_pane below); its
    # recorded group serves only leftover-port reclaim (#507).
    if pgid_file.is_file() and d.get("launcher") != "herdr":
        try:
            agent = int(pgid_file.read_text().strip())
        except ValueError:
            agent = None
    if agent is not None and not pid_alive(agent):
        agent = None
    unverified = []
    if sup and not _verified(run, d["id"], "supervisor", sup):
        unverified.append(f"supervisor pid {sup}")
        sup = None
    if agent and not _verified(run, d["id"], "agent", agent):
        unverified.append(f"agent process group {agent}")
        agent = None
    if unverified:
        text = (f"not signalled: {', '.join(unverified)} cannot be proven to still be this dispatch's process (no or "
                "another recorded start time); manual recovery needed: check it with ps and stop it by hand")
        _launch_notice(run, d, text)
        if notes is not None:
            notes.append(f"{d['id']} {text}")
    signalled = _killpg(sup)
    signalled = _killpg(agent) or signalled
    deadline = time.time() + wait
    while sup and pid_alive(sup) and time.time() < deadline:
        time.sleep(0.05)  # let the supervisor record its own `signal` end
    if d.get("launcher") == "herdr" and d.get("pane_id") and shutil.which("herdr"):
        reclaim_pane(run, d["id"], explicit=True)  # snapshot, then close
        signalled = True
    if d.get("launcher") == "hc" and d.get("pane_id") and hc.binary():
        hc.kill_dispatch_terminal(d["pane_id"], d["id"])  # the supervisor is gone; the terminal stays until the run closes
    con = db.connect()
    try:
        ended = state.get_dispatch(con, d["id"]).get("ended_at")
    finally:
        con.close()
    if d.get("kind") == "reviewer" and _review_process_gone(run, d):
        _clean_review_cache(run, d)
    if not ended:
        # The supervisor was already gone or did not get to record the end.
        _finish(d["id"], None, int(signal.SIGTERM), "signal", 0.0)
    return signalled or not ended


# ------------------------------------------------------------------ launch job

def _base_mismatch(dispatch: dict, head: str) -> Refused:
    return Refused("base-mismatch", f"branch {dispatch['branch']} ({head[:12]}) does not contain the base "
                   f"{dispatch['base_commit'][:12]} dispatch {dispatch['id']} recorded", scope=dispatch.get("task_id"),
                   preserved="the branch and its commits",
                   next_step=f"merge {dispatch['base_commit'][:12]} into {dispatch['branch']}, or remove the branch "
                             f"and office rerun {dispatch.get('task_id')} --fresh")


def ensure_worktree(run: dict, dispatch: dict, *, restack_existing: bool = False) -> Path:
    wt = Path(dispatch["worktree"])
    repo = Path(run["repo_root"])
    if (wt / ".git").exists():
        return wt
    wt.parent.mkdir(parents=True, exist_ok=True)
    from office import spotlight
    spotlight.ensure()  # macOS: the first worktree on a host that never ran office install is not indexed either
    branches = paths.git(repo, "branch", "--list", dispatch["branch"])
    if branches.strip():
        from office import integration
        head = paths.git(repo, "rev-parse", f"refs/heads/{dispatch['branch']}")
        if not restack_existing and not integration.contains(run, head, dispatch["base_commit"]):
            # The launch job may restack an Office-owned predecessor branch after checkout.
            # Every other caller still refuses a mismatched base before a worker can start.
            raise _base_mismatch(dispatch, head)
        paths.git(repo, "worktree", "add", str(wt), dispatch["branch"])
    else:
        paths.git(repo, "worktree", "add", "-b", dispatch["branch"], str(wt), dispatch["base_commit"])
    exclude = Path(paths.git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude"
    try:
        text = exclude.read_text() if exclude.exists() else ""
        if ".office/" not in text.split():
            with exclude.open("a") as fh:
                fh.write("\n.office/\n")
    except OSError:
        pass
    return wt


def _planned(plan: dict | None, task_id: str) -> dict:
    return next((t for t in (plan or {}).get("tasks") or [] if t["id"] == task_id), {})


def _declared_interfaces(plan: dict | None, task: dict) -> list[str]:
    """The task's `interfaces:` as the plan wrote them (#1750). A plan recorded before the text was kept has the list only."""
    recorded, planned = task.get("interfaces") or [], _planned(plan, task["id"])
    if planned.get("interfaces_text") and planned.get("interfaces") == recorded:
        return [planned["interfaces_text"]]
    return recorded


def _plan_notes(plan: dict | None, task_id: str) -> list[str]:
    """The prose of the task's own plan block (#1381). Amendment texts are appended below the last task, whichever
    tasks they are about, and reach their tasks as amendments."""
    notes = _planned(plan, task_id).get("notes") or []
    return list(itertools.takewhile(lambda note: not re.match(r"Amendment \(.*\): ", note), notes))


def build_packet(con, run: dict, dispatch: dict, role: str, extra: dict) -> dict:
    task = state.get_task(con, run["id"], dispatch["task_id"])
    plan = state.current_plan(con, run["id"])
    req = state.current_requirements(con, run["id"])
    # Gather contract requests when the launch job constructs the packet, not
    # when the first amendment queued it: later requests may arrive before the
    # planner starts and must be included in its first brief (#506).
    requests = con.execute("SELECT seq, delta FROM amendments WHERE run_id=? AND class='contract' "
                           "AND to_plan_version IS NULL ORDER BY seq", (run["id"],)).fetchall() if role == "planner" else []
    contract_request = ("\n".join(f"A{r['seq']}: {r['delta']}" for r in requests)
                        if requests else extra.get("contract_request"))
    contract_request_max_seq = max((r["seq"] for r in requests), default=None)
    body = {
        "role": role,
        "dispatch_id": dispatch["id"],
        "task_id": task["id"],
        "title": task["title"],
        "scope": task["scope"],
        "depends": task["depends"],
        "interfaces": _declared_interfaces(plan, task),
        "depends_interfaces": {dep: lines for dep in task["depends"] or []
                               if (row := state.get_task(con, run["id"], dep)) and (lines := _declared_interfaces(plan, row))},
        "notes": _plan_notes(plan, task["id"]),
        "accept": task["accept"],
        "checks": task["checks"],
        "visual": task["visual"],
        "requirements_version": run["requirements_version"],
        "plan_version": plan["version"] if plan else 0,
        "contract_version": task["contract_version"],
        "lease_id": dispatch["lease_id"],
        "base_commit": dispatch["base_commit"],
        "worktree": dispatch["worktree"],
        "route": dispatch["route"].get("selection_disclosure"),
        "branch": dispatch.get("branch"),
        "pr": _pr_packet(con, run, task, dispatch) if role == "executor" else None,
        "requirements": req["frozen"],
        # A lane repair's findings are its ACCEPT lines: they are on rows its members own, not its own.
        "fix_of": None if lane_repair.is_repair(task) else extra.get("fix_of"),
        "contract_request": contract_request,
        "contract_request_max_seq": contract_request_max_seq,
        "restack": extra.get("restack"),
        "base_parents": extra.get("base_parents"),
        "context_handoff": extra.get("context_handoff"),
        **state.size_record(run, {task["id"]: state.task_size(task)}),
    }
    return state.packet_envelope(run, f"{role}-dispatch", body)


def _pr_packet(con, run: dict, task: dict, dispatch: dict) -> dict | None:
    """What the executor needs to push and open its draft PR (3.2), or None."""
    from office import prs
    if not prs.enabled(run) or not prs.has_pr(task):
        return None
    ddir = paths.run_dir(run["id"]) / "dispatches" / dispatch["id"]
    ddir.mkdir(parents=True, exist_ok=True, mode=0o700)
    body_path = ddir / "pr-body.md"
    body_path.write_text(prs.body(con, run, task, dispatch), encoding="utf-8")
    return {"push": f"git push -u origin HEAD:refs/heads/{dispatch['branch']}",
            "open": None if (task.get("pr") or {}).get("number") else prs.create_command(con, run, task, dispatch, body_path),
            "number": (task.get("pr") or {}).get("number")}


def _set_aside_evidence(con, run: dict, dispatch: dict, wt: Path, ddir: Path) -> None:
    """A scope-none task's worktree is reused across dispatches. Any evidence file
    already there (left by a submitted round or a crashed one) is moved out before
    the agent starts, so a file present at submit was written by this dispatch.
    The file is renamed, never read: it may be a link to anything."""
    task = state.get_task(con, run["id"], dispatch["task_id"])
    src = wt / briefs.EVIDENCE_FILE
    if task is None or task["scope"] or not (src.exists() or src.is_symlink()):
        return
    if paths.git(wt, "ls-files", "--", briefs.EVIDENCE_FILE).strip():
        return  # a tracked file is repo content (submit never ingests it); moving it would delete it
    dest = ddir / "stale-evidence.md"
    n = 1
    while dest.exists() or dest.is_symlink():  # a retried launch job keeps every copy it moved
        n += 1
        dest = ddir / f"stale-evidence-{n}.md"
    os.rename(src, dest)


def job_launch_agent(con, run: dict, job: dict) -> dict:
    payload = job["payload"]
    dispatch = state.get_dispatch(con, payload["dispatch_id"])
    if dispatch["status"] not in ("launching",):
        return {"skipped": dispatch["status"]}
    role = payload["role"]
    predecessor = role == "executor" and dispatch.get("predecessor_dispatch_id")
    created = not (Path(dispatch["worktree"]) / ".git").exists()
    wt = ensure_worktree(run, dispatch, restack_existing=bool(predecessor))
    from office import rebase_carry
    repair = lane_repair.is_repair(state.get_task(con, run["id"], dispatch["task_id"]))
    if predecessor and payload.get("repair_start"):  # a repair's next round starts from what the reviewer judged
        lane_repair.advance(wt, dispatch["task_id"], payload["repair_start"])
    # A lane repair's start commit already composes its members on the current base, so it is restacked here only to
    # take a removed task's work out of the commits it holds.
    if predecessor and not payload.get("context_handoff") and (not repair or rebase_carry.holds_removals(con, run)):
        # An amendment or manual dispatch reuses the old task branch. Its recorded base
        # can be stale after depends changes / dependency re-acceptance (#696).
        # Restack in this launch job (outside the amendment DB transaction), before
        # writing the packet or starting any worker. Rerun may already have done it.
        from office import rerun
        task = state.get_task(con, run["id"], dispatch["task_id"])
        recorded = (payload.get("restack") or {}).get("conflict")
        if recorded and paths.git(wt, "status", "--porcelain", "--untracked-files=no").strip():
            # rerun --stash-wip already found this conflict and restored the WIP: restacking the
            # dirty tree again would refuse, and the executor must get the recorded conflict.
            restack = None
        else:
            restack = rerun._restack(con, run, task, str(wt))
        if restack:
            if restack.get("base"):
                with db.transaction(con, run["id"]):
                    con.execute("UPDATE dispatches SET base_commit=? WHERE id=? AND status='launching'",
                                (restack["base"], dispatch["id"]))
                dispatch = state.get_dispatch(con, dispatch["id"])
            if restack.get("merged") or restack.get("conflict") or restack.get("reopened"):
                prior = payload.get("restack") or {}
                payload["restack"] = {k: restack.get(k) or prior.get(k)
                                    for k in ("merged", "conflict", "unmerged", "reopened")}
                with db.transaction(con, run["id"]):
                    state.emit(con, run, "task.restacked", f"{task['id']} {restack['line']}",
                               task_id=task["id"], dispatch_id=dispatch["id"])
        if created and not recorded and not (restack or {}).get("merged") and not (restack or {}).get("conflict"):
            # ensure_worktree deferred its base-mismatch refusal to the restack; it merged nothing.
            from office import integration
            head = paths.git(wt, "rev-parse", "HEAD")
            if not integration.contains(run, head, dispatch["base_commit"]):
                raise _base_mismatch(dispatch, head)
    ddir = paths.run_dir(run["id"]) / "dispatches" / dispatch["id"]
    ddir.mkdir(parents=True, exist_ok=True, mode=0o700)
    setup = None
    if role == "executor":
        _set_aside_evidence(con, run, dispatch, wt, ddir)
        # The repo's own install, before the agent's first prompt. A failure is surfaced, not fatal, except a
        # setup command that is not on PATH at all (exit 127), which stops the dispatch (#364).
        setup = worktree_setup.prepare(run, wt, "task", ddir / "setup.log", created=created,
                                       task_id=dispatch["task_id"], dispatch_id=dispatch["id"])
        if setup:
            atomic_write_json(ddir / "setup.json", setup)
            if setup["exit"] == worktree_setup.COMMAND_NOT_FOUND and not setup.get("timed_out"):
                raise worktree_setup.not_found_refusal(setup, dispatch["task_id"])
            if setup["exit"] != 0:
                _launch_notice(run, dispatch, worktree_setup.failure_text(setup))
    resume = payload.get("resume")
    if role == "planner":
        resume = _planner_continuation(con, run, dispatch, payload)
        dispatch = state.get_dispatch(con, dispatch["id"])
    packet = build_packet(con, run, dispatch, role, payload)
    state.check_packet(run, packet)
    atomic_write_json(ddir / "packet.json", packet)
    carried: list = []
    if role == "planner" and resume:
        # A resumed planner already holds its full brief: hand it only what changed (#1459).
        resume["findings"] = briefs.planner_resume_summary(packet)
        brief = briefs.planner_resume_brief(con, run, packet)
    else:
        brief = briefs.worker_brief(con, run, packet, setup=setup, carried=carried)
    (ddir / "brief.md").write_text(brief, encoding="utf-8")
    # The deliveries this brief rendered: they are confirmed once its prompt lands.
    atomic_write_json(ddir / "brief-deliveries.json", carried)
    with db.transaction(con, run["id"]):
        con.execute("UPDATE dispatches SET packet_hash=?, packet_path=?, log_path=? WHERE id=?",
                    (packet["packet_hash"], str(ddir / "packet.json"), str(ddir / "output.log"), dispatch["id"]))
    current = state.get_dispatch(con, dispatch["id"])
    if current["status"] != "launching":
        return {"skipped": current["status"]}
    lease = con.execute("SELECT revoked_at FROM leases WHERE id=?", (current.get("lease_id"),)).fetchone() \
        if current.get("lease_id") else None
    if lease and lease["revoked_at"]:
        # Revoked while its worktree was being set up: this job owns the claim, so it ends the
        # dispatch itself instead of starting an agent whose submits are fenced (R3-4).
        with db.transaction(con, run["id"]):
            con.execute("UPDATE dispatches SET status='cancelled', terminal_classification='revoked', ended_at=? "
                        "WHERE id=? AND ended_at IS NULL AND status='launching'", (now_iso(), dispatch["id"]))
            state.emit(con, run, "dispatch.ended", f"{dispatch.get('task_id')} {role} ended: revoked before its agent "
                       "started", audience="runtime", task_id=dispatch.get("task_id"), dispatch_id=dispatch["id"],
                       payload={"exit_code": None, "signal": None, "classification": "revoked"})
        return {"skipped": "revoked"}
    if role == "executor" and open_trial(con, dispatch["id"]):
        # What the launch leaves in the worktree, so a failed trial can be told from one that did work.
        snapshot = _worktree_snapshot(wt)
        if snapshot is not None:
            atomic_write_json(ddir / "worktree-baseline.json", snapshot)
    launcher = launch(run, dispatch, "worker", ddir, cwd=wt, cli=payload.get("cli"),
                      external=bool(payload.get("external")), resume=resume)
    return {"dispatch_id": dispatch["id"], **launcher}


def worker_env(run: dict, dispatch: dict, role: str) -> dict:
    env = dict(os.environ)
    # Identity is always re-injected for this dispatch; configuration switches
    # (data homes, job/launcher modes, quota fixtures) carry through unchanged.
    for key in IDENTITY_ENV:
        env.pop(key, None)
    env.update({
        "OFFICE_RUN_ID": run["id"],
        "OFFICE_TASK_ID": dispatch["task_id"] or "",
        "OFFICE_DISPATCH_ID": dispatch["id"],
        _WORKER_TAG: dispatch["id"],
        "OFFICE_ROLE": role,
        "OFFICE_VERSION": version.current(),
    })
    if role == "reviewer":
        # Python the reviewer starts keeps bytecode outside the checkout: it neither leaves `__pycache__` for
        # the worktree guard to trip on nor loads a planted one in place of the source under review (#1182).
        env["PYTHONPYCACHEPREFIX"] = str(paths.run_dir(run["id"]) / "pycache" / dispatch["id"])
    argv, extra = frontdoor.current_argv()
    env.update(extra)
    shim = paths.data_home() / "bin"
    if (shim / portable.SHIM_NAME).exists():
        env["PATH"] = f"{shim}{os.pathsep}{env.get('PATH', '')}"
    return env


def herdr_usable() -> bool:
    """Whether launches here open Herdr panes (a native resume needs one)."""
    return bool(os.environ.get("OFFICE_LAUNCHER", "auto") in ("auto", "herdr")
                and os.environ.get("HERDR_ENV") == "1" and shutil.which("herdr"))


def hc_usable() -> bool:
    """Whether launches here open hc (herdr-core) terminals: OFFICE_LAUNCHER auto or hc, an hc binary, and
    HC_TERMINAL_ID set (or OFFICE_LAUNCHER=hc). launch() asks herdr_usable() first, so herdr wins."""
    return hc.usable()


LAUNCHER_RECORD = "launcher.json"


def _own_backend() -> str | None:
    """The multiplexer this process itself runs in: herdr (HERDR_ENV=1) before hc (HC_TERMINAL_ID), or None."""
    if os.environ.get("HERDR_ENV") == "1" and shutil.which("herdr"):
        return "herdr"
    if os.environ.get("HC_TERMINAL_ID") and hc.binary():
        return "hc"
    return None


def _agent_process(run: dict | None) -> bool:
    """True when this process belongs to one of the run's own dispatches: an agent, its supervisor, or an office
    command or job it started. Its terminal is that agent's, never the orchestrator's, so it must not pick the
    backend (an hc-hosted worker's submit would otherwise launch the next review in hc beside a herdr orchestrator)."""
    if not os.environ.get("OFFICE_DISPATCH_ID"):
        return False
    return run is None or os.environ.get("OFFICE_RUN_ID") == run["id"]


def read_launcher_record(run: dict) -> dict:
    """The orchestrator's terminal as the run last recorded it ({} when none). Runs from before the record
    existed fall back to what they left: a herdr layout means herdr, an hc dispatch means hc."""
    rdir = paths.run_dir(run["id"])
    try:
        rec = json.loads((rdir / LAUNCHER_RECORD).read_text())
        if isinstance(rec, dict) and rec.get("backend") in ("herdr", "hc"):
            return rec
    except (OSError, ValueError):
        pass
    try:
        layout = json.loads((rdir / "herdr-tab.json").read_text())
        if isinstance(layout, dict):
            return {"backend": "herdr", "herdr_pane": layout.get("anchor"), "legacy": True}
    except (OSError, ValueError):
        pass
    try:
        con = db.connect()
        try:
            used = con.execute("SELECT 1 FROM dispatches WHERE run_id=? AND launcher='hc' LIMIT 1", (run["id"],)).fetchone()
        finally:
            con.close()
    except Exception:
        used = None
    return {"backend": "hc", "legacy": True} if used else {}


def _pane_workspace(pane: str | None) -> str:
    """The Herdr workspace prefix of a pane id (before ':'), or '' when absent."""
    return pane.split(":", 1)[0] if isinstance(pane, str) and ":" in pane else ""


def _bound_root_pane(run: dict | None) -> str | None:
    """The run's open herdr session binding pane id, or None on missing row or DB error."""
    if not run or not run.get("id"):
        return None
    try:
        con = db.connect()
        try:
            row = con.execute(
                "SELECT session_id FROM session_bindings "
                "WHERE run_id=? AND harness='herdr' AND ended_at IS NULL "
                "ORDER BY bound_at DESC, rowid DESC LIMIT 1",
                (run["id"],),
            ).fetchone()
        finally:
            con.close()
        return (row["session_id"].strip() or None) if row else None
    except Exception:
        return None


def _record_orchestrator(run: dict, backend: str) -> dict:
    """Record the orchestrator's own terminal on the run, so launches its agents start land beside it too."""
    target = paths.run_dir(run["id"]) / LAUNCHER_RECORD
    try:
        old = json.loads(target.read_text())
    except (OSError, ValueError):
        old = None
    bound = _bound_root_pane(run)
    if backend == "herdr" and bound and os.environ.get("HERDR_PANE_ID") != bound and _pane_exists(bound):
        if isinstance(old, dict) and old.get("backend") in ("herdr", "hc"):
            return old
        return {
            "backend": "herdr",
            "herdr_pane": bound,
            "herdr_workspace": _pane_workspace(bound) or None,
            "herdr_socket": os.environ.get("HERDR_SOCKET_PATH") or _default_herdr_socket(),
        }
    rec: dict = {"backend": backend}
    if backend == "herdr":
        rec.update({"herdr_pane": os.environ.get("HERDR_PANE_ID") or None,
                    "herdr_workspace": os.environ.get("HERDR_WORKSPACE_ID") or None,
                    "herdr_socket": os.environ.get("HERDR_SOCKET_PATH") or _default_herdr_socket()})
    else:
        placement = hc.placement(os.environ.get("HC_TERMINAL_ID"))
        rec.update({"hc_terminal": os.environ.get("HC_TERMINAL_ID") or None,
                    "hc_space": placement.get(hc.LABEL_SPACE), "hc_tab": placement.get(hc.LABEL_TAB)})
    if old != rec:
        try:
            atomic_write_json(target, rec)
        except OSError:
            pass  # the record steers later launches; failing to write it never fails this one
    return rec


def _default_herdr_socket() -> str | None:
    """herdr's default server socket when it exists, so a record always names the orchestrator's server (review R3)."""
    sock = Path("~/.config/herdr/herdr.sock").expanduser()
    return str(sock) if sock.exists() else None


def _backend_reachable(backend: str, rec: dict | None = None) -> bool:
    if backend == "hc":
        return bool(hc.binary())
    if not shutil.which("herdr"):
        return False
    sock = (rec or {}).get("herdr_socket")
    if sock:
        # The orchestrator's server, not whichever one this agent's environment inherited (review R2).
        if not Path(sock).exists():
            return False
        os.environ["HERDR_SOCKET_PATH"] = sock
        return True
    if os.environ.get("HERDR_ENV") == "1" or os.environ.get("HERDR_SOCKET_PATH"):
        return True
    return _default_herdr_socket() is not None


def pane_backend(run: dict | None = None) -> str | None:
    """Which terminal multiplexer hosts a launch: "herdr", "hc", or None for a detached process.

    Decided per orchestrator, not per process. The orchestrator's own terminal picks it: a herdr pane
    (HERDR_ENV=1) means herdr, an hc terminal (HC_TERMINAL_ID) means hc, and that choice is recorded on the run.
    A process that belongs to one of the run's dispatches (a worker's submit, a supervisor's relaunch) uses that
    record instead of its own terminal. An orchestrator outside both runs detached. An explicit
    OFFICE_LAUNCHER=herdr|hc comes second: it applies when neither names a backend. OFFICE_LAUNCHER=sync|process|other
    selects no multiplexer at all."""
    mode = os.environ.get("OFFICE_LAUNCHER", "auto")
    if mode not in ("auto", "herdr", "hc"):
        return None
    own = _own_backend()
    agent = _agent_process(run)
    if own and not agent:
        if run is not None:
            _record_orchestrator(run, own)
        return own
    rec = read_launcher_record(run) if agent and run is not None else {}
    if rec.get("backend"):
        # The run's backend stays authoritative for its agents: when it is unreachable the launch runs detached,
        # never in the agent's own terminal or a forced other backend.
        return rec["backend"] if _backend_reachable(rec["backend"], rec) else None
    if mode == "herdr" and herdr_usable():
        return "herdr"
    if mode == "hc" and hc.binary():
        return "hc"
    return own


def launch(run: dict, dispatch: dict, kind: str, ddir: Path, *, cwd: Path, wait: bool = False,
           output: Path | None = None, images: list[Path] | None = None, include_dirs: list[Path] | None = None,
           prompt_file: Path | None = None, cli: str | None = None, external: bool = False,
           resume: dict | None = None, before_wait=None) -> dict:
    """Start `office _supervise` for a dispatch, in a Herdr pane when running
    inside Herdr (visible delegation), else in an hc terminal when running inside herdr-core, else as a
    detached process. With `wait`, `before_wait` runs once the agent has started, in every launch form, before the
    wait for its end (a reviewer's startup canary, #1516)."""
    if dispatch.get("adapter_id") == "hermes":
        _refresh_hermes_providers()  # every launch form starts here: a pane agent too (#1700)
    spec = {"dispatch_id": dispatch["id"], "kind": kind, "cwd": str(cwd), "output": str(output) if output else None,
            "images": [str(i) for i in images or []], "include_dirs": [str(d) for d in include_dirs or []],
            "prompt_file": str(prompt_file or ddir / "brief.md"), "log_path": str(ddir / "output.log")}
    # The supervisor always finds its spec here, whatever directory holds the brief.
    write_launch_spec(run, dispatch["id"], spec)
    con = db.connect()
    try:
        with db.transaction(con, run["id"]):
            con.execute("UPDATE dispatches SET log_path=COALESCE(log_path, ?) WHERE id=?", (spec["log_path"], dispatch["id"]))
    finally:
        con.close()
    if not (cli or resume):
        _assign_session(dispatch)
    argv, extra = frontdoor.current_argv()
    sup = argv + ["_supervise", dispatch["id"]]
    env = dict(os.environ)
    env.update(extra)
    env.pop(frontdoor.HOP_ENV, None)
    env.pop(_WORKER_TAG, None)  # only the agent carries a dispatch's id (worker_env): it names the processes to stop
    launcher = os.environ.get("OFFICE_LAUNCHER", "auto")
    backend = pane_backend(run)
    use_herdr, use_hc = backend == "herdr", backend == "hc"
    if cli and not use_herdr:
        _launch_notice(run, dispatch, f"--cli needs a herdr session; left external instead. Start it by hand: {cli}")
        external = True
    if resume and output:
        resume = _resume_with_reply_access(dispatch, kind, resume, cwd, include_dirs, output)
    if resume and not (use_herdr or use_hc):
        # A native resume reopens the session in a pane; never fall back to a
        # fresh headless session under the resume's name (R7).
        _launch_notice(run, dispatch, "resume needs a herdr session; left external. Start it by hand: "
                       f"{resume.get('herdr_kind')} {shlex.join(resume.get('argv') or [])}")
        external = True
    if resume:
        spec["resume_findings"] = resume.get("findings") or ""
    if external or (kind == "worker" and os.environ.get("OFFICE_WORKER_LAUNCHER") == "external"):
        # Hosted outside Office's process control (an interactive session the
        # user or a test drives). A worker is live until it submits; a reviewer
        # ends when its output file is written.
        return _launch_external(run, dispatch, kind, spec, ddir, sup, env, cwd, wait=wait, announce=external,
                                before_wait=before_wait)
    # The brief tells the agent to source agent.env whichever way it starts (the Herdr path rewrites it identically).
    write_agent_env(run, dispatch, ddir, worker=kind == "worker", harness_env=_harness_env(run, dispatch, spec))
    if launcher == "sync":
        # Deterministic mode for tests and fixtures: supervise in the foreground.
        _record_launch(run, dispatch["id"], launcher="sync", pid=os.getpid())
        _supervise_in_process(dispatch["id"], cwd, extra)
        return _awaited(dispatch["id"], before_wait, timeout=5) if wait else {"launcher": "sync"}
    headless = "process"
    if use_herdr:
        if resume:
            # office rerun --resume: the harness's own resume argv for the parent's session.
            inter = (list(resume.get("argv") or []), resume.get("herdr_kind") or kind)
        elif cli:
            # The user's exact argv; herdr supplies the executable from --kind.
            argv_cli = shlex.split(cli)
            inter = (argv_cli[1:], Path(argv_cli[0]).name)
        else:
            inter = _interactive(dispatch, kind, cwd, include_dirs, output=output)
        label = pane_label(run, dispatch, kind)
        no_pane = "no herdr pane could be opened"
        try:
            pane = _herdr_pane(run, cwd, label=label, dispatch_id=dispatch["id"]) if inter else None
        except ValueError as exc:
            pane, no_pane = None, f"{no_pane}: {exc}"
        if inter and not pane:
            spec["fallback_reason"] = no_pane
            write_launch_spec(run, dispatch["id"], spec)
            _launch_notice(run, dispatch, f"{no_pane}; running headless instead")
            if resume:
                _headless_resume(run, dispatch, kind, spec, resume)
        if pane and inter and adapters.pane_hosts_supervisor(adapters.load_all().get(dispatch.get("adapter_id") or ""), kind):
            started = _pane_supervise(run, dispatch, spec, sup, pane, cwd, ddir, label=label)
            if started:
                return _awaited(dispatch["id"], before_wait) if wait else started
            headless = "process-fallback"
        elif pane:
            started = _herdr_agent_start(run, dispatch, spec, env, inter, pane, cwd, ddir, label=label)
            if started:
                if wait:
                    return _awaited(dispatch["id"], before_wait)
                return started
            if cli:
                # Running the adapter's own argv headless would not be what the user asked for.
                _launch_notice(run, dispatch, f"--cli agent did not start in herdr; left external. Start it by hand: {cli}")
                return _launch_external(run, dispatch, kind, spec, ddir, sup, env, cwd, wait=wait, announce=False,
                                        before_wait=before_wait)
            # The agent never came up in the pane: fall back to a plain process,
            # and keep that visible on the dispatch (its notice says why).
            headless = "process-fallback"
            if resume:
                _headless_resume(run, dispatch, kind, spec, resume)
    elif use_hc:
        if resume:
            # hc has no native resume form: the headless resume (or its fresh-session notice) runs in the terminal.
            _headless_resume(run, dispatch, kind, spec, resume)
        started = _hc_supervise(run, dispatch, spec, sup, extra, cwd, ddir, kind=kind)
        if started:
            return _awaited(dispatch["id"], before_wait) if wait else started
        headless = "process-fallback"
    log = open(ddir / "supervisor.log", "ab")
    try:
        proc = portable.popen_detached(sup, cwd=str(paths.run_dir(run["id"])), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       env=env, close_fds=True)
    finally:
        log.close()
    _record_launch(run, dispatch["id"], launcher=headless, pid=proc.pid)
    if wait:
        _wait_supervisor(proc, before_wait)
        return _wait_terminal(dispatch["id"])
    return {"launcher": headless, "pid": proc.pid}


CANARY_STOP_GRACE = 10.0  # seconds a supervisor whose reviewer failed its canary gets to end before it is killed


def _wait_supervisor(proc: subprocess.Popen, before_wait=None) -> None:
    """Wait for a headless supervisor to end. When `before_wait` (a reviewer's startup canary, #1516) reports a failed
    launch, the canary has already asked the supervisor to stop; the wait is then bounded, and a supervisor still
    running past the grace (the stop itself failed) has its process group killed, so the launch never blocks on it."""
    if not (before_wait and before_wait()):
        proc.wait()
        return
    try:
        proc.wait(timeout=CANARY_STOP_GRACE)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            portable.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=CANARY_STOP_GRACE)


def _pane_supervise(run: dict, dispatch: dict, spec: dict, sup: list[str], pane: str, cwd: Path, ddir: Path, *,
                    label: str | None = None) -> dict | None:
    """Host the headless supervisor in a visible pane (`interactive.supervisor`): the pane shell sources the
    dispatch identity and runs `office _supervise`, which runs the harness's headless form (plan mode for the agy
    reviewer), captures its stdout as the reply, checks the worktree and applies the wall cap. None when the pane
    shell never ran the line: the caller then runs the same supervisor as a detached process."""
    env_file = write_agent_env(run, dispatch, ddir, worker=spec["kind"] == "worker", harness_env=_harness_env(run, dispatch, spec))
    line = f". {shlex.quote(str(env_file))} && cd {shlex.quote(str(cwd))} && {shlex.join(sup)}"
    mismatch = _pane_identity_mismatch(run, dispatch, pane, cwd, check_cwd=False)
    if mismatch:
        spec["fallback_reason"] = f"pane-mismatch: {mismatch}"
        write_launch_spec(run, dispatch["id"], spec)
        _launch_notice(run, dispatch, f"pane-mismatch: {mismatch}; running headless instead")
        return None
    spec["supervisor"] = "pane"  # the gate reads this form's stdout log as the headless path does
    _record_launch_form(run, dispatch, spec, "herdr", ["herdr", "pane", "run", pane, line], transport="pane shell",
                        herdr_kind=None, brief_delivery="argv prompt (headless supervisor in the pane)")
    _herdr_quiet("pane", "run", pane, line)
    spec["pane"] = pane
    write_launch_spec(run, dispatch["id"], spec)
    _record_launch(run, dispatch["id"], launcher="herdr", pane_id=pane)
    _pane_ledger(run, dispatch, pane, agent=None, kind=None, worktree=cwd, session_id=None)
    return {"launcher": "herdr", "pane": pane, "supervisor": "pane"}


def _hc_placement(run: dict) -> dict[str, str]:
    """The herdr-app space and tab labels an hc launch copies so it shows beside the orchestrator: read from the
    orchestrator's own terminal when this process is it, else from the run's launcher record."""
    rec = read_launcher_record(run)  # pane_backend(run) has just recorded the orchestrator's terminal when it is this one
    if rec.get("backend") == "hc" and not rec.get("legacy"):
        found = {hc.LABEL_SPACE: rec.get("hc_space"), hc.LABEL_TAB: rec.get("hc_tab")}
        if found[hc.LABEL_SPACE] and not found[hc.LABEL_TAB] and rec.get("hc_terminal"):
            found[hc.LABEL_TAB] = hc.app_tab(rec["hc_terminal"])  # a record written before tabs were recorded
    elif not _agent_process(run) and os.environ.get("HC_TERMINAL_ID"):
        found = hc.placement(os.environ.get("HC_TERMINAL_ID"))
    else:
        found = {}
    return {k: v for k, v in found.items() if isinstance(v, str) and v}


def _hc_line(env_file: Path, cwd: Path, sup: list[str], log: str) -> str:
    """The shell line an hc terminal runs: drop any herdr pane identity the core passed on, source the dispatch identity, run the supervisor beside a tail of its
    output log (so the terminal shows progress), and exit with the supervisor's code. A hangup or TERM stops the
    supervisor, which records its own `signal` end."""
    return (f"unset {' '.join(hc.HERDR_PANE_VARS)}; "  # the core's inherited herdr pane is not this terminal's
            f". {shlex.quote(str(env_file))} && cd {shlex.quote(str(cwd))} || exit 97; "
            f": >> {shlex.quote(log)}; {shlex.join(sup)} & sp=$!; tail -n +1 -f {shlex.quote(log)} & tp=$!; "
            "trap 'kill $sp $tp 2>/dev/null' HUP INT TERM; wait $sp; rc=$?; sleep 1; kill $tp 2>/dev/null; exit $rc")


def _hc_start_wait() -> tuple[float, float]:
    """(seconds to wait for the supervisor to start, poll interval). A wait of 0 or less skips the handshake."""
    def number(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name, default))
        except ValueError:
            return default
    return number("OFFICE_HC_START_WAIT", 20.0), max(0.01, number("OFFICE_HC_START_POLL", 0.5))


def _hc_not_started(dispatch_id: str, address: str) -> str | None:
    """None once the supervisor in hc terminal `address` has started (it records its pid, or the dispatch already
    ended: a preflight failure ends it before any pid), else why it did not: the terminal finished first (the shell
    line failed before the supervisor ran) or the wait ran out. `hc run` answering only proves the terminal exists."""
    wait, poll = _hc_start_wait()
    if wait <= 0:
        return None
    deadline = time.monotonic() + wait
    while True:
        d = state_dispatch(dispatch_id)
        if d.get("supervisor_claim") or d.get("pid") or d.get("ended_at") or d["status"] in ("exited", "failed", "cancelled"):
            return None
        info = hc.call_json(["get", address])  # a failed lookup is not an answer: keep waiting for the deadline
        if info is not None and info.get("state") != "live":
            return f"the hc terminal {address} ended (exit {info.get('exit_code')}) before the supervisor started"
        if time.monotonic() >= deadline:
            return f"the supervisor did not start in hc terminal {address} within {wait:g}s"
        time.sleep(poll)


def _hc_supervise(run: dict, dispatch: dict, spec: dict, sup: list[str], extra: dict, cwd: Path, ddir: Path, *,
                  kind: str) -> dict | None:
    """Host the headless supervisor in a visible hc terminal, as `_pane_supervise` does in a herdr pane: the terminal
    sources agent.env, runs `office _supervise` and tails its log. The supervisor records its own pid, so liveness is
    the process's, exactly as for a detached launch. None when hc did not start it: the caller then runs the same
    supervisor as a detached process. The core's PATH is minimal, so the program is env with the caller's PATH."""
    env_file = write_agent_env(run, dispatch, ddir, worker=spec["kind"] == "worker", harness_env=_harness_env(run, dispatch, spec))
    labels = _hc_placement(run)  # the orchestrator's herdr-app space and tab; none, no label
    labels.update({hc.LABEL_TITLE: pane_label(run, dispatch, kind), hc.LABEL_RUN: run["id"], hc.LABEL_DISPATCH: dispatch["id"]})
    carried = [f"PATH={os.environ.get('PATH', '/usr/bin:/bin')}",
               *(f"{k}={v}" for k, v in extra.items() if k != frontdoor.HOP_ENV)]
    line = _hc_line(env_file, cwd, sup, spec["log_path"])
    argv = hc.run_argv(hc.terminal_name(dispatch["id"], kind), str(cwd), labels,
                       ["/usr/bin/env", *carried, "/bin/sh", "-c", line])
    spec["supervisor"] = "pane"  # the gate reads this form's stdout log as the headless path does
    _record_launch_form(run, dispatch, spec, "hc", ["hc", *argv], transport="hc terminal",
                        herdr_kind=None, brief_delivery="argv prompt (headless supervisor in an hc terminal)")
    address = hc.start(argv)
    if address:
        # Before the supervisor can be waited on or revoked: a revoke must find the launcher and the terminal.
        con = db.connect()
        try:
            with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
                con.execute("UPDATE dispatches SET launcher='hc', pane_id=? WHERE id=? AND ended_at IS NULL", (address, dispatch["id"]))
        finally:
            con.close()
    why = "no hc terminal could be opened" if not address else _hc_not_started(dispatch["id"], address)
    if why:
        if address:
            hc.remove_dispatch_terminal(address, dispatch["id"])  # label-checked; the fallback must not run beside it
        spec.pop("supervisor", None)
        spec["fallback_reason"] = why
        write_launch_spec(run, dispatch["id"], spec)
        _launch_notice(run, dispatch, f"{why}; running headless instead")
        return None
    spec["hc_terminal"] = address
    write_launch_spec(run, dispatch["id"], spec)
    _record_launch(run, dispatch["id"], launcher="hc", pane_id=address)
    return {"launcher": "hc", "pane": address, "supervisor": "pane"}


def _headless_resume(run: dict, dispatch: dict, kind: str, spec: dict, resume: dict) -> None:
    """A `rerun --resume` dispatch whose pane never came up. Resume the recorded
    session headless with the adapter's headless resume args when it declares
    them, else say it started fresh, and drop the parent's session id the
    dispatch inherited so the new session is recorded without a session.mismatch (#445)."""
    adapter = adapters.load_all().get(dispatch.get("adapter_id") or dispatch.get("harness") or "")
    session = resume.get("session_id")
    form = adapters.headless_resume_args(adapter, kind, session) if adapter and session else None
    if form:
        spec["headless_resume"] = form
        _launch_notice(run, dispatch, f"resumed headless: session {session} continues with the harness's resume form "
                                      "(no pane)")
    else:
        spec["headless_fresh"] = True
        _set_dispatch(dispatch["id"], session_id=None)
        dispatch["session_id"] = None
        _assign_session(dispatch)
        why = "no session id was recorded" if not session else "its adapter declares no headless resume form"
        _launch_notice(run, dispatch, f"the resume could not run in a pane and {why}: started a FRESH session, not "
                                      "a continuation of the parent's; the brief and the preserved worktree carry the task")
    write_launch_spec(run, dispatch["id"], spec)


def _supervise_in_process(dispatch_id: str, cwd: Path, extra: dict) -> None:
    """Run the supervisor here, under the environment and directory the
    `office _supervise` child would have had, and put both back afterwards."""
    from unittest import mock
    with mock.patch.dict(os.environ, extra), contextlib.chdir(cwd):
        os.environ.pop(frontdoor.HOP_ENV, None)
        supervise(dispatch_id)


def _spawn_agent(argv: list[str], cwd: str, env: dict, stdin: int) -> subprocess.Popen:
    """Start the harness process in its own session, its output piped back.
    The one place a harness child is created, so tests can replace it.

    On Windows the session is a job object (`portable.popen_group`): it holds every process the agent starts,
    whatever their parent, working directory or environment, as a POSIX process group does. This supervisor
    owns it, so the kernel ends the members when the supervisor exits or is killed, and a later command reads
    and ends them through the agent's recorded identity (`stop_worker_tree`). A launch that cannot be contained
    fails (`portable.ContainmentError`) with the agent never having run. `breakaway`: what Office itself
    detaches from inside the agent (the job runner its `office submit` kicks) leaves the job, as it leaves the
    group on POSIX by starting its own session."""
    # Popen's cwd leaves $PWD at the supervisor's directory; opencode takes its working
    # directory from $PWD, so the checkout would count as external and be denied.
    return portable.popen_group(portable.resolve_argv(argv, env.get("PATH")), cwd=cwd, stdin=stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env={**env, "PWD": str(cwd)}, breakaway=True)


def _launch_external(run: dict, dispatch: dict, kind: str, spec: dict, ddir: Path, sup: list[str], env: dict,
                     cwd: Path, *, wait: bool, announce: bool, before_wait=None) -> dict:
    worker = kind == "worker"
    write_agent_env(run, dispatch, ddir, worker=worker, harness_env=_harness_env(run, dispatch, spec))
    _record_launch(run, dispatch["id"], launcher="external")
    if announce:
        lines = launch_instructions(run, state_dispatch(dispatch["id"]), output=None if worker else spec.get("output"))
        _launch_notice(run, dispatch, "external " + ("executor" if worker else "reviewer") + ": " + " | ".join(lines))
    if worker:
        return {"launcher": "external"}
    # A reviewer: a detached watcher ends the dispatch once the output file is written.
    spec["external"] = True
    write_launch_spec(run, dispatch["id"], spec)
    log = open(ddir / "supervisor.log", "ab")
    try:
        watcher = portable.popen_detached(sup, cwd=str(paths.run_dir(run["id"])), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                          env=env, close_fds=True)
    finally:
        log.close()
    if wait:
        return _awaited(dispatch["id"], before_wait)
    return {"launcher": "external", "watcher_pid": watcher.pid}


def _awaited(dispatch_id: str, before_wait=None, *, timeout: float | None = None) -> dict:
    """`_wait_terminal`, after `before_wait` (a reviewer's startup canary, #1516) when there is one."""
    if before_wait:
        before_wait()
    return _wait_terminal(dispatch_id, timeout=timeout)


def state_dispatch(dispatch_id: str) -> dict:
    con = db.connect()
    try:
        return state.get_dispatch(con, dispatch_id)
    finally:
        con.close()


def watch_external_output(dispatch_id: str, spec: dict, *, poll: float | None = None) -> tuple:
    """(exit_code, classification) for an externally hosted reviewer: done once
    its output file is written and stops growing, or when the dispatch is
    cancelled (revoke). It waits on a person, so it has no timeout."""
    poll = float(os.environ.get("OFFICE_HERDR_POLL", "5")) if poll is None else poll
    output = Path(spec["output"])
    last = None
    while True:
        d = state_dispatch(dispatch_id)
        if d["status"] in ("exited", "failed", "cancelled"):
            return None, "cancelled" if d["status"] == "cancelled" else "duplicate_ignored"
        size = output.stat().st_size if output.is_file() else 0
        if size and size == last:
            return 0, "success"
        if not size:
            # A read-only reviewer (codex --sandbox read-only, claude without
            # Write) cannot create the file its brief names; the pointer tells
            # it to end its reply with the review, and its session transcript
            # keeps that reply. The person may start it in any directory, so
            # the brief path alone identifies the session.
            reply = _external_transcript_reply(d, spec)
            if reply:
                output.write_text(reply, encoding="utf-8")
                return 0, "success"
        last = size or None
        time.sleep(poll)


_VERDICT_LINE = re.compile(r"^\W*VERDICT\s*:", re.M)


def _external_transcript_reply(d: dict, spec: dict) -> str | None:
    """An external reviewer's final reply from its transcript, once it holds a
    VERDICT line (an earlier progress message is not the review)."""
    reply = transcript_reply(d, {**spec, "cwd": None})
    return reply if reply and _VERDICT_LINE.search(reply) else None


def _wall_cap_seconds(prof: dict) -> float | None:
    """The hard wall-clock limit for a headless agent: OFFICE_WORKER_MAX_MINUTES,
    else the profile's max_minutes, else none (headless agents are often silent
    until they finish, so there is no idle rule)."""
    raw = os.environ.get("OFFICE_WORKER_MAX_MINUTES") or prof.get("max_minutes")
    try:
        return float(raw) * 60 if raw else None
    except (TypeError, ValueError):
        return None


def _pane_wall_cap(d: dict, spec: dict) -> float | None:
    """The wall-clock limit for a pane-hosted agent, in seconds. A pane agent is
    capped only where its interactive form declares `wall_cap: true` (opencode: `mini`
    has no timeout of its own, as `run` has none); the limit is then the headless
    one, OFFICE_WORKER_MAX_MINUTES else the profile's max_minutes."""
    adapter = adapters.load_all().get(d.get("adapter_id") or "")
    prof = adapters.profile(adapter, spec.get("kind") or "worker") if adapter else None
    if not prof or not (prof.get("interactive") or {}).get("wall_cap"):
        return None
    return _wall_cap_seconds(prof)


def _interactive(dispatch: dict, kind: str, cwd: Path, include_dirs: list[Path] | None = None,
                 output: Path | None = None) -> tuple[list[str], str] | None:
    """The pane-hosted form of this dispatch's harness, or None (headless)."""
    adapter = adapters.load_all().get(dispatch.get("adapter_id") or "")
    if not adapter or not dispatch.get("model"):
        return None
    return adapters.interactive_argv(adapter, kind, model=dispatch["model"], effort=dispatch.get("effort") or "none",
                                     cwd=cwd, include_dirs=include_dirs, output=output,
                                     session_id=_assigned_session(dispatch))


def _harness_env(run: dict, dispatch: dict, spec: dict, *, strict: bool = False) -> dict[str, str]:
    """Environment a reviewer's harness needs for its per-dispatch permissions
    (an opencode agent file), from the launch spec; {} for the other harnesses.
    Writing the file here keeps the pane and headless launches on one definition.
    A file that cannot be written raises when `strict`: the pane launch and the
    headless supervisor both refuse to start the harness with the reason, since
    an unknown `--agent` may fall back to a default agent that can write anywhere.
    The non-strict callers only record the reason (agent.env is written either way)."""
    adapter = adapters.load_all().get(dispatch.get("adapter_id") or "")
    if not adapter:
        return {}
    # A pane agent Herdr cannot detect through the harness's PATH launcher (Hermes' shell wrapper) gets a shim first on PATH.
    launcher = adapters.pane_launch_env(adapter, paths.run_dir(run["id"]) / "dispatches" / dispatch["id"])
    if not spec.get("output"):
        return launcher
    try:
        return {**launcher, **adapters.reviewer_env(adapter, spec["kind"], cwd=Path(spec["cwd"]), output=Path(spec["output"]),
                                                     include_dirs=[Path(i) for i in spec.get("include_dirs") or []])}
    except adapters.AdapterError as exc:
        if strict:
            raise
        _launch_notice(run, dispatch, f"{exc}; Office will not start this reviewer without its per-dispatch permissions")
        return {}


def _export_line(key: str, value: str) -> str:
    """One `export` line of agent.env. On Windows the shell that sources it is Git Bash (a pane, Claude Code's Bash
    tool), whose PATH reads `/c/a:/c/b`: exporting Windows' own `C:/a;C:/b` form there leaves it unable to find any
    program, `office` included. So PATH is converted where `cygpath` exists, behind Git's own tools as a Git Bash
    prompt has them (portable.shell_run_args does the same for checks)."""
    quoted = shlex.quote(value)
    if key == "PATH" and portable.IS_WINDOWS:
        return ('export PATH="$(if command -v cygpath >/dev/null 2>&1; then '
                f'printf %s "/mingw64/bin:/usr/bin:$(cygpath -u -p {quoted})"; else printf %s {quoted}; fi)"\n')
    return f"export {key}={quoted}\n"


def write_agent_env(run: dict, dispatch: dict, ddir: Path, *, worker: bool = True,
                    harness_env: dict[str, str] | None = None) -> Path:
    """agent.env: the dispatch identity a pane-hosted agent sources before it
    starts, whether Office or the user launches it. `harness_env` is the
    harness's own per-dispatch settings (`_harness_env`)."""
    wenv = worker_env(run, dispatch, dispatch.get("role") if worker else "reviewer")
    if not worker:
        # Reviewers get no Office authority: they cannot submit or ack. They may hand back their own review
        # through `office review submit`, which honours only this dispatch's secret (#1030).
        for k in ("OFFICE_TASK_ID", "OFFICE_DISPATCH_ID"):
            wenv.pop(k, None)
        if dispatch.get("role") in review_submit.REVIEW_ROLES and dispatch.get("gate_id"):
            wenv.update(review_submit.token_env(run, dispatch))
    carry = {k: v for k, v in wenv.items() if k.startswith(("OFFICE_", "AUTO_OFFICE_", "XDG_")) or k in ("PYTHONPATH", "PATH", "PYTHONPYCACHEPREFIX")}
    carry.update(harness_env or {})
    env_file = ddir / "agent.env"
    prelude = adapters.shell_env_prelude(adapters.load_all().get(dispatch.get("adapter_id") or ""))
    env_file.write_text((f"{prelude}\n" if prelude else "")
                        + "".join(_export_line(k, v) for k, v in sorted(carry.items())),
                        encoding="utf-8", newline="\n")  # a shell sources this: no CRLF on Windows
    env_file.chmod(0o600)
    return env_file


# CSI sequences, OSC sequences (an OSC 8 hyperlink), and two-byte escapes.
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def _strip_ansi(text: str | None) -> str:
    return _CSI.sub("", text or "")


# An update notice holds the composer only when it asks for a choice. Codex and pi print a passive
# banner above a working composer on every start while an update is pending (#761, #790).
_UPDATE_MARKER = "update available"
_UPDATE_CHOICE = re.compile(r"^\s*[❯›>▸▶]\s*\d+[.)]\s", re.M)  # the selected option of a menu


def _startup_screen(text: str | None) -> str | None:
    clean = _strip_ansi(text)
    if _account_menu(clean):
        return ACCOUNT_SCREEN
    low = clean.lower()
    for marker, label in _STARTUP_SCREEN_MARKERS:
        if marker in low and not (marker == _UPDATE_MARKER and not _UPDATE_CHOICE.search(clean)):
            return label
    return None


def _herdr_fallback_notice(run: dict, dispatch: dict, spec: dict, ddir: Path, pane: str,
                           failure: str, why: str) -> None:
    """Preserve failed-pane evidence and hand recovery back to the orchestrator.

    The automatic workaround remains the existing headless fallback. The
    pane's last screen is saved to pane-tail.txt (#399); the pane itself, now
    abandoned, is closed when Office can prove it opened it for this dispatch
    and no other dispatch holds it.
    """
    # No agent is registered, so read the pane itself. Only the last screen
    # counts: older scrollback may mention any of the markers.
    view = "\n".join(_pane_read(pane).splitlines()[-40:]) or None
    tail = ddir / "pane-tail.txt"
    screen = _startup_screen(view)
    if view:
        atomic_write_text(tail, view + "\n", mode=0o600)  # an unredacted screen: private (#500)
    spec["failed_herdr_pane"] = pane
    spec["failed_herdr_snapshot"] = str(tail) if view else None
    spec["failed_herdr_screen"] = screen
    closed = bool(view) and _close_abandoned_pane(run, dispatch, pane)
    spec["failed_herdr_pane_closed"] = closed
    write_launch_spec(run, dispatch["id"], spec)
    observed = (f"; pane {pane} was waiting on {screen}" if screen
                else f"; pane {pane} snapshot saved to {tail}" if view
                else f"; pane {pane} could not be read")
    if closed:
        observed += f"; the abandoned pane is closed (its last screen is in {tail})"
    if not closed and not _pane_identity_mismatch(run, dispatch, pane, ddir, check_cwd=False):
        _herdr_rename(pane, pane_labels.shell_label(run, dispatch))
    inspect = f"read {tail}" if closed else f"inspect it with `herdr pane read {pane}`"
    recovery = (f"orchestrator recovery: {inspect}; do not auto-approve trust, "
                "credentials, or user-authority prompts; resolve a safe runtime blocker or choose another route, "
                "then follow `office status` / `office resume` instead of abandoning the run")
    spec["fallback_reason"] = f"{failure} ({why}){observed}"
    write_launch_spec(run, dispatch["id"], spec)
    _launch_notice(run, dispatch, f"{failure} ({why}){observed}; running headless instead. {recovery}")


def _close_abandoned_pane(run: dict, dispatch: dict, pane: str) -> bool:
    """Close the pane a failed Herdr start left behind once its dispatch runs
    headless. Never the caller's pane or the layout anchor, never a pane another
    open dispatch records or has reserved. False when it was kept."""
    if not pane or pane in (os.environ.get("HERDR_PANE_ID"), os.environ.get("OFFICE_HERDR_ANCHOR")):
        return False
    tab_file = paths.run_dir(run["id"]) / "herdr-tab.json"
    try:
        layout = json.loads(tab_file.read_text()) if tab_file.is_file() else {}
    except (OSError, ValueError):
        layout = {}
    if pane == layout.get("anchor"):
        return False
    con = db.connect()
    try:
        held = con.execute("SELECT 1 FROM dispatches WHERE pane_id=? AND id<>? AND ended_at IS NULL "
                           "AND status IN ('launching','running')", (pane, dispatch["id"])).fetchone()
        open_ids = {r["id"] for r in con.execute("SELECT id FROM dispatches WHERE run_id=? AND id<>? AND ended_at IS NULL "
                                                 "AND status IN ('launching','running')",
                                                 (run["id"], dispatch["id"])).fetchall()}
    finally:
        con.close()
    try:
        reserved = _reserved_panes(run, open_ids)
    except ValueError:
        return False  # an unreadable ledger cannot show the pane is free to close
    if held or pane in reserved:
        return False
    _herdr_quiet("pane", "close", pane)
    if _pane_exists(pane):
        return False
    with _pane_lock(run):
        # A closed pane left in the layout would be split from later and fail (review F1).
        try:
            layout = json.loads(tab_file.read_text()) if tab_file.is_file() else None
        except (OSError, ValueError):
            layout = None
        if layout:
            changed = False
            for key in ("panes", "foreign_panes"):
                items = layout.get(key)
                if isinstance(items, list) and pane in items:
                    layout[key] = [p for p in items if p != pane]
                    changed = True
            if changed:
                atomic_write_json(tab_file, layout)
        _unreserve_pane(run, pane)
    return True


def _identity_line(value: object) -> str:
    """Printable and bounded evidence from a pane or a reservation."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())[:200]


def _read_reservations(run: dict) -> dict[str, str]:
    """Pane -> holding dispatch from the run's reservation ledger.

    Runs created before reservation support have no ledger: that is empty. A
    ledger that exists but cannot be read, or is malformed, never authorizes a
    pane, so every reader and writer refuses on the ValueError.
    """
    path = paths.run_dir(run["id"]) / "herdr-reservations.json"
    if not path.exists():
        return {}
    try:
        held = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError("pane reservation evidence is unreadable") from exc
    if not isinstance(held, dict) or any(not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
                                          for k, v in held.items()):
        raise ValueError("pane reservation evidence is malformed")
    return held


def _reserved_by(run: dict, pane: str) -> str | None:
    return _read_reservations(run).get(pane)


def _reported_sessions(info: dict, record: dict) -> set[str]:
    """Every session id Herdr reports for a pane and its agent record."""
    running = info.get("agent")
    found = set()
    for node in (running if isinstance(running, dict) else {}, info, record):
        shown = node.get("agent_session")
        found.update(str(v) for v in (node.get("session_id"), node.get("agent_session_id"),
                                      shown.get("value") if isinstance(shown, dict) else None) if v)
    return found


def reported_identity(info: dict, record: dict | None = None) -> dict:
    """The cwd, agent and session Herdr reports for a pane (`pane get`) and, once
    known, its agent record (`agent get`); None when it reports none."""
    running = info.get("agent")
    record = record or {}
    shown = running.get("name") if isinstance(running, dict) else running
    return {"cwd": info.get("foreground_cwd") or info.get("cwd"), "agent": record.get("name") or shown,
            "session": min(_reported_sessions(info, record), default=None)}


def pane_snapshot(pane: str, agent: str | None = None) -> tuple[dict, dict]:
    """What Herdr reports for the pane and, when `agent` is named, for that agent."""
    info = _herdr_json(["pane", "get", pane]).get("pane")
    record = _herdr_json(["agent", "get", agent]).get("agent") if agent else None
    return (info if isinstance(info, dict) else {}), (record if isinstance(record, dict) else {})


def _pane_identity_mismatch(run: dict, dispatch: dict, pane: str, cwd: Path, *,
                            check_cwd: bool = True, agent: str | None = None, kind: str | None = None,
                            snapshot: tuple[dict, dict] | None = None) -> str | None:
    """Refuse a contradictory or unverifiable Herdr identity before crossing into a pane.

    A pane Herdr cannot describe is refused. With `agent` (delivery into a started
    agent) the pane must also prove it holds this dispatch's agent: Herdr's
    `pane get` reports the agent kind, so the name comes from the `agent get`
    record, which must be this agent's, in this pane, of this kind and session.
    cwd and session are checked when Herdr reports them, as not every version
    does and the dispatch-specific `_shell_run` marker confirms the setup ran.
    """
    try:
        holder = _reserved_by(run, pane)
    except ValueError as exc:
        return f"pane {pane} cannot be trusted: {exc}"
    if holder and holder != dispatch["id"]:
        return f"pane {_identity_line(pane)} belongs to dispatch {_identity_line(holder)}, not {dispatch['id']} ({dispatch.get('task_id')})"
    info, record = snapshot or pane_snapshot(pane, agent)
    if not info:
        return f"pane {_identity_line(pane)} cannot be inspected: Herdr reported no identity for it"
    actual = info.get("foreground_cwd") or info.get("cwd")
    if check_cwd and actual:
        expected = os.path.realpath(str(cwd))
        observed = os.path.realpath(str(actual))
        if observed != expected and not observed.startswith(expected.rstrip(os.sep) + os.sep):
            # A pane can report another task's path, never echo terminal control
            # sequences from an untrusted shell path into the operator output.
            return (f"pane {_identity_line(pane)} cwd {_identity_line(actual)} does not belong to {dispatch['id']} "
                    f"({dispatch.get('task_id')}); expected {_identity_line(cwd)}")
    running = info.get("agent")
    token = running.get("name") or running.get("kind") if isinstance(running, dict) else running
    if isinstance(running, dict) and not token:
        return f"pane {_identity_line(pane)} has an agent without a verifiable identity"
    if agent is None:
        return f"pane {pane} already runs an agent; shell setup is unsafe for {dispatch['id']}" if token else None
    if not token:
        return f"pane {_identity_line(pane)} reports no agent, so {agent} for dispatch {dispatch['id']} is unverified"
    if token not in (agent, kind or record.get("agent")):
        return (f"pane {_identity_line(pane)} runs {_identity_line(token)}, "
                f"not {_identity_line(agent)} for dispatch {dispatch['id']}")
    recorded_session = dispatch.get("session_id")
    if recorded_session and _reported_sessions(info, record) - {recorded_session}:
        return f"pane {pane} session does not match dispatch {dispatch['id']}"
    named = token == agent  # the pane itself names this agent; a bare kind needs the agent record to tie it
    if record.get("name") not in ((agent, None) if named else (agent,)):
        return (f"herdr does not report agent {_identity_line(agent)} for dispatch {dispatch['id']} "
                f"(pane {_identity_line(pane)})")
    listed_pane = record.get("pane_id")
    if listed_pane != pane and (listed_pane or not named):
        return (f"agent {_identity_line(agent)} is in pane {_identity_line(listed_pane or 'none')}, "
                f"not {_identity_line(pane)} for dispatch {dispatch['id']}")
    if kind and record.get("agent") not in (None, kind):
        return f"agent {_identity_line(agent)} is a {_identity_line(record['agent'])}, not {_identity_line(kind)}"
    return None


def _herdr_kind(run: dict, dispatch: dict) -> str | None:
    """The Herdr agent kind this dispatch was started with: recorded in its launch spec, else its harness."""
    try:
        spec = json.loads((paths.run_dir(run["id"]) / "dispatches" / dispatch["id"] / "launch.json").read_text())
        kind = ((spec.get("rendered_launches") or {}).get("herdr") or {}).get("herdr_kind")
    except (OSError, ValueError, AttributeError):
        kind = None
    return kind or dispatch.get("harness")


class PaneMismatch(Exception):
    """Herdr reports a pane identity that contradicts the dispatch about to be sent to."""


class FencedPane(str):
    """A pane id shown to be the dispatch's own. `guard` is the context manager every send into it passes through
    (`_send_guard`); `submit_prompt(..., pane=<FencedPane>)` uses it."""
    guard: Callable[[], contextlib.AbstractContextManager]


def _send_guard(run: dict, dispatch: dict, pane: str) -> Callable[[], contextlib.AbstractContextManager]:
    """A context manager for one send into `pane`. It holds the run's pane lock only for that
    send (one bounded herdr command) and re-checks the reservation inside it: a pane freed and
    reassigned to another dispatch while a delivery waited is never typed into. Delivery waits
    (agent UI, landing probes, Enter retries) run outside the lock, so they cannot starve
    other launches' pane picks."""
    @contextlib.contextmanager
    def guard():
        with _pane_lock(run):
            try:
                holder = _reserved_by(run, pane)
            except ValueError as exc:
                raise PaneMismatch(f"pane {_identity_line(pane)} cannot be trusted: {exc}") from None
            if holder and holder != dispatch["id"]:
                raise PaneMismatch(f"pane {_identity_line(pane)} was reassigned to dispatch {_identity_line(holder)}, "
                                   f"not {dispatch['id']} ({dispatch.get('task_id')})")
            yield
    return guard


def _guarded_herdr(guard):
    """`_herdr_quiet`, each call made inside `guard` (a send guard) when there is one."""
    if guard is None:
        return lambda *args: _herdr_quiet(*args)

    def send(*args: str) -> None:
        with guard():
            _herdr_quiet(*args)
    return send


@contextlib.contextmanager
def fenced_pane(run: dict, dispatch: dict):
    """Yield the dispatch's recorded pane (a `FencedPane`) once its reported cwd, agent kind and name, and session are
    shown to be this dispatch's own; else raise PaneMismatch. The pane lock is held for the check only: send a
    prompt into the pane with `submit_prompt(..., pane=pane)`, which passes each send through `pane.guard` to
    re-check the reservation inside the lock immediately before it."""
    pane = dispatch["pane_id"]
    worktree = dispatch.get("worktree")
    with _pane_lock(run):
        mismatch = _pane_identity_mismatch(run, dispatch, pane, Path(worktree or ""), check_cwd=bool(worktree),
                                           agent=herdr_agent_name(dispatch["id"]), kind=_herdr_kind(run, dispatch))
    if mismatch:
        raise PaneMismatch(mismatch)
    fenced = FencedPane(pane)
    fenced.guard = _send_guard(run, dispatch, pane)
    yield fenced


def _herdr_agent_start(run: dict, dispatch: dict, spec: dict, env: dict, inter: tuple[list[str], str], pane: str,
                       cwd: Path, ddir: Path, *, retried: bool = False, label: str | None = None) -> dict | None:
    """Start the real harness in the pane with `herdr agent start`, hand it a
    one-line brief pointer, and leave a detached watcher to record the end.
    The pane runs the agent itself, never a shell wrapper around it."""
    args, herdr_kind = inter
    name = herdr_agent_name(dispatch["id"])
    worker = spec["kind"] == "worker"
    mismatch = _pane_identity_mismatch(run, dispatch, pane, cwd, check_cwd=False)
    if mismatch:
        spec["fallback_reason"] = f"pane-mismatch: {mismatch}"
        spec["prompt_landed"] = False
        write_launch_spec(run, dispatch["id"], spec)
        _launch_notice(run, dispatch, f"pane-mismatch: {mismatch}; no shell command or brief sent")
        return None
    # The pane's shell does not inherit this process's environment: source the
    # dispatch identity into it first, so the agent's own `office submit` works.
    try:
        harness_env = _harness_env(run, dispatch, spec, strict=True)
    except adapters.AdapterError as exc:
        # No agent file means no write fence: never start the harness in the pane.
        _herdr_fallback_notice(run, dispatch, spec, ddir, pane, "the reviewer's per-dispatch permissions "
                               "could not be written", str(exc))
        return None
    env_file = write_agent_env(run, dispatch, ddir, worker=worker, harness_env=harness_env)
    setup = f". {shlex.quote(str(env_file))} && cd {shlex.quote(str(cwd))}"
    if not _shell_run(pane, setup, ddir / "shell-ready"):
        _herdr_fallback_notice(run, dispatch, spec, ddir, pane, f"the shell in pane {pane} never ran Office's setup "
                               "line (env and cd)", f"within {_shell_timeout():g}s")
        return None
    mismatch = _pane_identity_mismatch(run, dispatch, pane, cwd)
    if mismatch:
        spec["fallback_reason"] = f"pane-mismatch: {mismatch}"
        spec["prompt_landed"] = False
        write_launch_spec(run, dispatch["id"], spec)
        _launch_notice(run, dispatch, f"pane-mismatch: {mismatch}; agent and brief were not started")
        return None
    _record_launch_form(run, dispatch, spec, "herdr",
                        ["herdr", "agent", "start", name, "--kind", herdr_kind, "--pane", pane, "--", *args],
                        transport="herdr agent prompt pointer", herdr_kind=herdr_kind,
                        brief_delivery="herdr agent prompt (brief pointer)")
    try:
        proc = subprocess.run(["herdr", "agent", "start", name, "--kind", herdr_kind, "--pane", pane, "--", *args],
                              capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        proc = subprocess.CompletedProcess(exc.cmd, 1, "", f"timeout: {exc}")
    except (OSError, subprocess.SubprocessError) as exc:
        _herdr_fallback_notice(run, dispatch, spec, ddir, pane, "herdr agent start failed", str(exc))
        return None
    add_dirs = _launch_add_dirs(args, cwd)
    trusted = lambda p: _trustable(run, p, add_dirs)  # noqa: E731

    def on_trust(folder: str | None) -> None:
        _record_auto_trust(run, dispatch, pane, folder or str(cwd), "add-directory" if folder else "folder")

    # Claude's account-switch dialog is answered on the user's standing order, not claude.auto_trust (#1483).
    claude = "claude" in (herdr_kind, dispatch.get("harness"))

    def on_account(step: str, choice: str) -> None:
        _record_account_answer(run, dispatch, pane, step, choice)

    if proc.returncode != 0 and claude and "agent_not_ready" in (proc.stdout or "") + (proc.stderr or "") \
            and _account_menu(_pane_visible(pane)) and _answer_startup_account(pane, name, _land_timeout(), on_account):
        # Held on "This session belongs to another account": answered with Copy, the agent is up.
        proc = subprocess.CompletedProcess(proc.args, 0, "", "")
    if proc.returncode != 0 and trusted(cwd) and "agent_not_ready" in (proc.stdout or "") + (proc.stderr or "") \
            and _answer_startup_trust(pane, name, _land_timeout(), owned=trusted, on_trust=on_trust):
        # The harness opened Office's own worktree on its folder-trust dialog and Herdr
        # stopped waiting; the dialog is answered and the agent is up (330605a8).
        proc = subprocess.CompletedProcess(proc.args, 0, "", "")
    if proc.returncode != 0 and re.search(r"agent_not_ready|\btimeout\b", (proc.stdout or "") + (proc.stderr or "")):
        # Held on an interactive startup screen: keep the pane and let the
        # orchestrator answer it before falling back to headless (#510).
        from office import startup
        held = startup.hold(run, dispatch, spec, pane, name, herdr_kind, ddir)
        write_launch_spec(run, dispatch["id"], spec)
        if held == "ready":
            proc = subprocess.CompletedProcess(proc.args, 0, "", "")
        elif held == "cancelled":
            _close_abandoned_pane(run, dispatch, pane)
            return {"launcher": "herdr", "agent": name, "pane": pane, "cancelled": True}
        elif held == "fallback":
            sp = spec["startup_prompt"]
            _herdr_fallback_notice(run, dispatch, spec, ddir, pane, f"startup prompt {sp['id']} ({sp['screen']}) "
                                   f"held herdr agent {name}", sp.get("resolution") or "not answered")
            return None
    if proc.returncode != 0:
        why = (proc.stdout or proc.stderr or "").strip()[:200]
        if "agent_pane_busy" in why and not retried:
            # The pane still holds an agent (a finished session herdr keeps):
            # split a fresh one and try once more before going headless (#200 B7).
            try:
                fresh = _herdr_fresh_pane(run, cwd, pane, dispatch_id=dispatch["id"], label=label)
            except ValueError:
                fresh = None  # the ledger cannot vouch for a new pane: fall back below
            if fresh:
                return _herdr_agent_start(run, dispatch, spec, env, inter, fresh, cwd, ddir, retried=True, label=label)
        _herdr_fallback_notice(run, dispatch, spec, ddir, pane, "herdr agent start failed", why)
        return None
    spec.update({"herdr_agent": name, "pane": pane})
    write_launch_spec(run, dispatch["id"], spec)
    _record_launch(run, dispatch["id"], launcher="herdr", pane_id=pane)
    _record_pane_agent_group(run, dispatch["id"], pane)
    # A PR recorded between the first label and the pane id landing is missed by relabel_task_panes.
    fresh_label = pane_label(run, dispatch, dispatch.get("kind") or "")
    if fresh_label != label or retried:
        _herdr_rename(pane, fresh_label)
    # An id Office assigned at launch is already recorded; only a harness that
    # takes none needs herdr to report the one it started.
    session = dispatch.get("session_id")
    if not session:
        session = _started_session(proc.stdout) or _capture_session(name)
        if session:
            session = _record_session(run, dispatch, session, source="herdr")
    if not session and not dispatch.get("resumed_from"):
        # Herdr often reports none for codex (#406), while codex prints it in
        # its startup banner: read it there, before any prompt is sent.
        found = _banner_session(pane, adapters.load_all().get(dispatch.get("adapter_id") or ""), ddir / "shell-ready")
        if found:
            session = _record_session(run, dispatch, found, source="output")
    _pane_ledger(run, dispatch, pane, agent=name, kind=herdr_kind, worktree=cwd, session_id=session)
    # A long brief pasted as the prompt does not land; a one-line pointer does.
    if worker and spec.get("resume_findings") is not None and dispatch.get("kind") == "planner":
        # A resumed planner already holds its brief; hand it the plan revision delta (#1459).
        pointer = (f"Office resumed your planning session for a plan revision: {spec['resume_findings'][:600]} "
                   f"The revision brief is at {spec['prompt_file']}. Revise the plan, then run: office submit")
    elif worker and spec.get("resume_findings") is not None:
        # A resumed session already knows the task; hand it the findings and the updated brief.
        pointer = (f"Office resumed this session. Open findings: {spec['resume_findings'][:600]} "
                   f"The updated brief is at {spec['prompt_file']}. Fix them, then run: office submit")
    elif worker:
        pointer = (f"Read and carry out the brief at {spec['prompt_file']} exactly. "
                   "When the work and its checks are complete, run: office submit")
    else:
        images = f" Inspect each evidence image: {' '.join(spec['images'])}." if spec.get("images") else ""
        pointer = review_submit.pointer(spec["output"], prompt_file=spec["prompt_file"], images=images)
    from office import transcripts
    sent_at = time.time()

    def seen_cb() -> bool:
        try:
            return transcripts.prompt_seen(dispatch.get("harness") or herdr_kind, marker=spec["prompt_file"],
                                           cwd=_session_cwd(spec, dispatch.get("harness") or herdr_kind, cwd), since=sent_at)
        except Exception:  # a landing probe must never abort the launch
            return False

    # The lock is held for the identity check only. Delivery waits (agent UI, landing
    # probes) run unlocked; each send re-checks the reservation inside the pane lock.
    with _pane_lock(run):
        snapshot = pane_snapshot(pane, name)
        mismatch = _pane_identity_mismatch(run, dispatch, pane, cwd, agent=name, kind=herdr_kind, snapshot=snapshot)
    reported = reported_identity(*snapshot)
    spec["pane_evidence"] = {"pane": pane, "dispatch": dispatch["id"],
                            "task": dispatch.get("task_id"), "expected_worktree": str(cwd),
                            "reported_cwd": reported["cwd"], "reported_agent": reported["agent"],
                            "reported_session": reported["session"], "mismatch": mismatch}
    landed = False
    guard = _send_guard(run, dispatch, pane)
    codex_reviewer = not worker and dispatch.get("harness") == "codex"
    enter_budget = [1] if codex_reviewer else None
    if not mismatch:
        try:
            landed = _deliver_prompt(name, pane, pointer, answer_trust=trusted(cwd), seen=seen_cb,
                                     owned=trusted, on_trust=on_trust,
                                     answer_account=claude, on_account=on_account,
                                     guard=guard, max_enter_tries=1 if codex_reviewer else None,
                                     enter_budget=enter_budget)
        except PaneMismatch as exc:
            mismatch = str(exc)
            spec["pane_evidence"]["mismatch"] = mismatch
    if not landed and not mismatch:
        landed, mismatch = _settle_unlanded_pointer(run, dispatch, spec, name, pane, pointer, seen_cb, guard,
                                                    worker=worker, enter_budget=enter_budget)
        if mismatch:
            spec["pane_evidence"]["mismatch"] = mismatch
    if mismatch:
        # Once an agent starts, never launch a racing headless copy.
        spec["identity_failure"] = mismatch
        _launch_notice(run, dispatch, f"pane-mismatch: {mismatch}; brief NOT sent; "
                       f"inspect pane {pane} and use office revoke {dispatch.get('task_id') or dispatch['id']}")
    spec["prompt_landed"] = landed
    write_launch_spec(run, dispatch["id"], spec)
    if not session and landed and not dispatch.get("resumed_from"):
        # The session's own transcript now records the prompt naming this brief.
        session = _transcript_session(run, dispatch, spec, herdr_kind, cwd, since=sent_at)
    if not session:
        # Not a launch failure: the agent runs. Recorded where `office inspect` shows it.
        con = db.connect()
        try:
            with db.transaction(con, run["id"]):
                state.emit(con, run, "launch.session", f"{dispatch.get('task_id') or dispatch['id']}: no session id "
                           f"was reported by herdr, the agent's startup banner or its transcript for {name}; "
                           "office rerun --resume will refuse it", audience="runtime",
                           task_id=dispatch.get("task_id"), dispatch_id=dispatch["id"])
        finally:
            con.close()
    log = open(ddir / "supervisor.log", "ab")
    try:
        watcher = portable.popen_detached(frontdoor.current_argv()[0] + ["_supervise", dispatch["id"]],
                                          cwd=str(paths.run_dir(run["id"])), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                          env=env, close_fds=True)
    finally:
        log.close()
    return {"launcher": "herdr", "pane": pane, "agent": name, "watcher_pid": watcher.pid, "prompt_landed": landed}


def _settle_unlanded_pointer(run: dict, dispatch: dict, spec: dict, name: str, pane: str, pointer: str, seen,
                             guard, *, worker: bool, enter_budget: list[int] | None = None) -> tuple[bool, str | None]:
    """(landed, pane mismatch) after the delivery gave up on `pointer`. An idle agent whose composer holds it gets
    Enter through the fenced, bounded path `submit_prompt` uses, never the text again (#790). A pointer Enter cannot
    submit is reported and a reviewer is marked for one retry on the same route (`retry_same_route`)."""
    # A pi-harness pane can keep the already-submitted brief in scrollback.
    # Never promote a stale composer match into an actionable "send Enter"
    # notice while Herdr says the agent is doing work (#583).
    sample = _herdr_agent_sample(name)
    working = bool(sample and (sample.get("status") == "working" or sample.get("busy") is True))
    view = _pane_view(name)
    # No Enter for an agent herdr no longer reports: the key would go to the pane's shell.
    if sample is None or not _composer_holds(view, pointer):
        if working:
            # The pointer is gone from the composer and herdr says the agent is working on something: it most
            # likely took the brief. Telling the orchestrator to re-prompt it would deliver the brief twice (#583).
            spec["landing_unconfirmed_working"] = True
            return False, None
        _describe_unconfirmed_prompt(run, dispatch, name, pane, pointer, view)
        return False, None
    if working:
        # Codex can report working while its prompt is still typed. Only its
        # bottom `›` input row, with no busy footer, proves this is actionable;
        # a Claude-style composer or text above the input is scrollback (#583).
        if not (_codex_composer_holds(view, pointer) and not _pane_busy(view)):
            spec["landing_unconfirmed_working"] = True
            return False, None
    try:
        got = _submit_held(name, pane, pointer, _land_timeout(), baseline_ctx=_ctx_k(view), baseline_screen=view,
                           seen=seen, herdr=_guarded_herdr(guard),
                           max_tries=1 if not worker and dispatch.get("harness") == "codex" else None,
                           enter_budget=enter_budget)
    except PaneMismatch as exc:
        return False, str(exc)
    if got == "landed":
        return True, None
    if not worker:
        spec["retry_same_route"] = "held-pointer"
    _describe_unconfirmed_prompt(run, dispatch, name, pane, pointer, _pane_view(name),
                                 enter_tried=True, retry=not worker)
    return False, None


def _describe_unconfirmed_prompt(run: dict, dispatch: dict, name: str, pane: str, pointer: str,
                                 view: str | None, *, enter_tried: bool = False, retry: bool = False) -> None:
    """Emit action only after liveness proved the agent is not working (#583). `enter_tried`: Office already
    pressed Enter and the pointer is still there; `retry`: the reviewer gate runs it again on the same route."""
    if _composer_holds(view, pointer):
        # Prompting again would submit the pointer twice.
        typed = f"brief pointer is typed but unsubmitted in herdr agent {name} (pane {pane})"
        if enter_tried:
            typed += " after Office pressed Enter"
        again = "; the reviewer gate retries it once on the same route if it stays unsubmitted" if retry else ""
        _launch_notice(run, dispatch, f"{typed}; submit it: herdr pane send-keys {pane} Enter{again}")
    else:
        screen = _startup_screen(view)
        title = ("folder-trust dialog" if screen == TRUST_SCREEN else screen if screen == EXTERNAL_IMPORTS_SCREEN
                 else f"{screen} screen")
        why = (f" the {title} holds the composer; review or skip it in the pane and"
               if screen else "")
        _launch_notice(run, dispatch, f"brief pointer did not land in herdr agent {name} (pane {pane});{why} "
                                      f"re-prompt it: office prompt {dispatch['id']} -- {shlex.quote(pointer)}")


def _herdr_agent_sample(name: str) -> dict | None:
    """One `herdr agent get` sample: {"status", "content_hash"}, or None when
    the agent is gone (its process exited)."""
    try:
        proc = subprocess.run(["herdr", "agent", "get", name], capture_output=True, text=True, timeout=30)
        res = json.loads(proc.stdout or "{}").get("result") or {}
    except (OSError, subprocess.SubprocessError, ValueError):
        # Unreadable is not idle: busy stays unknown (None), which never settles.
        return {"status": "unknown", "content_hash": None, "busy": None}
    agent = res.get("agent") or res
    if proc.returncode != 0 or not agent:
        return None
    read = _herdr_agent_text(name)
    status = agent.get("status") or agent.get("agent_status")
    text_busy = None if read is None else _pane_busy(read)
    busy = None if read is None else (status == "working" or text_busy)
    return {"status": status, "content_hash": sha256_obj(read), "busy": busy, "text_busy": text_busy}


def _herdr_agent_text(name: str, *extra: str) -> str | None:
    """Pane text, or None when it could not be read."""
    try:
        proc = subprocess.run(["herdr", "agent", "read", name, *extra], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


# Footer text a harness shows only while a turn is running. agy's reported
# status is not a liveness signal (it reads idle mid-turn); its pane is.
BUSY_MARKERS = ("esc to cancel", "esc to interrupt")
# Current Claude Code shows no footer while working, only a spinner status
# line with an elapsed time: "✽ Harmonizing… (1m 2s)". Without this every
# working Claude pane read as idle (#200 B14).
_SPINNER = re.compile(r"(?:…|\.\.\.)\s*\(\s*(?:\d+h\s*)?(?:\d+m\s*)?\d+s\b")


# A Claude footer segment counting the pane's own background work:
# "· 1 shell, 3 monitors still running", "2 shells", "3 monitors". The pane is
# waiting on them, not stalled. Bare counts must be a whole segment so prose
# like "ran 1 shell command" does not match.
_BG_COUNTS = r"\d+ (?:shells?|monitors?)(?:, \d+ (?:shells?|monitors?))*"
_BACKGROUND = re.compile(
    rf"(?:^|[·•|])\s*{_BG_COUNTS}(?:\s+still running\s*$|\s*(?:[·•|]|$))", re.I | re.M)
# Only the footer region: a count scrolled up in the history is stale.
BACKGROUND_TAIL_LINES = 8


def _background_running(text: str) -> bool:
    tail = [ln for ln in (text or "").splitlines() if ln.strip()][-BACKGROUND_TAIL_LINES:]
    return bool(_BACKGROUND.search("\n".join(tail)))


def _pane_busy(text: str) -> bool:
    low = (text or "").lower()
    return (any(m in low for m in BUSY_MARKERS) or bool(_SPINNER.search(text or ""))
            or _background_running(text))


# Claude Code stops on its session limit and sits on a screen like
# "You've hit your session limit · resets 9:30pm (Asia/Manila)". The weekly
# "You've used 95% of your weekly limit" line is a warning, not a stop, and is
# deliberately not matched (#253).
# agy stops on an empty account with "Your AI credits balance is too low to continue." (#608, #1194).
_LIMIT_HIT = re.compile(r"(?:usage|session|5-hour) limit reached|hit your (?:session|usage) limit"
                        r"|credits? balance is too low|out of (?:ai )?credits", re.I)
# "resets 9:30pm (Asia/Manila)" or the older "limit will reset at 9:30pm".
_LIMIT_RESETS = re.compile(r"\breset(?:s|\s+at)\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)(?:\s*\(([^)]+)\))?", re.I)
LIMIT_TAIL_LINES = 40
# Lines that show the turn moved past the limit: an echoed prompt ("> continue",
# not the composer box, which starts with a border) or new assistant output.
_LIMIT_ACTIVITY = re.compile(r"^\s*(?:[>❯]\s+\S|[●⏺]\s+\S)")
# How many non-blank lines above the limit line its fingerprint hashes, and what
# is stripped from them first: spinner glyphs and running timers or token
# counters, which tick on an otherwise unchanged screen.
LIMIT_CONTEXT_LINES = 15
_LIMIT_NOISE = re.compile(
    r"[·✢✳✶✻✽*⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]"
    r"|\(\s*(?:\d+h\s*)?(?:\d+m\s*)?\d+s\b[^)]*\)"
    r"|\b\d+(?:\.\d+)?\s*(?:ms|h|m|s)\b"
    r"|[↑↓]\s*[\d.,]+\s*k?\s*tokens")


def _limit_fingerprint(lines: list[str]) -> str:
    """sha256 of the up to LIMIT_CONTEXT_LINES non-blank lines just above the
    limit line, normalized. A new limit after a `continue` has the echo and new
    output above it, so it hashes differently from the screen it replaced."""
    import hashlib
    kept = [ln for ln in (_LIMIT_NOISE.sub("", ln).rstrip() for ln in lines) if ln.strip()]
    return hashlib.sha256("\n".join(kept[-LIMIT_CONTEXT_LINES:]).encode()).hexdigest()


def _wall_to_utc(day, hour: int, minute: int, tz) -> datetime:
    """A wall-clock time on `day` in `tz` as UTC. `tz` None is the host's zone,
    resolved for that date (time.mktime with tm_isdst=-1), so its DST applies."""
    if tz is not None:
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz).astimezone(timezone.utc)
    naive = datetime(day.year, day.month, day.day, hour, minute)
    return datetime.fromtimestamp(time.mktime((*naive.timetuple()[:8], -1)), timezone.utc)


def _usage_limit(text: str | None, now: datetime | None = None) -> dict | None:
    """The session-limit stop shown in the last pane lines, or None.
    {"resets_at": aware UTC datetime or None, "label": "9:30pm (Asia/Manila)",
    "tz": zone name, "local": "21:30", "fingerprint": hash of the screen above
    the limit line}. A reset without a zone is in the host's zone; a reset time
    already past rolls to the next day."""
    all_lines = (text or "").splitlines()
    offset = max(len(all_lines) - LIMIT_TAIL_LINES, 0)
    lines = all_lines[offset:]
    last = max((i for i, ln in enumerate(lines) if _LIMIT_HIT.search(ln)), default=None)
    if last is None:
        return None
    # A limit counts only while it is the latest state on screen: a prompt echo,
    # spinner, busy footer or new assistant output below it means the agent went on.
    if any(_LIMIT_ACTIVITY.search(ln) or _pane_busy(ln) for ln in lines[last + 1:]):
        return None
    out = {"resets_at": None, "label": None, "tz": None, "local": None,
           "fingerprint": _limit_fingerprint(all_lines[:offset + last])}
    found = next((m for m in map(_LIMIT_RESETS.search, lines[last:last + 3]) if m), None)
    if found is None:
        return out
    out["label"] = found.string[found.start(1):found.end()].strip()
    hour, minute, meridiem, zone = int(found.group(1)), int(found.group(2) or 0), found.group(3).lower(), found.group(4)
    if not 1 <= hour <= 12 or minute > 59:
        return out
    hour = hour % 12 + (12 if meridiem == "pm" else 0)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tz = None
    if zone:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(zone.strip())
        except Exception:
            # An explicit zone that cannot be resolved is not the host's: never guess a time.
            return out
    today = now.astimezone(tz).date() if tz is not None else datetime.fromtimestamp(now.timestamp()).date()
    at = _wall_to_utc(today, hour, minute, tz)
    if at <= now:
        at = _wall_to_utc(today + timedelta(days=1), hour, minute, tz)
    local = at.astimezone(tz) if tz is not None else datetime.fromtimestamp(at.timestamp()).astimezone()
    out.update(resets_at=at, tz=getattr(tz, "key", None) or local.tzname() or "local",
               local=local.strftime("%H:%M"))
    return out


def herdr_agent_name(dispatch_id: str) -> str:
    """Herdr agent names must match [a-z][a-z0-9_-]{0,31}; dispatch ids start
    with an uppercase D, which herdr rejects."""
    return re.sub(r"[^a-z0-9_-]", "-", f"office-{dispatch_id}".lower())[:32]


# Codex opens a folder it has not been told to trust on a "Trust this folder?"
# dialog. Until it is answered the composer is empty, so a prompt sent then is
# lost while `agent prompt` succeeds and `agent get` can read `working`.
TRUST_DIALOG_MARKERS = ("trust this folder", "quick safety check", "is this a project you created or one you trust")
# Claude Code's per-directory prompt for an `--add-dir` it has not trusted (#1239): "Adding a new directory:
# <path> ... Is this a directory you created or one you trust?" with "No, exit" / "Yes, add it". Its answer
# holds for the session only. Office answers it only for a directory it owns for this run.
ADD_DIR_MARKER = "adding a new directory"
# The ctx figure in a Claude status line ("ctx: 12k · $0.03"): it rises from
# 0k once a prompt reaches the model, which is a landed signal in a pane too
# narrow to show the busy footer.
_CTX_RE = re.compile(r"\bctx:\s*(\d+(?:\.\d+)?)\s*k\b", re.I)


def _trust_dialog(text: str | None) -> bool:
    low = _strip_ansi(text).lower()
    return any(m in low for m in (*TRUST_DIALOG_MARKERS, ADD_DIR_MARKER))


def _add_dir_target(text: str | None) -> str | None:
    """The directory an "Adding a new directory" prompt names, rejoined across the pane's line wraps, or None
    when the screen is not that prompt or the path cannot be read whole."""
    lines = [ln.strip() for ln in _strip_ansi(text).splitlines()]
    starts = [i for i, ln in enumerate(lines) if ln.lower().startswith("adding a new directory")]
    if not starts:
        return None
    head = lines[starts[-1]].split(":", 1)
    parts = [head[1].strip()] if len(head) == 2 and head[1].strip() else []
    for ln in lines[starts[-1] + 1:]:
        if not ln and not parts:
            continue  # the live pane draws a blank line between the heading and the path (#1260)
        if not ln or ln.lower().startswith(("this session", "is this a directory")):
            break
        parts.append(ln)
    path = "".join(parts)
    if path.startswith(("~/", "~\\")):
        path = str(Path.home()) + path[1:]  # Claude Code may abbreviate the home directory
        if portable.IS_WINDOWS:
            path = os.path.normpath(path)  # one separator: the prompt may draw `/` below a backslash home
    return path if os.path.isabs(path) else None  # `/x` anywhere; `C:\x` on Windows


def _ctx_k(text: str | None) -> float | None:
    found = _CTX_RE.findall(text or "")
    return float(found[-1]) if found else None


def _pane_view(name: str) -> str | None:
    return _herdr_agent_text(name, "--source", "visible", "--lines", "40")


def _agent_up(pane: str, name: str | None = None) -> bool:
    """Herdr detects an agent in the pane, or reports the named agent in a
    known state: its UI is up, so typed text goes to the agent's composer and
    not to the pane's shell."""
    if (_herdr_json(["pane", "get", pane]).get("pane") or {}).get("agent"):
        return True
    if not name:
        return False
    res = _herdr_json(["agent", "get", name])
    agent = res.get("agent") or res
    status = (agent.get("status") or agent.get("agent_status")) if isinstance(agent, dict) else None
    return status in ("idle", "working", "blocked", "done")


def _screen_shape(text: str | None) -> str:
    """The screen's words, with what ticks on an unchanged screen (spinner glyphs,
    timers, counters) removed, so two reads compare equal until the text changes."""
    return " ".join(re.sub(r"[^A-Za-z]+", " ", _strip_ansi(text)).split())


def _landed_in(text: str | None, baseline_ctx: float | None, baseline_screen: str | None = None,
               prompt: str | None = None) -> bool:
    """A busy footer proves the prompt landed only when it was not already on the
    pre-prompt screen (`baseline_screen`): a live executor mid-turn shows one anyway,
    so the screen must also have changed, and not merely by the prompt sitting typed
    in the composer (`prompt`). Without a baseline the footer alone counts."""
    if text is None or _startup_screen(text):
        return False
    if _pane_busy(text):
        if baseline_screen is None or not _pane_busy(baseline_screen):
            return True
        if (_screen_shape(text) != _screen_shape(baseline_screen)
                and not (prompt and _composer_holds(text, prompt))):
            return True
    ctx = _ctx_k(text)
    return ctx is not None and ctx > (baseline_ctx or 0)


def _prompt_landed(name: str, timeout: float, *, baseline_ctx: float | None = None,
                   baseline_screen: str | None = None, prompt: str | None = None, seen=None,
                   account: bool = False) -> str:
    """'landed' once the pane shows a busy footer (a screen that already had one
    before the prompt must also have changed from `baseline_screen`), the Claude
    status line's ctx rises above its pre-prompt value, or the harness transcript
    logs the prompt (`seen`); 'trust' when a folder-trust dialog holds the composer;
    else '' at the deadline. `agent prompt` returning without error proves
    nothing, and neither does a `working` status: codex reports it while the
    trust dialog holds the composer empty, and agy reads `idle` mid-turn.
    With `account` (#1483): 'account' when Claude's account-switch menu is up, 'nothing-sent'
    when its "nothing was sent" notice appeared since `baseline_screen`."""
    deadline = time.time() + timeout
    stale_notice = account and _account_notice(baseline_screen)
    while True:
        text = _pane_view(name)
        if account and _account_menu(text):
            return "account"
        if _startup_screen(text):
            return "trust"
        if account and not stale_notice and _account_notice(text):
            return "nothing-sent"
        if _landed_in(text, baseline_ctx, baseline_screen, prompt):
            return "landed"
        if seen is not None and seen():
            return "landed"
        if time.time() >= deadline:
            return ""
        time.sleep(1)


# Trust dialogs Office answers in a row at one launch: the workspace one, then one per added directory (#1239).
MAX_TRUST_ANSWERS = 4


def _await_agent_ui(name: str, pane: str, timeout: float, *, answer_trust: bool, herdr, owned=None,
                    on_trust=None, answer_account: bool = False, on_account=None) -> str:
    """Wait for the agent's UI before anything is sent. 'ready' once herdr sees
    the agent in the pane; 'trust' when a folder-trust dialog is up that Office
    may not answer; 'down' when no agent appeared by the deadline. A dialog on
    an Office-owned directory is answered with option 1 (Trust and continue);
    an added-directory prompt only when `owned` accepts the directory it names.
    With `answer_account` (Claude panes, #1483) Claude's account-switch dialog is answered
    with Copy and the wait goes on; `on_account(step, label)` records each answer."""
    deadline = time.time() + timeout
    answered = accounts = 0
    while True:
        text = _pane_view(name)
        if answer_account and accounts < MAX_ACCOUNT_ANSWERS and _account_menu(text):
            accounts += len(_answer_account(pane, lambda: _pane_view(name), herdr, on_account)) or 1
            continue
        if _startup_screen(text) and not _trust_dialog(text):
            return "trust"  # hook trust and updates always need a user decision
        if _trust_dialog(text):
            if not answer_trust or answered >= MAX_TRUST_ANSWERS:
                if time.time() >= deadline:
                    return "trust"
            else:
                if not _confirm_trust(pane, lambda: _pane_view(name), herdr, text, owned=owned, on_trust=on_trust):
                    return "trust"  # no trust option could be selected
                answered += 1
        elif _agent_up(pane, name):
            return "ready"
        if time.time() >= deadline:
            return "down"
        time.sleep(1)


# The selected option of a startup dialog: Claude "❯ Yes, I trust this folder",
# codex "> 1. Trust and continue".
_CURSOR = re.compile(r"^\s*[❯›>▸▶]\s*(?:\d+[.)]\s*)?(\S.*?)\s*$")
_DECLINE = re.compile(r"\b(?:no|exit|quit|cancel|skip|without|don'?t|do not)\b", re.I)


def _selected_option(text: str | None) -> str | None:
    lines = _strip_ansi(text).splitlines()[-40:]
    picked = [m.group(1) for ln in lines if (m := _CURSOR.match(ln))]
    return picked[-1] if picked else None


def _trust_selected(option: str | None, *, add_dir: bool = False) -> bool:
    low = (option or "").strip().lower()
    # The trust option itself, or a plain "Yes, proceed/continue"; never any other "Yes, ..."
    # a startup screen offers (an MCP server, terms). "Yes, add it" only on an added-directory prompt.
    ok = ("trust" in low or re.match(r"yes,?\s+(?:proceed|continue)\b", low)
          or (add_dir and re.match(r"yes,?\s+add it\b", low)))
    return bool(low) and bool(ok) and not _DECLINE.search(low)


def _confirm_trust(pane: str, read, herdr, text: str | None = None, *, owned=None, on_trust=None) -> bool:
    """Move a folder-trust dialog's selection onto its trust option and confirm it.
    Current Claude Code preselects "No, exit", so a bare Enter would quit the
    agent; Enter is pressed only once the selected option is the trust one.
    `text` is a screen the caller already read. An added-directory prompt (#1239)
    is answered only when `owned(<the directory it names>)` is true: never for a
    directory Office does not own for this run, such as its state home. `on_trust(<directory or None>)` is
    called once Enter confirms the trust option (None: the workspace dialog), to record it (#1350)."""
    if text is None or _selected_option(text) is None or not _trust_dialog(text):
        # The first frame may be blank, unreadable or half-drawn too (R3-11).
        text = _settled(read, None)
    target = _add_dir_target(text)
    add_dir = ADD_DIR_MARKER in _strip_ansi(text).lower()
    if add_dir and (target is None or owned is None or not owned(target)):
        return False
    for key in ("down", "down", "up", "up", "up", None):
        text = read() if text is None else text
        if not _trust_dialog(text) or (add_dir and _add_dir_target(text) != target):
            return False
        option = _selected_option(text)
        if _trust_selected(option, add_dir=add_dir):
            # A frame read right after a key can predate the redraw: confirm only when a
            # fresh, complete frame still shows the trust option selected.
            again = _settled(read, None)
            if (_trust_dialog(again) and _trust_selected(_selected_option(again), add_dir=add_dir)
                    and (not add_dir or _add_dir_target(again) == target)):
                herdr("pane", "send-keys", pane, "Enter")
                if on_trust is not None:
                    on_trust(target if add_dir else None)
                return True
            text = again
            continue
        if key is None or option is None:
            return False
        herdr("pane", "send-keys", pane, key)
        text = _settled(read, option)
    return False


def _settled(read, before: str | None) -> str:
    """The first complete frame (the dialog with a selection) whose selection differs from
    `before`; a blank, half-drawn or unreadable frame is read again. After the settle time
    (OFFICE_HERDR_KEY_SETTLE, default twice OFFICE_HERDR_KEY_DELAY) the last frame read is
    returned (the list end: the key moved nothing)."""
    delay = float(os.environ.get("OFFICE_HERDR_KEY_DELAY", "1"))
    deadline = time.time() + float(os.environ.get("OFFICE_HERDR_KEY_SETTLE", 2 * delay))
    last = ""
    while True:
        text = read()
        option = _selected_option(text) if _trust_dialog(text) else None
        if option is not None:
            last = text
            if option != before:
                return text
        if time.time() >= deadline:
            return last or text
        time.sleep(0.2)


def _answer_startup_trust(pane: str, name: str, timeout: float, owned=None, on_trust=None) -> bool:
    """`herdr agent start` gave up on an agent held by a folder-trust dialog
    (`agent_not_ready`): answer it, and each further trust dialog up to
    MAX_TRUST_ANSWERS (an added-directory prompt only for a directory `owned`
    accepts, #1239), then wait until Herdr reports the agent ready. True when
    the agent is up past the dialogs."""
    read = lambda: _pane_visible(pane)  # noqa: E731  the screen now, not scrollback (review F4)
    if not _confirm_trust(pane, read, _herdr_quiet, owned=owned, on_trust=on_trust):
        return False
    answered = 1
    deadline = time.time() + timeout
    while True:
        text = read()
        if _trust_dialog(text) and _selected_option(text) is not None:
            if answered >= MAX_TRUST_ANSWERS or not _confirm_trust(pane, read, _herdr_quiet, text, owned=owned,
                                                                   on_trust=on_trust):
                return False
            answered += 1
            continue
        res = _herdr_json(["agent", "get", name])
        agent = res.get("agent") or res  # flat or nested, as _agent_up reads it (review F5)
        status = (agent.get("status") or agent.get("agent_status")) if isinstance(agent, dict) else None
        if status in ("idle", "working", "done") and not _trust_dialog(read()):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(1)


def _account_menu(text: str | None):
    """Claude's account-switch menu or its confirm screen (#1483), answerable now, or None."""
    from office import account_dialog
    return account_dialog.menu(text)


def _account_notice(text: str | None) -> bool:
    """Claude's "nothing was sent" notice for a message typed while the account dialog was open."""
    from office import account_dialog
    return account_dialog.nothing_sent(text)


def _answer_account(pane: str | None, read, herdr, on_account=None, *, name: str | None = None) -> list:
    """Answer Claude's account-switch dialog with Copy (an "always"/"permanently" option first), never
    Exit, Go Back or Use current account (#1483). Keys go to `pane`, else to agent `name`. Returns the
    (step, label) pairs answered."""
    from office import account_dialog

    def send(target, key):
        if pane:
            herdr("pane", "send-keys", pane, key)
        else:
            herdr("agent", "send-keys", name, key)

    return account_dialog.answer(pane or name or "", lambda: read() or "", send, max_steps=MAX_ACCOUNT_ANSWERS,
                                 on_answer=on_account)


def _answer_startup_account(pane: str, name: str, timeout: float, on_account=None) -> bool:
    """`herdr agent start` gave up on a Claude pane held by the account-switch dialog (#1483): answer it,
    then wait until Herdr reports the agent ready. True when the agent is up past the dialog."""
    read = lambda: _pane_visible(pane)  # noqa: E731  the screen now, not scrollback
    if not _answer_account(pane, read, _herdr_quiet, on_account):
        return False
    deadline = time.time() + timeout
    while True:
        text = read()
        if _account_menu(text):
            # A menu that keeps coming back is answered only until the deadline, never for ever.
            if time.time() >= deadline or not _answer_account(pane, read, _herdr_quiet, on_account):
                return False
            continue
        res = _herdr_json(["agent", "get", name])
        agent = res.get("agent") or res
        status = (agent.get("status") or agent.get("agent_status")) if isinstance(agent, dict) else None
        if status in ("idle", "working", "done") and not _startup_screen(text):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(1)


# The audit callback for account-dialog answers inside `submit_prompt` when its caller passed none (#1483).
_ACCOUNT_AUDIT: contextvars.ContextVar = contextvars.ContextVar("office_account_audit", default=None)


@contextlib.contextmanager
def account_audit(on_account):
    """Record each account-switch answer `submit_prompt` makes in this block with `on_account(step, label)`."""
    token = _ACCOUNT_AUDIT.set(on_account)
    try:
        yield
    finally:
        _ACCOUNT_AUDIT.reset(token)


def _record_account_answer(run: dict, dispatch: dict | None, pane: str, step: str, label: str) -> None:
    """Audit one account-switch dialog step Office answered (#1483). A failed write never aborts the launch."""
    dispatch = dispatch or {}
    who = dispatch.get("task_id") or dispatch.get("id") or "orchestrator"
    try:
        con = db.connect()
        try:
            with db.transaction(con, run["id"]):
                state.emit(con, run, "account.auto_answered",
                           f"{who}: Office answered Claude Code's account-switch {step} screen with '{label}' "
                           f"in pane {pane}", audience="runtime", task_id=dispatch.get("task_id"),
                           dispatch_id=dispatch.get("id"),
                           payload={"step": step, "label": label, "pane": pane, "run": run["id"],
                                    "dispatch": dispatch.get("id"), "harness": dispatch.get("harness")})
        finally:
            con.close()
    except Exception:  # noqa: BLE001  the audit row must never break a launch already under way
        pass


def _office_owned(run: dict, cwd: Path | str | None) -> bool:
    """A directory Office created for this run (dispatch dirs, review checkouts,
    task worktrees): Office may answer a harness's trust prompt for it."""
    if not cwd:
        return False
    try:
        where = Path(cwd).resolve()
        roots = [paths.run_dir(run["id"]).resolve(), (paths.worktrees_dir() / run["id"][:8]).resolve()]
    except OSError:
        return False
    return any(where == r or r in where.parents for r in roots)


def _launch_add_dirs(args: list[str], cwd: Path | str | None = None) -> list[str]:
    """The directories a launch argv passes with `--add-dir <dir>` or `--add-dir=<dir>` that Office itself adds
    for every reader (read_scope guidance dirs, e.g. ~/.claude/rules), minus the launch's own `cwd`. Any other
    added dir (the launch cwd, a plan's reference-image folder that may be the user's repo or $HOME) is never
    trusted on the user's behalf; Office-owned dirs are trusted as such anyway."""
    out: list[str] = []
    for i, arg in enumerate(args):
        if arg == "--add-dir" and i + 1 < len(args):
            out.append(args[i + 1])
        elif arg.startswith("--add-dir="):
            out.append(arg.split("=", 1)[1])
    try:
        guidance = {d.resolve() for d in read_scope.guidance_dirs()}
        here = Path(cwd).resolve() if cwd else None
        return [d for d in out if d and Path(d).expanduser().is_absolute()
                and Path(d).expanduser().resolve() in guidance and Path(d).expanduser().resolve() != here]
    except OSError:
        return []


def _trustable(run: dict, folder: Path | str | None, add_dirs: list[str] | tuple[str, ...] = ()) -> bool:
    """Office may answer a folder-trust prompt for `folder` (#1350): only while the run's claude.auto_trust is
    on, and only for a directory Office owns for the run or one of `add_dirs` (`_launch_add_dirs`: the guidance
    dirs this launch passed) exactly; a directory below an added one is not covered."""
    if not folder or not office_config.auto_trust(run):
        return False
    if _office_owned(run, folder):
        return True
    try:
        where = Path(folder).resolve()
        return any(where == Path(d).expanduser().resolve() for d in add_dirs)
    except OSError:
        return False


def _record_auto_trust(run: dict, dispatch: dict, pane: str, folder: str, prompt: str) -> None:
    """Audit one folder-trust prompt Office answered (#1350). A failed write never aborts the launch."""
    tid = dispatch.get("task_id") or dispatch["id"]
    try:
        con = db.connect()
        try:
            with db.transaction(con, run["id"]):
                state.emit(con, run, "trust.auto_answered",
                           f"{tid}: Office answered Claude Code's {prompt} trust prompt for {folder} in pane {pane} "
                           "(claude.auto_trust)", audience="runtime", task_id=dispatch.get("task_id"),
                           dispatch_id=dispatch["id"],
                           payload={"folder": folder, "pane": pane, "prompt": prompt, "run": run["id"],
                                    "dispatch": dispatch["id"], "harness": dispatch.get("harness")})
        finally:
            con.close()
    except Exception:  # noqa: BLE001  the audit row must never break a launch already under way
        pass


def _herdr_quiet(*args: str) -> None:
    """Run a herdr command whose failure must not escape: the agent is already
    recorded as launched, so a hung or missing herdr must not abort the caller."""
    try:
        subprocess.run(["herdr", *args], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def _land_timeout() -> float:
    return float(os.environ.get("OFFICE_HERDR_LAND_TIMEOUT", "30"))


def _shell_timeout() -> float:
    return float(os.environ.get("OFFICE_HERDR_SHELL_TIMEOUT", "30"))


def _pane_tty(pid: int) -> str | None:
    """The terminal device of a pane's shell (`/dev/ttys005`, `/dev/pts/3`)."""
    try:
        name = subprocess.run(["ps", "-o", "tty=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return f"/dev/{name}" if name and not name.startswith("?") else None


def _shell_at_line_editor(pane: str) -> bool | None:
    """Whether the pane's shell is reading a command line in its line editor:
    it owns the terminal and has switched it to raw input (no canonical mode,
    no echo), which zle, readline and fish do only once the rc files are done.
    False while the shell is still starting (an instant prompt keeps echo on)
    or a command is running; None when the terminal cannot be inspected."""
    if termios is None:
        return None
    info = _herdr_json(["pane", "process-info", "--pane", pane]).get("process_info") or {}
    pid = info.get("shell_pid")
    if not pid:
        return None
    if info.get("foreground_process_group_id") != pid:
        return False
    tty = _pane_tty(pid)
    if not tty:
        return None
    try:
        fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            lflag = termios.tcgetattr(fd)[3]
        finally:
            os.close(fd)
    except (OSError, termios.error):
        return None
    return not lflag & (termios.ICANON | termios.ECHO)


def _shell_run(pane: str, command: str, marker: Path, timeout: float | None = None) -> bool:
    """Run `command` in the pane's shell and confirm it ran. A freshly split
    pane draws its prompt before the shell reads input (zsh with an instant
    prompt), and a `pane run` sent then is dropped, queued until the rc files
    finish, or left typed on the line. The command touches `marker` once it has
    run; until it does, it is sent again, so it must be safe to run twice.

    A resend waits for the shell's line editor. While the shell is still
    starting, the first line is queued in the terminal, and a resend would
    queue a copy plus a Ctrl-U that cuts the queued lines apart, leaving a
    broken line (often an unclosed quote) that swallows the agent command
    `herdr agent start` types next. At the line editor, Ctrl-C clears a line
    left typed, including a continuation (`quote>`) that Ctrl-U cannot leave;
    it is safe there because the rc files are done. When the terminal cannot
    be inspected, the line is cleared with Ctrl-U (a SIGINT during the rc
    files would abort them) and sent again. False when it never ran within
    OFFICE_HERDR_SHELL_TIMEOUT."""
    marker.unlink(missing_ok=True)
    line = f"{command} && touch {shlex.quote(str(marker))}"
    retry = float(os.environ.get("OFFICE_HERDR_SHELL_RETRY", "3"))
    deadline = time.time() + (_shell_timeout() if timeout is None else timeout)
    first = True
    while True:
        if first:
            _herdr_quiet("pane", "run", pane, line)
        else:
            editor = _shell_at_line_editor(pane)
            if editor is not False:
                _herdr_quiet("pane", "send-keys", pane, "ctrl+c" if editor else "ctrl+u")
                _herdr_quiet("pane", "run", pane, line)
        first = False
        until = min(deadline, time.time() + retry)
        while True:
            if marker.exists():
                return True
            if time.time() >= until:
                break
            time.sleep(0.25)
        if time.time() >= deadline:
            return False


# Claude shows a long paste in its composer as this placeholder, not the text.
_PASTE_PLACEHOLDER = re.compile(r"\[Pasted text #\d+")
# The composer sits at the bottom of the pane; a long pointer wraps over many rows.
_COMPOSER_ROWS = 20
# A held pointer matches on any window this long of its letters and digits, so
# a composer that mangled its start (a dropped "Read and ") still counts.
_HELD_WINDOW = 24


def _squash(text: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", (text or "").lower())


def _composer_holds(text: str | None, prompt: str) -> bool:
    """Any part of the prompt sits typed but unsubmitted near the bottom of the
    pane. Trailing blank rows are skipped, and only letters and digits are
    compared, so the composer's wrapping, borders and prompt glyph (`>`, `›`,
    `│`) do not hide it."""
    if not text:
        return False
    rows = text.rstrip().splitlines()
    tail = "\n".join(rows[-_COMPOSER_ROWS:])
    if _PASTE_PLACEHOLDER.search(tail):
        return True
    want, have = _squash(prompt), _squash(tail)
    size = min(len(want), _HELD_WINDOW)
    return bool(want) and any(want[i:i + size] in have for i in range(len(want) - size + 1))


_BOX_RULE = re.compile(r"^\s*─{10,}")


def claude_box(screen: str | None) -> tuple[list[str], int, int] | None:
    """Claude's prompt box: the screen's lines that are not blank, and the indexes of the box's two rules in them."""
    lines = [line for line in (screen or "").splitlines() if line.strip()]
    rules = [i for i, line in enumerate(lines) if _BOX_RULE.match(line)]
    return (lines, rules[-2], rules[-1]) if len(rules) >= 2 else None


def claude_box_empty(screen: str | None) -> bool:
    box = claude_box(screen)
    return box is not None and [line.strip() for line in box[0][box[1] + 1:box[2]]] == ["❯"]


_CLAUDE_PROMPT_ROW = re.compile(r"^\s*[❯>]\s")
_CLAUDE_REPLY_ROW = re.compile(r"^\s*[⏺●]\s")


def _echoed(view: str | None, prompt: str, baseline: str | None) -> bool:
    """Claude took the prompt (#1759): it shows a submitted prompt right above its box, where it reads like one still
    typed. Proven only when the text is new on screen since it was sent, the box is empty, and Claude has answered below
    the prompt: text that is queued or belongs to a dialog has no answer under it."""
    if baseline is None or _composer_holds(baseline, prompt) or not claude_box_empty(view):
        return False
    lines, top, _ = claude_box(view)
    start = next((i for i in range(top - 1, -1, -1) if _CLAUDE_PROMPT_ROW.match(lines[i])), None)
    reply = next((i for i in range(start + 1, top) if _CLAUDE_REPLY_ROW.match(lines[i])), None) if start is not None else None
    return reply is not None and _composer_holds("\n".join(lines[start:reply]), prompt)


def _codex_composer_holds(text: str | None, prompt: str) -> bool:
    """Whether Codex's bottom `›` input row contains a held pointer."""
    if not text:
        return False
    rows = _strip_ansi(text).rstrip().splitlines()
    footer = next((i for i in range(len(rows) - 1, -1, -1)
                   if re.search(r"(?:context left|for shortcuts)", rows[i], re.I)), None)
    if footer != len(rows) - 1:
        return False
    start = next((i for i in range(footer - 1, -1, -1)
                  if re.match(r"^\s*›\s*", rows[i])), None)
    if start is None:
        return False
    composer_rows = rows[start:footer]
    if any(row.strip() and not (i == 0 or row.startswith(" "))
           for i, row in enumerate(composer_rows[1:], start=1)):
        return False
    return _composer_holds("\n".join(composer_rows), prompt)


def _press_enter(name: str, pane: str | None, herdr=_herdr_quiet) -> None:
    if pane:
        herdr("pane", "send-keys", pane, "Enter")
    else:
        herdr("agent", "send-keys", name, "Enter")


def _submit_held(name: str, pane: str | None, prompt: str, timeout: float, *, baseline_ctx: float | None = None,
                 baseline_screen: str | None = None, seen=None, herdr=_herdr_quiet,
                 max_tries: int | None = None, enter_budget: list[int] | None = None) -> str:
    """Submit a prompt left typed in the composer with Enter, never by sending
    the text again (that would submit it twice). `agent prompt` writes the text
    and Enter together; a TUI that is not ready to submit yet, or that takes the
    Enter as part of the paste, keeps the text. Returns 'landed'; 'absent' when
    the composer never held it; 'held' when it is still there after
    OFFICE_HERDR_ENTER_TRIES Enters; 'unknown' when the pane cannot be read
    at the end (at most once for Codex). A composer an Enter emptied counts as
    landed: the harness took the submit."""
    tries = int(os.environ.get("OFFICE_HERDR_ENTER_TRIES", "3"))
    if max_tries is not None:
        tries = min(tries, max_tries)
    if enter_budget is not None:
        tries = min(tries, enter_budget[0])
    delay = float(os.environ.get("OFFICE_HERDR_KEY_DELAY", "1"))
    wait = min(timeout, float(os.environ.get("OFFICE_HERDR_ENTER_WAIT", "5")))
    view = _pane_view(name)
    for n in range(tries):
        # An unreadable pane may still hold the prompt: press Enter, never
        # report it absent (that would type the prompt again).
        if view is not None and not _composer_holds(view, prompt):
            return "landed" if n else "absent"
        if _echoed(view, prompt, baseline_screen):
            return "landed"
        time.sleep(delay)
        if enter_budget is not None:
            enter_budget[0] -= 1
        _press_enter(name, pane, herdr)
        if _prompt_landed(name, wait, baseline_ctx=baseline_ctx, baseline_screen=baseline_screen,
                          prompt=prompt, seen=seen) == "landed":
            return "landed"
        view = _pane_view(name)
    if view is None:
        return "unknown"
    return "held" if _composer_holds(view, prompt) and not _echoed(view, prompt, baseline_screen) else "landed"


def submit_prompt(name: str, text: str, *, pane: str | None = None, guard=None,
                  max_enter_tries: int | None = None, answer_account: bool = True, on_account=None) -> str:
    """Send `text` to a live herdr agent with `agent prompt` and confirm it was
    submitted, pressing Enter for it when it is left in the composer. Returns
    'landed', 'held' (still unsubmitted after the bounded Enters) or '' (no
    landed signal, nothing left in the composer). Never sends the text twice, except once more
    after Claude's account-switch dialog swallowed it (#1483): the dialog is answered first,
    `on_account(step, label)` records each answer.
    `guard` (a fenced pane's `.guard`, taken from `pane` when it is one) wraps each send; it may raise PaneMismatch."""
    timeout = _land_timeout()
    herdr = _guarded_herdr(guard or getattr(pane, "guard", None))
    on_account = on_account or _ACCOUNT_AUDIT.get()
    read = lambda: _pane_view(name)  # noqa: E731
    screen = _pane_view(name)
    if answer_account and _account_menu(screen):
        _answer_account(pane, read, herdr, on_account, name=name)
        screen = _pane_view(name)
    baseline = _ctx_k(screen)
    herdr("agent", "prompt", name, text)
    got = _prompt_landed(name, timeout, baseline_ctx=baseline, baseline_screen=screen, prompt=text,
                         account=answer_account)
    if got == "landed":
        return "landed"
    if got in ("account", "nothing-sent"):
        resent = _resend_after_account(name, pane, text, herdr, read, on_account, got, baseline_ctx=baseline,
                                       baseline_screen=screen, timeout=timeout)
        if resent == "landed":
            return "landed"
        if resent == "unsent":
            return ""
    got = _submit_held(name, pane, text, timeout, baseline_ctx=baseline, baseline_screen=screen, herdr=herdr,
                       max_tries=max_enter_tries)
    return "" if got in ("absent", "unknown") else got


def _resend_after_account(name: str, pane: str | None, prompt: str, herdr, read, on_account, got: str, *,
                          baseline_ctx: float | None, baseline_screen: str | None, timeout: float,
                          seen=None) -> str:
    """Claude's account-switch dialog took a prompt (#1483): `got` is 'account' (the menu came up) or
    'nothing-sent' (the notice did). Answer any menu, then send the prompt once more, but only when the
    pane shows neither the prompt landed nor it held in the composer. 'landed'; 'held-check' (the prompt
    may sit in the composer: submit it with Enter, never type it again); 'resent' (sent again, no landed
    signal yet); 'unsent' (the menu is still up or the pane cannot be read: nothing was sent again)."""
    if got == "account":
        _answer_account(pane, read, herdr, on_account, name=name)
    view = read()
    if view is None or _account_menu(view):
        return "unsent"
    if _landed_in(view, baseline_ctx, baseline_screen, prompt) or (seen is not None and seen()):
        return "landed"
    if _composer_holds(view, prompt):
        return "held-check"
    after = view
    herdr("agent", "prompt", name, prompt)
    if _prompt_landed(name, timeout, baseline_ctx=_ctx_k(after), baseline_screen=after, prompt=prompt,
                      seen=seen) == "landed":
        return "landed"
    return "resent"


def _deliver_prompt(name: str, pane: str, pointer: str, *, answer_trust: bool = False, seen=None, guard=None,
                    max_enter_tries: int | None = None, enter_budget: list[int] | None = None, owned=None,
                    on_trust=None, answer_account: bool = False, on_account=None) -> bool:
    """Wait for the agent UI, send the one-line pointer and confirm it landed.
    A pointer left in the composer is submitted with Enter; a lost one is typed
    into the pane once and submitted (agy can drop a prompt sent right after
    `agent start` returns). Nothing is typed into a pane where herdr sees no
    agent: that text would go to the shell. `guard` (a send guard) wraps every
    send and may raise PaneMismatch. With `answer_account` (Claude panes, #1483) Claude's account-switch
    dialog is answered whenever it is up, and a pointer it swallowed is sent once more."""
    timeout = _land_timeout()
    herdr = _guarded_herdr(guard)
    ui = _await_agent_ui(name, pane, timeout, answer_trust=answer_trust, herdr=herdr, owned=owned, on_trust=on_trust,
                         answer_account=answer_account, on_account=on_account)
    if ui == "trust":
        return False
    screen = _pane_view(name)
    baseline = _ctx_k(screen)
    herdr("agent", "prompt", name, pointer)
    got = _prompt_landed(name, timeout, baseline_ctx=baseline, baseline_screen=screen, prompt=pointer, seen=seen,
                         account=answer_account)
    if got == "landed":
        return True
    resent = False
    if got in ("account", "nothing-sent"):
        again = _resend_after_account(name, pane, pointer, herdr, lambda: _pane_view(name), on_account, got,
                                      baseline_ctx=baseline, baseline_screen=screen, timeout=timeout, seen=seen)
        if again == "landed":
            return True
        if again == "unsent":
            return False
        resent = again == "resent"  # a second send already happened: it is never typed a third time
    elif got == "trust":
        # The dialog came up after the prompt was sent (a slow start): answer
        # it if Office may, then send the pointer again.
        if not answer_trust or not _confirm_trust(pane, lambda: _pane_view(name), herdr, _pane_view(name),
                                                  owned=owned, on_trust=on_trust):
            return False
        if _await_agent_ui(name, pane, timeout, answer_trust=False, herdr=herdr) != "ready":
            return False
        herdr("agent", "prompt", name, pointer)
        if _prompt_landed(name, timeout, baseline_ctx=baseline, baseline_screen=screen, prompt=pointer,
                          seen=seen) == "landed":
            return True
    if not _agent_up(pane, name):
        return False
    held = _submit_held(name, pane, pointer, timeout, baseline_ctx=baseline, baseline_screen=screen,
                        seen=seen, herdr=herdr, max_tries=max_enter_tries, enter_budget=enter_budget)
    if held != "absent" or resent:
        return held == "landed"
    # Look again right before typing: a pointer held in any form, or a pane
    # that cannot be read, is never typed a second time.
    view = _pane_view(name)
    if view is None or _composer_holds(view, pointer):
        return False
    # The composer is empty: the pointer was lost, so type it once. A TUI can
    # take an Enter that follows typed text too closely as part of the paste:
    # pause, submit, and submit once more if it still has not landed.
    herdr("pane", "send-text", pane, pointer)
    delay = float(os.environ.get("OFFICE_HERDR_KEY_DELAY", "1"))
    enter_tries = 2 if max_enter_tries is None else min(2, max_enter_tries)
    if enter_budget is not None:
        enter_tries = min(enter_tries, enter_budget[0])
    for _ in range(enter_tries):
        time.sleep(delay)
        if enter_budget is not None:
            enter_budget[0] -= 1
        herdr("pane", "send-keys", pane, "Enter")
        if _prompt_landed(name, timeout / 2, baseline_ctx=baseline, baseline_screen=screen,
                          prompt=pointer, seen=seen) == "landed":
            return True
    return False


def _watch_notice(dispatch_id: str, text: str) -> None:
    con = db.connect()
    try:
        d = state.get_dispatch(con, dispatch_id)
        run = state.get_run(con, d["run_id"])
    finally:
        con.close()
    _launch_notice(run, d, text)


def headless_fallbacks(con, run: dict) -> list[str]:
    """One line per live dispatch that was meant for a Herdr pane and runs headless
    instead, with why (launch.json `fallback_reason`). `office status` and `wait` show it."""
    out = []
    for d in con.execute("SELECT id, task_id, role FROM dispatches WHERE run_id=? AND ended_at IS NULL "
                         "AND status IN ('launching','running') AND launcher IN ('process','process-fallback') "
                         "ORDER BY started_at NULLS FIRST", (run["id"],)).fetchall():
        try:
            spec = json.loads((paths.run_dir(run["id"]) / "dispatches" / d["id"] / "launch.json").read_text())
        except (OSError, ValueError):
            continue
        reason = spec.get("fallback_reason") if isinstance(spec, dict) else None
        if reason:
            out.append(f"{d['task_id'] or d['role']} {d['id']} runs headless (herdr fallback): {reason[:300]}")
    return out


def _launch_notice(run: dict, dispatch: dict, text: str) -> None:
    """Record a launch problem where `office status` shows it."""
    con = db.connect()
    try:
        with db.transaction(con, run["id"]):
            state.emit(con, run, "launch", f"{dispatch.get('task_id') or dispatch['id']}: {text}",
                       task_id=dispatch.get("task_id"), dispatch_id=dispatch["id"])
    finally:
        con.close()


def _submitted(con, dispatch: dict) -> bool:
    """A submission that ends the session. One held at amendment_pending does
    not: the session still has to ack the amendment and resubmit (#200 B12)."""
    return bool(con.execute("SELECT 1 FROM revisions WHERE dispatch_id=? AND status<>'amendment_pending'",
                            (dispatch["id"],)).fetchone()
                or con.execute("SELECT 1 FROM plans WHERE run_id=? AND created_by=?",
                               (dispatch["run_id"], dispatch["id"])).fetchone())


def watch_herdr_agent(dispatch_id: str, spec: dict, *, poll: float | None = None, stable_samples: int = 3) -> tuple:
    """(exit_code, classification) for a pane-hosted agent. A submit or the
    output file ends the dispatch. The agent disappearing (process exit) ends
    it. For a reviewer, a single `done`/`idle` sample is never trusted: only
    `stable_samples` consecutive settled samples with unchanged pane content
    end it. A worker never ends on idle: an agent waiting on a background test
    run looks settled, and ending it started a second writer on the same
    worktree (#200 B10). An idle worker gets one notice instead."""
    poll = float(os.environ.get("OFFICE_HERDR_POLL", "5")) if poll is None else poll
    output = Path(spec["output"]) if spec.get("output") else None
    worker = spec.get("kind") == "worker"
    idle_notice = float(os.environ.get("OFFICE_WORKER_IDLE_NOTICE_MIN", "20")) * 60
    idle_since = None
    noticed = False
    history: list[dict] = []
    last_size = None
    last_digest = last_poll = last_mono = settled_since = None
    busy_settle = _env_seconds("OFFICE_REPLY_BUSY_SETTLE_S", REPLY_BUSY_SETTLE_S)
    unknown = 0
    unknown_limit = int(os.environ.get("OFFICE_HERDR_UNKNOWN_LIMIT", "60"))
    con = db.connect()
    try:
        first = state.get_dispatch(con, dispatch_id)
        run = state.get_run(con, first["run_id"])
    finally:
        con.close()
    cap = _pane_wall_cap(first, spec)
    # Counted from the launch, so a watcher started again later does not restart the clock.
    deadline = parse_iso(first.get("launched_at") or first["started_at"]).timestamp() + cap if cap else float("inf")
    while True:
        con = db.connect()
        try:
            d = state.get_dispatch(con, dispatch_id)
            if d["status"] in ("exited", "failed", "cancelled"):
                # Already recorded (cancelled, or ended by another path): not ours to finish.
                return None, "cancelled" if d["status"] == "cancelled" else "duplicate_ignored"
            if _submitted(con, d):
                return 0, "success"
        finally:
            con.close()
        if review_submit.submitted(output):
            return 0, "success"  # office review submit validated and stored it: no settle or idle heuristics (#1030)
        size = output.stat().st_size if output and output.is_file() else 0
        data = _reply_bytes(output) if size else None
        digest = hashlib.sha256(data).hexdigest() if data else None
        now = time.time()  # wall clock: a laptop sleep must not hide in monotonic time on macOS
        mono = time.monotonic()
        # Stable means byte-identical since the last poll: a rewrite that keeps the size is still a change.
        unchanged = digest is not None and digest == last_digest
        # A suspend or a clock step moves the wall clock but not the monotonic one (the monotonic clock stops in sleep on
        # macOS and Linux), so their difference is the jump, in either direction. A slow poll moves both and is not one.
        # The agent was not watched through a jump, so the settle window restarts rather than counting it as quiet time.
        step = None if last_poll is None else (now - last_poll) - (mono - last_mono)
        if not unchanged or step is None or abs(step) > 1.0:
            settled_since = now
        last_digest, last_poll, last_mono = digest, now, mono
        sample = _herdr_agent_sample(spec["herdr_agent"])
        if sample is not None:
            unknown = unknown + 1 if sample.get("busy") is None else 0
        # Blind only while this very sample is still unreadable.
        blind = sample is not None and sample.get("busy") is None and unknown >= unknown_limit
        if blind and unknown == unknown_limit:
            # Said once, before anything below can end the watch. A reviewer's
            # stable output now ends it; a worker, like a headless process,
            # ends on submit, exit, or revoke.
            _watch_notice(dispatch_id, f"herdr agent {spec['herdr_agent']} has been unreadable for "
                                       f"{unknown_limit} polls; check its pane, or office revoke")
        # The result file is the evidence (R13): only a pane still drawing a
        # turn (text busy) holds it back, not a `working` status alone.
        if unchanged and (sample is None or sample.get("text_busy", sample.get("busy")) is False or blind):
            # Complete: written, no longer changing between two polls, and the
            # agent is not still mid-turn (it may rewrite the file). After the
            # pane has been unreadable past the limit, a file that stopped
            # changing is the only evidence left, so it bounds the wait.
            return 0, "success"
        if unchanged and not worker and time.time() - settled_since >= busy_settle \
                and data is not None and _reply_complete(run, first, data):
            # A reviewer's complete reply has been byte-identical for the settle window while its pane still draws a
            # turn: the agent is not writing it, so the pane's busy text does not hold it back (#918, A6).
            return 0, "success"
        fresh_output = bool(size) and size != last_size
        last_size = size or None
        if sample is None:
            return None, "nonzero"
        if time.time() >= deadline and not fresh_output:
            # A submit or a settled reply was taken above, and a reply file first seen (or still
            # growing) gets one more poll to settle; what is left ran past the cap.
            _watch_notice(dispatch_id, f"herdr agent {spec['herdr_agent']} reached its wall-clock cap; "
                                       "stopping it and closing its pane (its last screen is in pane-final.txt)")
            reclaim_pane(run, dispatch_id, explicit=True)
            return None, "timeout"
        if worker:
            if sample.get("busy") is False:
                idle_since = idle_since or time.time()
                if not noticed and time.time() - idle_since >= idle_notice:
                    noticed = True
                    _watch_notice(dispatch_id, f"herdr agent {spec['herdr_agent']} has been idle for "
                                               f"{int(idle_notice // 60)} min without submitting; check its pane")
            else:
                idle_since, noticed = None, False
            time.sleep(poll)
            continue
        history.append(sample)
        window = history[-stable_samples:]
        if (len(window) == stable_samples and all(w["status"] in ("done", "idle") for w in window)
                and all(w.get("busy") is False for w in window)
                and len({w["content_hash"] for w in window}) == 1):
            # A reviewer's result is only its reply file (R13). A missing file is
            # left missing: run_reviewer re-prompts the same session to write it
            # (R11); pane or transcript text is never taken as the review.
            return 0, "success"
        time.sleep(poll)


def _session_cwd(spec: dict, harness: str | None, cwd: Path) -> Path:
    """The directory the harness records as its session cwd. A codex reviewer
    runs in its dispatch dir, its only writable root, not in the checkout."""
    if harness == "codex" and spec.get("kind") in read_scope.READER_KINDS and spec.get("output"):
        return Path(spec["output"]).parent
    return cwd


def transcript_reply(d: dict, spec: dict) -> str | None:
    """The pane-hosted agent's final reply from its harness session log, found
    by the brief path its prompt named and the cwd it ran in."""
    from office import transcripts
    marker = spec.get("prompt_file")
    if not marker or not d:
        return None
    try:
        return transcripts.final_reply(d.get("harness"), marker=marker, cwd=spec.get("cwd"),
                                       since=d.get("launched_at") or d.get("started_at"))
    except Exception:  # a fallback reader must never end the watch abnormally
        return None


def _herdr_json(args: list[str]) -> dict:
    try:
        proc = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=30)
        return json.loads(proc.stdout or "{}").get("result") or {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def _herdr_pane(run: dict, cwd: Path, label: str | None = None, dispatch_id: str | None = None) -> str | None:
    """Pick (or open) a pane under the run's pane lock and reserve it for
    `dispatch_id`. Launch jobs run in parallel, and a dispatch records its pane
    only once its agent has started: without the lock and the reservation two
    launches took the same idle pane, and one's setup line never ran because the
    other's agent already held the pane (run f00446ac).

    Raises ValueError when the reservation ledger is unreadable, before any pane
    is picked or split."""
    with _pane_lock(run):
        _read_reservations(run)
        pane = _herdr_pick_pane(run, cwd)
        if pane and dispatch_id:
            _reserve_pane(run, pane, dispatch_id)
    if pane and label:
        _herdr_rename(pane, label)  # cosmetic: outside the lock (review F9)
    return pane


@contextlib.contextmanager
def _pane_lock(run: dict):
    """Serializes pane picks, splits and layout edits for one run."""
    run_dir = paths.run_dir(run["id"])
    run_dir.mkdir(parents=True, exist_ok=True)
    with open(run_dir / "herdr-tab.lock", "a+") as lock:
        portable.lock_exclusive(lock)
        try:
            yield
        finally:
            portable.unlock(lock)


def _reserve_pane(run: dict, pane: str, dispatch_id: str) -> None:
    """Reserve `pane` for `dispatch_id`. Caller holds the pane lock. An unreadable
    ledger raises ValueError rather than being rewritten from empty, which would
    drop other dispatches' reservations."""
    held = _read_reservations(run)
    held[pane] = dispatch_id
    atomic_write_json(paths.run_dir(run["id"]) / "herdr-reservations.json", held)


def _unreserve_pane(run: dict, pane: str) -> None:
    """Drop a closed pane's reservation. Caller holds the pane lock."""
    try:
        held = _read_reservations(run)
    except ValueError:
        return  # nothing is released from a ledger that cannot be trusted
    if pane in held:
        held.pop(pane)
        atomic_write_json(paths.run_dir(run["id"]) / "herdr-reservations.json", held)


def _tab_exists(tab_id: str) -> bool:
    """False only when herdr says the tab is gone; an unreachable herdr counts as present."""
    try:
        proc = subprocess.run(["herdr", "tab", "get", tab_id], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    return proc.returncode == 0 or "not_found" not in (proc.stdout or "") + (proc.stderr or "")


def _live_panes(panes: list) -> list:
    """The recorded panes herdr has not reported gone (an unreachable herdr keeps them)."""
    return [p for p in panes if _pane_exists(p)]


def _reserved_panes(run: dict, open_ids: set) -> set:
    """Panes reserved for a dispatch that has not ended. Raises ValueError on an
    unreadable ledger: an empty answer would offer every pane as free."""
    return {pane for pane, did in _read_reservations(run).items() if did in open_ids}


def _herdr_anchor(run: dict) -> str | None:
    """The orchestrator's herdr pane to split beside: OFFICE_HERDR_ANCHOR, else the run's live
    bound root pane, else this process's own pane when it is the orchestrator, else the pane
    the run's launcher record names (an agent's own pane is never the anchor unless nothing else is known)."""
    explicit = os.environ.get("OFFICE_HERDR_ANCHOR")
    if explicit:
        return explicit
    own = os.environ.get("HERDR_PANE_ID")
    bound = _bound_root_pane(run)
    if bound and _pane_exists(bound):
        if own and own != bound and not _agent_process(run):
            print(
                f"office: HERDR_PANE_ID {own} is not run {run['id'][:8]}'s bound root {bound}; placing beside {bound}",
                file=sys.stderr,
            )
        return bound
    if own and not _agent_process(run):
        return own
    rec = read_launcher_record(run)
    return (rec.get("herdr_pane") if rec.get("backend") == "herdr" else None) or own


def _herdr_pick_pane(run: dict, cwd: Path) -> str | None:
    """A visible Herdr pane for a dispatch, split beside the caller's own pane.

    The first dispatch splits the orchestrator's pane (`HERDR_PANE_ID`, or
    `OFFICE_HERDR_ANCHOR` when set) to the right, so the agent appears in the
    tab the user is watching. Later dispatches reuse a pane whose dispatch has
    ended, else stack down in that column. The caller's pane is only ever split,
    never run in or closed. Without a caller pane, the run gets its own tab."""
    tab_file = paths.run_dir(run["id"]) / "herdr-tab.json"
    layout = json.loads(tab_file.read_text()) if tab_file.is_file() else None
    anchor = _herdr_anchor(run)
    if layout and layout.get("mode") != "split" or (layout is None and not anchor):
        pane = _herdr_own_tab_pane(run, cwd, tab_file, layout)
    else:
        pane = _herdr_split_pane(run, cwd, tab_file, layout, anchor)
    return pane


def _herdr_rename(pane: str, label: str) -> None:
    """A label is cosmetic: a rename that fails or times out never fails a launch."""
    try:
        subprocess.run(["herdr", "pane", "rename", pane, label], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def pane_label(run: dict, dispatch: dict, kind: str = "") -> str:
    """Repo-first, task-aware Herdr tab name; cosmetic and safe on DB failure."""
    scope = dispatch.get("task_id")
    title = dispatch.get("task_title")
    pr = None
    size = None
    role = dispatch.get("role") or kind
    try:
        con = db.connect()
        try:
            if scope:
                task = state.get_task(con, run["id"], scope)
                if task:
                    title = task.get("title") or title
                    pr = ((task.get("pr") or {}).get("number"))
                    size = (task.get("descriptor") or {}).get("task_size")

            else:
                gate = con.execute("SELECT subject FROM gates WHERE id=?", (dispatch.get("gate_id"),)).fetchone() \
                    if dispatch.get("gate_id") else None
                scope = "integration" if gate and gate["subject"] == "integration" else "plan"
                if scope == "integration":
                    pr = (((state.get_run(con, run["id"]) or {}).get("landing") or {}).get("integration") or {}).get("pr")
                    pr = pr.get("number") if isinstance(pr, dict) else pr
        finally:
            con.close()

    except Exception:
        pass  # A label must not prevent or interrupt a launch.
    scope = scope or ("integration" if role == "integration_reviewer" else "plan")
    return pane_labels.format_label(run, {**dispatch, "role": role}, scope, title, pr, size)



def relabel_task_panes(run: dict, task_id: str) -> None:
    """Best-effort: rename the task's live herdr panes once its PR number is known."""
    try:
        con = db.connect()
        try:
            rows = con.execute("SELECT * FROM dispatches WHERE run_id=? AND task_id=? AND launcher='herdr' "
                               "AND pane_id IS NOT NULL AND status IN ('launching','running')",
                               (run["id"], task_id)).fetchall()
            labels = [(r["pane_id"], pane_label(run, dict(r), r["kind"] or "")) for r in rows]
        finally:
            con.close()
        for pane, label in labels:
            _herdr_rename(pane, label)
    except Exception:
        pass


def _agent_occupied_panes() -> set[str]:
    """Read Herdr's agent registry in addition to pane/dispatch records (#579).

    A live reviewer can outlast its dispatch row or Herdr's `pane get` agent
    field may omit a pi-harness agent. The registry's pane ids are direct
    occupation evidence, even when a previous dispatch record looks ended.
    Missing/unavailable list data adds no speculative entries; the existing
    dispatch reservations and pane identity checks still apply.
    """
    from office import questions
    agents = questions._herdr_agents()
    if not agents:
        return set()
    return {a["pane_id"] for a in agents if isinstance(a, dict)
            and isinstance(a.get("pane_id"), str) and a["pane_id"].strip()}


def _busy_panes(run: dict) -> set:
    con = db.connect()
    try:
        busy = {r["pane_id"] for r in con.execute("SELECT pane_id FROM dispatches WHERE run_id=? AND launcher='herdr' "
                                                  "AND status IN ('launching','running')", (run["id"],)).fetchall()}
        open_ids = {r["id"] for r in con.execute("SELECT id FROM dispatches WHERE run_id=? AND ended_at IS NULL "
                                                 "AND status IN ('launching','running')", (run["id"],)).fetchall()}
    finally:
        con.close()
    busy |= _reserved_panes(run, open_ids)
    busy |= _agent_occupied_panes()
    # A failed startup can leave the harness TUI alive in a pane even though
    # Herdr never registered an agent. Each dispatch records that pane in its
    # own launch.json; derive reservations from those per-dispatch records so
    # parallel failures cannot race on shared layout state (#399).
    for launch_file in (paths.run_dir(run["id"]) / "dispatches").glob("*/launch.json"):
        try:
            failed = json.loads(launch_file.read_text()).get("failed_herdr_pane")
        except (OSError, ValueError):
            failed = None
        if failed:
            busy.add(failed)
    return busy


def _pane_is_shell(pane: str) -> bool:
    """A pane Office may start an agent in: live, with no agent in it. An ended
    dispatch's pane can still hold its finished session, which herdr rejects
    (`agent_pane_busy`), so the dispatch row alone does not make it reusable."""
    info = _herdr_json(["pane", "get", pane]).get("pane") or {}
    return bool(info) and not info.get("agent")


def _retire_foreign_panes(layout: dict, keep_ws: str = "") -> bool:
    """Move panes outside `keep_ws` (or all panes when empty) into `foreign_panes`. True when changed."""
    panes = layout.get("panes") or []
    foreign = [p for p in panes if not keep_ws or _pane_workspace(p) != keep_ws]
    if not foreign:
        return False
    foreign_set = set(foreign)
    layout["foreign_panes"] = list(dict.fromkeys([*(layout.get("foreign_panes") or []), *foreign]))
    layout["panes"] = [p for p in panes if p not in foreign_set]
    return True


def _herdr_split_pane(run: dict, cwd: Path, tab_file: Path, layout: dict | None, anchor: str | None) -> str | None:
    fallback_anchor = anchor
    layout = layout or {"mode": "split", "anchor": anchor, "panes": []}
    explicit = os.environ.get("OFFICE_HERDR_ANCHOR")
    stored_anchor = layout.get("anchor")
    if explicit:
        # Explicit OFFICE_HERDR_ANCHOR outranks any stored split anchor; retire old panes so reuse cannot defeat it.
        explicit_ws = _pane_workspace(explicit)
        anchor_changed = stored_anchor != explicit
        if anchor_changed:
            layout["anchor"] = explicit
        panes_changed = _retire_foreign_panes(layout, "" if anchor_changed else explicit_ws) if (anchor_changed or explicit_ws) else False
        if anchor_changed or panes_changed:
            atomic_write_json(tab_file, layout)
    else:
        bound = _bound_root_pane(run)
        if bound and _pane_exists(bound):
            # A stored anchor in another workspace (or gone) is replaced by the bound root; the panes split
            # there stay on record as foreign_panes so the run still closes them but never reuses them.
            bound_ws = _pane_workspace(bound)
            anchor_changed = not stored_anchor or _pane_workspace(stored_anchor) != bound_ws or not _pane_exists(stored_anchor)
            if anchor_changed:
                layout["anchor"] = bound
            panes_changed = _retire_foreign_panes(layout, bound_ws) if (anchor_changed or bound_ws) else False
            if anchor_changed or panes_changed:
                atomic_write_json(tab_file, layout)
    anchor = layout.get("anchor") or fallback_anchor
    live = _live_panes(layout.get("panes") or [])  # the user may close panes
    busy = _busy_panes(run)
    for pane in live:
        if pane not in busy and _pane_is_shell(pane):
            # No `cd` here: the launch's setup line cds, so the lock holds no extra herdr call.
            layout["panes"] = live
            atomic_write_json(tab_file, layout)
            return pane
    if not live and anchor and not _pane_exists(anchor):  # unreachable herdr is not "gone"
        # The recorded anchor is gone (the orchestrator's pane was closed): split from the
        # caller's pane instead, else give the run its own tab. Splitting a gone pane failed
        # every later launch into headless.
        caller = fallback_anchor or _herdr_anchor(run)
        if caller and caller != anchor and _pane_exists(caller):
            anchor = layout["anchor"] = caller
        else:
            return _herdr_own_tab_pane(run, cwd, tab_file, None,
                                       extra_foreign=layout.get("foreign_panes") or None)
    # Split the caller's pane vertically (side by side); stack further agents in that column.
    target, direction = (live[-1], "down") if live else (anchor, "right")
    res = _herdr_json(["pane", "split", "--pane", target, "--direction", direction, "--cwd", str(cwd), "--no-focus"])
    info = res.get("pane") or {}
    pane = info.get("pane_id")
    if not pane:
        return None
    layout["panes"] = live + [pane]
    layout.setdefault("tab_id", info.get("tab_id"))
    atomic_write_json(tab_file, layout)
    return pane


def _herdr_own_tab_pane(run: dict, cwd: Path, tab_file: Path, tab: dict | None,
                        *, extra_foreign: list | None = None) -> str | None:
    """No caller pane to split (or a run begun before split mode): a tab owned by the run."""
    orphans: list = list((tab or {}).get("orphan_tabs") or [])  # carried whenever the record is replaced
    foreign: list = list(dict.fromkeys([*((tab or {}).get("foreign_panes") or []), *(extra_foreign or [])]))
    if tab and not _tab_exists(tab["tab_id"]):
        tab = None  # the user closed it (an unreachable herdr keeps it)
    if tab is not None:
        # Panes closed since (by the user or as abandoned) are never split from (review F1).
        tab["panes"] = _live_panes(tab.get("panes") or [])
        if not tab["panes"]:
            # The tab outlived its recorded panes: open a new one, and keep the old id so
            # close_herdr_tab still closes it.
            orphans.append(tab["tab_id"])
            tab = None
    if tab is None:
        explicit = os.environ.get("OFFICE_HERDR_ANCHOR")
        explicit_ws = _pane_workspace(explicit)
        bound = None if explicit else _bound_root_pane(run)
        bound_ws = _pane_workspace(bound) if bound and _pane_exists(bound) else ""
        ambient_ws = None if _agent_process(run) else os.environ.get("HERDR_WORKSPACE_ID")
        workspace = explicit_ws or bound_ws or (ambient_ws.split(":")[0] if ambient_ws else "") or _pane_workspace(_herdr_anchor(run))
        args = ["tab", "create", "--label", f"office-{run['id'][:8]}", "--cwd", str(cwd), "--no-focus"]
        if workspace:
            args[2:2] = ["--workspace", workspace]
        res = _herdr_json(args)
        root = (res.get("root_pane") or {}).get("pane_id")
        if not root:
            return None
        tab = {"mode": "tab", "tab_id": (res.get("tab") or {}).get("tab_id"), "panes": [root]}
        if orphans:
            tab["orphan_tabs"] = orphans
        if foreign:
            tab["foreign_panes"] = foreign
        atomic_write_json(tab_file, tab)
        return root
    busy = _busy_panes(run)
    for pane in tab["panes"]:
        if pane not in busy and _pane_is_shell(pane):
            return pane  # the launch's setup line cds
    direction = "right" if len(tab["panes"]) % 2 else "down"
    res = _herdr_json(["pane", "split", "--pane", tab["panes"][-1], "--direction", direction, "--cwd", str(cwd), "--no-focus"])
    pane = (res.get("pane") or {}).get("pane_id")
    if pane:
        tab["panes"].append(pane)
        atomic_write_json(tab_file, tab)
    return pane


def close_hc_terminals(run: dict) -> list[str]:
    """Remove the hc terminals the run started (label office.run=<run id>): finished ones are removed, live ones
    killed first, as close_herdr_tab closes a run's panes. A terminal without that label is never touched, and a
    dispatch kept open by OFFICE_KEEP_PANES keeps its terminal."""
    if not hc.binary():
        return []
    con = db.connect()
    try:
        used = con.execute("SELECT 1 FROM dispatches WHERE run_id=? AND launcher='hc' LIMIT 1", (run["id"],)).fetchone()
        if not used and pane_backend(run) != "hc":
            return []  # this run never used hc and this is not an hc session: nothing of Office's to look for
        kept = {r["id"] for r in con.execute("SELECT id FROM dispatches WHERE run_id=? AND keep_pane=1", (run["id"],))}
    except Exception:
        kept = set()
    finally:
        con.close()
    return hc.remove_run_terminals(run["id"], keep_dispatches=kept)


def close_herdr_tab(run: dict) -> None:
    """Close what the run created: its panes in the caller's tab, or its own tab."""
    tab_file = paths.run_dir(run["id"]) / "herdr-tab.json"
    if not shutil.which("herdr"):
        return
    # Each dispatch pane is snapshotted before it closes.
    con = db.connect()
    try:
        owned = [r["id"] for r in con.execute("SELECT id FROM dispatches WHERE run_id=? AND launcher='herdr' "
                                              "AND pane_id IS NOT NULL AND pane_closed_at IS NULL", (run["id"],))]
    finally:
        con.close()
    for did in owned:
        try:
            reclaim_pane(run, did, explicit=True)
        except Exception:
            pass
    if tab_file.is_file():
        try:
            tab = json.loads(tab_file.read_text())
            panes = list(tab.get("panes") or []) if tab.get("mode") == "split" else []
            panes.extend(tab.get("foreign_panes") or [])
            for pane in dict.fromkeys(panes):
                if pane and _pane_exists(pane):
                    subprocess.run(["herdr", "pane", "close", pane], capture_output=True, timeout=30)
            if tab.get("mode") != "split":
                for tab_id in [*(tab.get("orphan_tabs") or []), tab.get("tab_id")]:
                    if tab_id:
                        subprocess.run(["herdr", "tab", "close", tab_id], capture_output=True, timeout=30)
        except (OSError, ValueError, subprocess.SubprocessError, KeyError):
            pass


def _orchestrator_pane(run: dict) -> str | None:
    """The pane of the orchestrator that owns this dispatch: the run's live bound
    root pane, else its HERDR_PANE_ID, else the anchor the run's split layout
    recorded (a relaunch from a detached job has no pane of its own)."""
    bound = _bound_root_pane(run)
    if bound and _pane_exists(bound):
        return bound
    pane = os.environ.get("HERDR_PANE_ID")
    if pane and not _agent_process(run):
        return pane
    tab_file = paths.run_dir(run["id"]) / "herdr-tab.json"
    try:
        layout = json.loads(tab_file.read_text()) if tab_file.is_file() else {}
    except (OSError, ValueError):
        layout = {}
    return layout.get("anchor") or os.environ.get("OFFICE_HERDR_ANCHOR") or None


def _started_session(stdout: str | None) -> str | None:
    """The agent session id `herdr agent start` reports, when it reports one."""
    try:
        res = json.loads(stdout or "{}").get("result") or {}
    except ValueError:
        return None
    agent = res.get("agent") or res
    return agent.get("session_id") or agent.get("agent_session_id") if isinstance(agent, dict) else None


def _pane_ledger(run: dict, dispatch: dict, pane: str, *, agent: str | None = None, kind: str | None = None,
                 worktree: Path | str | None = None, session_id: str | None = None) -> None:
    """One row per spawned pane, in the herdr-ledger schema, so `herdr-ledger
    sweep` (which only touches rows whose orchestrator_pane_id is the caller's
    pane) can close it once the agent has finished."""
    ledger = paths.run_dir(run["id"]) / "panes.jsonl"
    now = now_iso()
    row = {"pane_id": pane, "agent": agent, "kind": kind, "session_id": session_id,
           "worktree": str(worktree) if worktree else None, "spawned_at": now, "recorded_at": now,
           "orchestrator_pane_id": _orchestrator_pane(run),
           "orchestrator_session_id": os.environ.get("HERDR_SESSION_ID") or None,
           "run_id": run["id"], "dispatch_id": dispatch["id"], "role": dispatch.get("role"),
           "status": "working", "suggestion": None, "note": None, "closed": False, "updated_at": now}
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


# A harness's startup header block opens and closes with a rule line: dashes
# (`codex exec`'s stream) or a box edge (codex's interactive banner, whose
# lines sit between box sides). Session ids are read only inside one (#406).
_ANSI_SEQ = _CSI  # one stripper (OSC included)
_HEADER_RULE = re.compile(r"-{8,}|[╭┌][─━].*[─━][╮┐]|[╰└][─━].*[─━][╯┘]")


def _header_rule(line: str) -> bool:
    return bool(_HEADER_RULE.fullmatch(line))


def _header_text(line: str) -> str:
    """A header line without the box sides an interactive banner draws."""
    if len(line) >= 2 and line[0] in "│┃" and line[-1] in "│┃":
        return line[1:-1].strip()
    return line


def banner_session(text: str | None, pattern, after: str | None = None) -> str | None:
    """The session id a pane's startup screen shows inside a header block, by
    the adapter's `session.output_pattern`. With `after`, only the screen below
    the last occurrence of that text counts (this dispatch's own setup line, so
    a banner left in a reused pane by an earlier agent is never read). One id
    or none: two different ids on the screen are ambiguous, so neither is taken."""
    if not text or pattern is None:
        return None
    lines = [_ANSI_SEQ.sub("", raw).strip() for raw in text.splitlines()]
    if after:
        # The setup line may wrap at the pane's width: find it with the line breaks removed.
        flat, ends = "", []
        for line in lines:
            flat += line
            ends.append(len(flat))
        at = flat.rfind(after)
        if at < 0:
            return None
        end = at + len(after)
        lines = lines[next(i for i, e in enumerate(ends) if e >= end) + 1:]
    found, inside = set(), False
    for line in lines:
        if _header_rule(line):
            inside = not inside
            continue
        if inside:
            match = pattern.match(_header_text(line))
            if match:
                found.add(match.group(1))
    return found.pop() if len(found) == 1 else None


def _banner_session(pane: str, adapter: dict | None, marker: Path) -> str | None:
    """The session id in a just-started pane agent's banner, polled briefly
    (the banner draws a moment after `agent start`). Read before any prompt is
    sent, below this dispatch's own setup line: nothing an agent says counts."""
    pattern = adapters.session_output_pattern(adapter)
    if pattern is None:
        return None
    deadline = time.time() + float(os.environ.get("OFFICE_HERDR_SESSION_WAIT", "2"))
    while True:
        try:
            proc = subprocess.run(["herdr", "pane", "read", pane, "--source", "visible", "--lines", "60"],
                                  capture_output=True, text=True, timeout=10)
            text = proc.stdout if proc.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            text = None
        found = banner_session(text, pattern, after=str(marker))
        if found or time.time() >= deadline:
            return found
        time.sleep(0.5)


def _transcript_session(run: dict, dispatch: dict, spec: dict, harness: str | None, cwd: Path, *,
                        since=None, con=None) -> str | None:
    """Record the id from the harness's own transcript of the session that was
    sent this dispatch's brief path, when the adapter declares that source.
    With `con`, it is recorded through that connection (its caller may hold
    the write lock); else through a connection of its own."""
    from office import transcripts
    adapter = adapters.load_all().get(dispatch.get("adapter_id") or dispatch.get("harness") or "")
    if "transcript" not in (adapters.session_spec(adapter).get("sources") or []):
        return None
    harness = dispatch.get("harness") or harness
    try:
        found = transcripts.session_id(harness, marker=spec.get("prompt_file") or "",
                                       cwd=_session_cwd(spec, harness, cwd),
                                       since=since or dispatch.get("launched_at") or dispatch.get("started_at"))
    except Exception:  # a session probe never fails a launch
        return None
    if not found:
        return None
    if con is None:
        return _record_session(run, dispatch, found, source="transcript")
    outcome = record_session(con, run, dispatch["id"], found, harness=dispatch.get("harness"), source="transcript")
    if outcome in ("set", "same"):
        return found
    return state.get_dispatch(con, dispatch["id"]).get("session_id") if outcome == "mismatch" else None


def backfill_session(con, run: dict, d: dict) -> str | None:
    """A dispatch's session id: the recorded one, else one its own transcript
    still proves (an id herdr and the banner never showed live). Never a guess:
    None when no trustworthy source has it."""
    if not d or d.get("session_id"):
        return (d or {}).get("session_id")
    try:
        spec = json.loads((paths.run_dir(run["id"]) / "dispatches" / d["id"] / "launch.json").read_text())
    except (OSError, ValueError):
        return None
    if not spec.get("prompt_file"):
        return None
    return _transcript_session(run, d, spec, d.get("harness"), Path(spec.get("cwd") or "."), con=con)


def _capture_session(name: str) -> str | None:
    """The harness session id herdr detected for the agent (`agent_session.value`),
    polled briefly: detection lags `agent start` by a moment."""
    deadline = time.time() + float(os.environ.get("OFFICE_HERDR_SESSION_WAIT", "2"))
    while True:
        agent = _herdr_json(["agent", "get", name]).get("agent") or {}
        value = (agent.get("agent_session") or {}).get("value")
        if value:
            return str(value)
        if time.time() >= deadline:
            return None
        time.sleep(0.5)


def _resume_with_reply_access(dispatch: dict, kind: str, resume: dict, cwd: Path, include_dirs: list[Path] | None,
                              output: Path) -> dict:
    """A resumed reviewer still writes its reply file: rebuild the resume argv
    with the directory that file lives in, which the caller's form lacked."""
    adapter = adapters.load_all().get(dispatch.get("adapter_id") or "")
    form = adapters.resume_argv(adapter, kind, session_id=resume["session_id"], model=dispatch.get("model") or "",
                                effort=dispatch.get("effort") or "none", cwd=cwd, include_dirs=include_dirs,
                                output=output) if adapter and resume.get("session_id") else None
    return {**resume, "argv": form[0], "herdr_kind": form[1]} if form else resume


def _assigned_session(d: dict) -> str | None:
    """The id to pass a harness that takes one at launch. A resumed dispatch
    continues its parent's session and passes none."""
    return None if d.get("resumed_from") else d.get("session_id")


def _assign_session(dispatch: dict) -> None:
    """Where the harness accepts an assigned session id (claude --session-id),
    pick it and record it before the agent starts, whatever the role. A
    dispatch relaunched after a failed start keeps the id it already has."""
    if dispatch.get("session_id") or not adapters.assigns_session(adapters.load_all().get(dispatch.get("adapter_id") or "")):
        return
    session = str(uuid.uuid4())
    _set_dispatch(dispatch["id"], session_id=session)
    dispatch["session_id"] = session


def record_session(con, run: dict, dispatch_id: str, session: str, *, harness: str | None = None, source: str) -> str:
    """Record the harness session id seen for a dispatch: "set" when it was
    empty, "same" when it already matches, "mismatch" when a different id is
    recorded (kept, and noted once as an event), "ignored" for another run's
    dispatch, another harness's id, or a malformed one."""
    d = state.get_dispatch(con, dispatch_id)
    if (not d or d["run_id"] != run["id"] or (harness and d.get("harness") != harness)
            or not _SESSION_ID.fullmatch(session)):
        return "ignored"
    if d.get("session_id") == session:
        return "same"
    with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
        recorded = state.get_dispatch(con, dispatch_id).get("session_id")  # re-read under the write lock
        if not recorded:
            con.execute("UPDATE dispatches SET session_id=? WHERE id=?", (session, dispatch_id))
            return "set"
        if recorded == session:
            return "same"
        seen = {loads(r[0], {}).get("seen") for r in con.execute(
            "SELECT payload_json FROM events WHERE dispatch_id=? AND kind='session.mismatch'", (dispatch_id,))}
        if session not in seen:
            state.emit(con, run, "session.mismatch", f"{d.get('task_id') or dispatch_id}: {source} saw session {session} but "
                       f"{recorded} is recorded for {dispatch_id}; the recorded id is kept", audience="runtime",
                       task_id=d.get("task_id"), dispatch_id=dispatch_id,
                       payload={"recorded": recorded, "seen": session, "source": source})
        return "mismatch"


class _SessionSniffer:
    """Reads a headless agent's stream for the session id its harness prints in
    the header block before the prompt (adapter `session.output_pattern`), and
    records it. Only a line inside that block counts: the block is the text
    between two rule lines, the first within a few lines of the start. A stream
    with no such block, a prompt echoed after it, or an agent reply that happens
    to contain the pattern is never taken for an id. Best effort: a recording
    failure is noted in the log and retried, and never disturbs the run."""

    HEADER_BYTES = 16384
    BANNER_LINES = 3  # lines allowed before the opening rule
    ATTEMPTS = 2
    _ANSI = _CSI

    def __init__(self, run: dict, dispatch: dict, adapter: dict | None, log_path=None):
        self.run, self.dispatch, self.log_path = run, dispatch, log_path
        self.pattern = adapters.session_output_pattern(adapter)
        self.buffer, self.seen, self.rules, self.lead = b"", 0, 0, 0
        if not self.pattern and adapters.session_spec(adapter).get("output_pattern"):
            _note(log_path, "office: the adapter's session.output_pattern is unusable; the session id is not captured")

    def _stop(self, why: str | None = None) -> None:
        """Stop reading. `why` is logged when no id was recorded, so a harness
        that stops printing one is visible instead of silently unresumable."""
        self.pattern, self.buffer = None, b""
        if why:
            _note(self.log_path, f"office: no session id captured: {why}")

    def feed(self, chunk: bytes) -> None:
        if not self.pattern:
            return
        self.seen += len(chunk)
        self.buffer += chunk
        *lines, self.buffer = self.buffer.split(b"\n")
        for raw in lines:
            line = self._ANSI.sub("", raw.decode("utf-8", "replace")).strip()
            if _header_rule(line):
                self.rules += 1
                if self.rules >= 2:  # the header block is closed: the prompt follows
                    return self._stop("the header block closed without a session id line")
            elif self.rules == 0:
                self.lead += 1 if line else 0
                if self.lead > self.BANNER_LINES:  # no header block opens this stream
                    return self._stop("no header block opened the stream")
            else:
                found = self.pattern.match(_header_text(line))
                if found:
                    self._record(found.group(1))
                    return self._stop()
        if self.seen > self.HEADER_BYTES or len(self.buffer) > self.HEADER_BYTES:
            self._stop("the header block did not finish within the first bytes")

    def _record(self, session: str) -> None:
        """Record the id, retrying a failed write once; a final failure is noted in the log."""
        for attempt in range(self.ATTEMPTS):
            try:
                return _record_session(self.run, self.dispatch, session, source="output")
            except Exception as exc:
                if attempt + 1 == self.ATTEMPTS:
                    _note(self.log_path, f"office: could not record session id {session}: {exc!r}")


def _record_session(run: dict, dispatch: dict, session: str, *, source: str) -> str | None:
    """Record `session` for the dispatch; the id now recorded for it, or None
    when `session` was not usable (malformed, another harness's)."""
    con = db.connect()
    try:
        outcome = record_session(con, run, dispatch["id"], session, harness=dispatch.get("harness"), source=source)
        if outcome in ("set", "same"):
            return session
        return state.get_dispatch(con, dispatch["id"]).get("session_id") if outcome == "mismatch" else None
    finally:
        con.close()


def _set_dispatch(dispatch_id: str, **cols) -> None:
    con = db.connect()
    try:
        d = state.get_dispatch(con, dispatch_id)
        if d is None:
            return
        # The columns may name a session or a pane, and each belongs to one run.
        with db.transaction(con, d["run_id"], rules=(storage_rules.SESSION_BINDING,)):
            sets = ", ".join(f"{k}=?" for k in cols)
            con.execute(f"UPDATE dispatches SET {sets} WHERE id=?", (*cols.values(), dispatch_id))
    finally:
        con.close()


def _herdr_fresh_pane(run: dict, cwd: Path, busy_pane: str, dispatch_id: str | None = None,
                      label: str | None = None) -> str | None:
    """A new pane split from one herdr refused as busy, recorded in the run's layout
    and reserved for the dispatch, under the pane lock (review F2). Raises
    ValueError, before splitting, when the reservation ledger is unreadable."""
    with _pane_lock(run):
        if dispatch_id:
            _read_reservations(run)
        res = _herdr_json(["pane", "split", "--pane", busy_pane, "--direction", "down", "--cwd", str(cwd), "--no-focus"])
        pane = (res.get("pane") or {}).get("pane_id")
        if not pane:
            return None
        tab_file = paths.run_dir(run["id"]) / "herdr-tab.json"
        try:
            layout = json.loads(tab_file.read_text()) if tab_file.is_file() else None
        except (OSError, ValueError):
            layout = None
        if layout is not None:
            layout.setdefault("panes", []).append(pane)
            atomic_write_json(tab_file, layout)
        if dispatch_id:
            _reserve_pane(run, pane, dispatch_id)
    if label:
        _herdr_rename(pane, label)  # cosmetic, outside the lock
    return pane


def _pane_exists(pane: str) -> bool:
    """False only when herdr says the pane is gone; an unreachable herdr counts
    as present, so nothing is recorded closed that may still be open."""
    try:
        proc = subprocess.run(["herdr", "pane", "get", pane], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    return "pane_not_found" not in (proc.stdout or "") + (proc.stderr or "")


def _pane_visible(pane: str) -> str:
    """The pane's visible screen, or "" when herdr cannot read it. An answered dialog
    can linger in scrollback; the screen shows what is up now."""
    try:
        proc = subprocess.run(["herdr", "pane", "read", pane, "--source", "visible", "--lines", "40"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _pane_read(pane: str) -> str:
    """The pane's recent text, or "" when herdr cannot read it."""
    try:
        proc = subprocess.run(["herdr", "pane", "read", pane, "--source", "recent-unwrapped", "--lines", "5000"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _pane_snapshot(name: str, pane: str) -> str:
    """The pane's final text, trying the unwrapped scrollback first. Argument
    lists only: a command held in a string never reaches herdr intact."""
    for args in (["agent", "read", name, "--source", "recent-unwrapped", "--lines", "5000"],
                 ["pane", "read", pane, "--source", "recent-unwrapped", "--lines", "5000"],
                 ["pane", "read", pane, "--source", "recent"]):
        try:
            proc = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and (proc.stdout or "").strip():
            return proc.stdout
    return ""


def _ledger_event(run: dict, d: dict, **fields) -> None:
    ledger = paths.run_dir(run["id"]) / "panes.jsonl"
    row = {"pane_id": d.get("pane_id"), "dispatch_id": d["id"], "run_id": run["id"], "role": d.get("role"),
           "recorded_at": now_iso(), **fields}
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


_SNAPSHOT_RETRIES = 4  # extra reads after an empty first snapshot, OFFICE_SNAPSHOT_RETRY_DELAY apart


def reclaim_pane(run: dict, dispatch_id: str, *, explicit: bool = False) -> str:
    """Snapshot, then close, the herdr pane Office opened for this dispatch.

    Returns "closed", "kept", or "skipped". Order: pane-final.txt, the ledger
    row (`result: accepted` carrying the snapshot path; the Stop hook closes
    only rows whose snapshot exists), `herdr pane close`, a check that the pane
    is gone, then `pane_closed_at` and a `closed_at` row. Only this dispatch's
    own pane is ever touched. For an accepted executor/planner pane (it ended in success
    with a submission, the check `_finish` uses) an empty
    snapshot is retried a few times, then the pane closes anyway with a
    "snapshot failed" note and no snapshot path. Any other automatic caller
    keeps the pane on an empty snapshot, with a notice to `office dismiss` it
    (R4); `keep_pane` (OFFICE_KEEP_PANES=1 at launch) keeps the pane with a
    `kept` row; `explicit` (dismiss, close, revoke) closes regardless."""
    con = db.connect()
    try:
        d = state.get_dispatch(con, dispatch_id)
        accepted = bool(d and d["kind"] in ("planner", "executor") and d.get("terminal_classification") == "success"
                        and _submitted(con, d))
    finally:
        con.close()
    if not d or d.get("launcher") != "herdr" or not d.get("pane_id") or not shutil.which("herdr"):
        return "skipped"
    if d.get("pane_closed_at"):
        return "closed"
    pane = d["pane_id"]
    if not _pane_exists(pane):
        _set_dispatch(dispatch_id, pane_closed_at=now_iso())
        _ledger_event(run, d, closed_at=now_iso(), note="pane already gone")
        return "closed"
    ddir = paths.run_dir(run["id"]) / "dispatches" / dispatch_id
    ddir.mkdir(parents=True, exist_ok=True, mode=0o700)
    snap = ddir / "pane-final.txt"
    text = _pane_snapshot(herdr_agent_name(dispatch_id), pane)
    if not text and accepted and not explicit:
        delay = float(os.environ.get("OFFICE_SNAPSHOT_RETRY_DELAY", "1"))
        for _ in range(_SNAPSHOT_RETRIES):
            if delay:
                time.sleep(delay)
            text = _pane_snapshot(herdr_agent_name(dispatch_id), pane)
            if text:
                break
    if text:
        snap.write_text(text, encoding="utf-8")
    if d.get("keep_pane") and not explicit:
        _ledger_event(run, d, kept=True, reason="OFFICE_KEEP_PANES", snapshot=str(snap) if text else None)
        return "kept"
    if not text and not explicit and not accepted:
        _ledger_event(run, d, kept=True, reason="snapshot failed")
        _launch_notice(run, d, f"pane {pane} kept open: its final text could not be saved; "
                               f"close it with office dismiss {d.get('task_id') or dispatch_id}")
        return "kept"
    _ledger_event(run, d, result="accepted" if not explicit else "dismissed", snapshot=str(snap) if text else None,
                  **({} if text else {"note": "snapshot failed"}))
    grace = float(os.environ.get("OFFICE_RECLAIM_GRACE", "3"))
    if grace and not explicit:
        time.sleep(grace)  # let the agent's own `office submit` finish printing
    try:
        subprocess.run(["herdr", "pane", "close", pane], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass
    if _pane_exists(pane):
        _ledger_event(run, d, kept=True, reason="herdr pane close did not close it")
        _launch_notice(run, d, f"pane {pane} did not close; close it by hand: herdr pane close {pane}")
        return "kept"
    _set_dispatch(dispatch_id, pane_closed_at=now_iso())
    _ledger_event(run, d, closed_at=now_iso())
    return "closed"


def _record_launch(run: dict, dispatch_id: str, *, launcher: str, pid: int | None = None, pane_id: str | None = None) -> None:
    con = db.connect()
    try:
        with db.transaction(con, run["id"], rules=(storage_rules.TRIAL_LIMITS, storage_rules.SESSION_BINDING, storage_rules.ROUTE_LEARNING)):
            con.execute("UPDATE dispatches SET launcher=?, pid=COALESCE(?, pid), pane_id=?, launched_at=?, "
                        "status=CASE WHEN status='launching' THEN 'running' ELSE status END WHERE id=?",
                        (launcher, pid, pane_id, now_iso(), dispatch_id))
            if pid:
                _record_identity(run["id"], dispatch_id, "supervisor", pid)
            _trial_launched(con, dispatch_id)
            if os.environ.get("OFFICE_KEEP_PANES") == "1":
                # R10: this dispatch's pane stays open after it ends (snapshot still written).
                con.execute("UPDATE dispatches SET keep_pane=1 WHERE id=?", (dispatch_id,))
            d = state.get_dispatch(con, dispatch_id)
            if d.get("task_id"):
                task = state.get_task(con, run["id"], d["task_id"])
                if task and task["current_dispatch_id"] == dispatch_id and task["status"] == "launching":
                    state.update_task(con, run["id"], d["task_id"], status="running")
    finally:
        con.close()


def _started(dispatch_id: str, timeout: float) -> bool:
    """True once the supervisor has marked the dispatch (it sets last_seen_at)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        con = db.connect()
        try:
            d = state.get_dispatch(con, dispatch_id)
        finally:
            con.close()
        if d.get("last_seen_at") or d["status"] in ("exited", "failed", "cancelled"):
            return True
        time.sleep(1)
    return False


def _wait_terminal(dispatch_id: str, timeout: float | None = None) -> dict:
    deadline = time.time() + (timeout or 4 * 3600)
    while time.time() < deadline:
        con = db.connect()
        try:
            d = state.get_dispatch(con, dispatch_id)
        finally:
            con.close()
        if d["status"] in ("exited", "failed", "cancelled"):
            return {"exit_code": d["exit_code"], "terminal": d["terminal_classification"], "signal": d["signal"]}
        if d.get("pid") and d.get("launcher") in PROCESS_LAUNCHERS and not pid_alive(d["pid"]) and d["status"] in ("launching", "running"):
            # The supervisor is gone: give it its grace to have recorded the end, then settle the end it cannot.
            con = db.connect()
            try:
                with contextlib.suppress(Exception):  # a failed probe leaves the wait as it was
                    settle_dead_process_supervisor(con, state.get_run(con, d["run_id"]), d)
            finally:
                con.close()
            time.sleep(1)
            continue
        if d.get("launcher") == "herdr" and d.get("gate_id") and d["status"] == "running" and not d.get("ended_at"):
            # The supervisor that records this end may have died (a reinstall under it): settle it here too.
            con = db.connect()
            try:
                with contextlib.suppress(Exception):  # a failed probe leaves the wait as it was
                    settle_dead_supervisor(con, state.get_run(con, d["run_id"]), d)
            finally:
                con.close()
        time.sleep(2)
    return {"exit_code": None, "terminal": "timeout"}


# ------------------------------------------------------------------ supervisor

def _refresh_hermes_providers() -> None:
    """Refresh the stored Hermes providers before a Hermes route launches (#1700). The launch goes on whatever it finds."""
    hermes_access.refresh_if_stale()
    route_policy.reset_provider_cache()


def supervise(dispatch_id: str) -> int:
    """Run one agent process and always record how it ended, including when
    the supervisor itself cannot start the agent."""
    started = time.time()
    code, sig, classification = None, None, None
    empty_reply = False
    child = None
    d = run = None
    spec = {}
    state_box = {"signal": None, "watching": False}
    with contextlib.suppress(Exception):
        version.current()  # cached now: ending the dispatch must not depend on the install still being on disk (#830)

    def forward(signum, _frame):
        state_box["signal"] = signum
        if state_box["watching"]:
            raise _Stopped(signum)
        if child and child.poll() is None:
            try:
                portable.killpg(child.pid, signum)
            except OSError:
                pass

    # An in-process supervisor hands its caller's handlers back when the dispatch ends.
    previous = {s: signal.signal(s, forward) for s in (signal.SIGTERM, signal.SIGINT, *([portable.SIGHUP] if portable.SIGHUP else []))}
    context_stop = threading.Event()
    context_thread = None
    timer = None
    log_path = None
    try:
        con = db.connect()
        try:
            d = state.get_dispatch(con, dispatch_id)
            run = state.get_run(con, d["run_id"])
        finally:
            con.close()
        if os.environ.get("OFFICE_SUPERVISOR_VIA") == "herdr" and d.get("launcher") != "herdr":
            # This pane command arrived after the launch fell back to a plain
            # process; running it too would mean two writers for one dispatch.
            classification = "duplicate_ignored"
            return 0
        if not _claim_supervisor(run, dispatch_id):
            # Another live supervisor holds this dispatch, or it already ended (a late hc terminal after the launch
            # fell back to a detached process): a second writer would corrupt its end.
            classification = "duplicate_ignored"
            return 0
        if d.get("role") == "executor":
            # After the duplicate check: a second supervisor must not scan (and raise) beside the real one.
            from office import executor_context
            context_thread = threading.Thread(target=executor_context.monitor,
                                              args=(dispatch_id, context_stop), daemon=True)
            context_thread.start()
        spec = json.loads((paths.run_dir(run["id"]) / "dispatches" / dispatch_id / "launch.json").read_text())
        if spec.get("external") and spec.get("output"):
            _mark(dispatch_id, pid_child=os.getpid())
            state_box["watching"] = True
            code, classification = watch_external_output(dispatch_id, spec)
            state_box["watching"] = False
            empty_reply = _reply_file_missing(spec, classification)
            return 0 if classification == "success" else 1
        if spec.get("herdr_agent"):
            # The agent runs in its herdr pane; this process only watches for the end.
            _mark(dispatch_id, pid_child=os.getpid())
            state_box["watching"] = True
            code, classification = watch_herdr_agent(dispatch_id, spec)
            state_box["watching"] = False
            empty_reply = _reply_file_missing(spec, classification)
            return 0 if classification == "success" else 1
        log_path = Path(d.get("log_path") or spec.get("log_path"))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        adapter = adapters.load_all()[d["adapter_id"]]
        output = Path(spec["output"]) if spec.get("output") else None
        if os.environ.get("OFFICE_PREFLIGHT") != "off":
            # The candidate's provider/model and credentials, validated on this
            # host before anything launches: an unlisted slug or missing auth
            # fails here with the reason recorded, never a silent wrong-model run.
            ok, why = adapters.run_preflight(adapter, d.get("model") or "")
            if not ok:
                _note(log_path, f"launch stopped before the harness started: {why}")
                _launch_notice(run, d, why)
                classification, code = "preflight_failed", 127
                return 1
        usage_file = paths.run_dir(run["id"]) / "dispatches" / dispatch_id / "usage.json"  # the harness's run report (hermes --usage-file)
        usage_file.unlink(missing_ok=True)  # a stale report must never vouch for this run
        argv, prof = adapters.build_argv(adapter, spec["kind"], model=d["model"], effort=d["effort"] or "none",
                                         cwd=Path(spec["cwd"]), output=output,
                                         images=[Path(i) for i in spec.get("images") or []],
                                         include_dirs=[Path(i) for i in spec.get("include_dirs") or []],
                                         session_id=None if spec.get("headless_resume") else
                                         (d.get("session_id") if spec.get("headless_fresh") else _assigned_session(d)),
                                         resume_args=spec.get("headless_resume"), usage_file=usage_file)
        prompt = Path(spec["prompt_file"]).read_text(encoding="utf-8")
        if prof.get("image_transport") in ("prompt-at", "prompt-path") and spec.get("images"):
            prefix = "@" if prof["image_transport"] == "prompt-at" else ""
            prompt += "\n\nEvidence images (inspect each one):\n" + "\n".join(f"{prefix}{i}" for i in spec["images"])
        env = worker_env(run, d, d["role"] if spec["kind"] == "worker" else "reviewer")
        if spec["kind"] != "worker":
            # Reviewers get no Office authority: they cannot submit or ack.
            for k in ("OFFICE_TASK_ID", "OFFICE_DISPATCH_ID"):
                env.pop(k, None)
            env["OFFICE_ROLE"] = "reviewer"
            if d["role"] in review_submit.REVIEW_ROLES and d.get("gate_id"):
                env.update(review_submit.token_env(run, d))  # its own review only (#1030)
        try:
            env.update(_harness_env(run, d, spec, strict=True))
        except adapters.AdapterError as exc:
            _note(log_path, f"launch stopped before the harness started: {exc}")
            _launch_notice(run, d, str(exc))
            classification, code = "preflight_failed", 127
            return 1
        if d["adapter_id"] == "hermes":
            _refresh_hermes_providers()
        env = adapters.launch_env(adapter, env)
        with log_path.open("ab") as log:
            os.chmod(log_path, 0o600)
            stdin = subprocess.PIPE if prof.get("prompt") == "stdin" else subprocess.DEVNULL
            # The prompt itself is never persisted: evidence carries a placeholder in
            # the prompt's slot, built before the prompt is appended (#500).
            evidence_argv = list(argv)
            if prof.get("prompt") == "argv":
                argv, evidence_argv = argv + [prompt], evidence_argv + ["[PROMPT REDACTED]"]
            elif prof.get("prompt") == "argv-bound":
                flag = prof.get("prompt_flag", "--prompt=")
                argv, evidence_argv = argv + [flag + prompt], evidence_argv + [flag + "[PROMPT REDACTED]"]
            _record_launch_form(run, d, spec, "headless", evidence_argv,
                                transport=prof.get("prompt") or "file", output=spec.get("output"))
            # Revoked, cancelled or signalled since the claim: the agent must not start after that.
            if state_box["signal"]:
                raise _Stopped(state_box["signal"])
            if state_dispatch(dispatch_id).get("ended_at") or state_dispatch(dispatch_id)["status"] in ("exited", "failed", "cancelled"):
                classification = "duplicate_ignored"  # whoever ended it recorded the end
                return 0
            child = _spawn_agent(argv, spec["cwd"], env, stdin)
            _mark(dispatch_id, pid_child=child.pid)
            _agent_pgid_file(run, dispatch_id).write_text(str(child.pid))
            _record_identity(run["id"], dispatch_id, "agent", child.pid)
            cap = _wall_cap_seconds(prof)
            if cap:
                # A harness whose own timeout can fail to fire (agy stalled 3.5h
                # past --print-timeout 45m) is stopped here instead of hanging the task.
                def expire(pid=child.pid):
                    state_box["timed_out"] = True
                    _note(log_path, f"office: wall-clock cap of {cap / 60:g} min reached; stopping the agent")
                    _killpg(pid, signal.SIGTERM)
                    time.sleep(10)
                    _killpg(pid, portable.SIGKILL)
                timer = threading.Timer(cap, expire)
                timer.daemon = True
                timer.start()
            if stdin == subprocess.PIPE:
                try:
                    child.stdin.write(prompt.encode())
                    child.stdin.close()
                except BrokenPipeError:
                    pass
            sniffer = None if d.get("resumed_from") and not spec.get("headless_fresh") else _SessionSniffer(run, d, adapter, log_path)
            wrote = 0
            for chunk in iter(lambda: child.stdout.read1(65536), b""):
                wrote += len(chunk)
                log.write(chunk)
                log.flush()
                if sniffer:
                    sniffer.feed(chunk)
                if sys.stdout.isatty():
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.flush()
            child.wait()
        code = child.returncode
        if state_box.get("timed_out"):
            classification = "timeout"
        elif code is not None and code < 0:
            sig, classification = -code, "signal"
        elif state_box["signal"]:
            sig, classification = state_box["signal"], "signal"
        else:
            classification = "success" if code == 0 else "nonzero"
        classification = _audit_exit(adapter, prof, d.get("model") or "", usage_file, log_path, classification, code)
        if classification == "success" and not wrote and not output:
            # A worker with no reply file ended cleanly but said nothing: the
            # prompt may never have been consumed (adapter failure_signatures).
            _note(log_path, "the harness exited 0 with no output; the prompt may not have been consumed")
        # A headless reviewer's reply can come from its stdout (#399), so only silence counts.
        empty_reply = not wrote and _reply_file_missing(spec, classification)
    except _Stopped as stop:
        sig, classification = stop.signum, "signal"
    except FileNotFoundError as exc:
        code, classification = 127, "launch_failed"
        _note(log_path, f"launch failed: {exc}")
    except portable.ContainmentError as exc:  # Windows: the agent was ended before it ran
        classification = "launch_failed"
        _note(log_path, f"launch failed: the agent could not be contained in a job object: {exc}")
    except BaseException as exc:  # the classification must still be recorded
        classification = "supervisor_error"
        _note(log_path, f"supervisor error: {exc!r}")
    finally:
        if child is not None:
            # On Windows release the job before cache cleanup so descendants cannot recreate it.
            portable.release_group(child.pid)
        if (d and run and d.get("kind") == "reviewer" and classification != "duplicate_ignored"
                and ((child is not None and child.poll() is not None and _review_group_gone(child.pid))
                     or (child is None and not (spec.get("herdr_agent") or spec.get("external"))))):
            _clean_review_cache(run, d)
        # The executor monitor's last classifier-denial scan runs while the dispatch still holds its task, so a
        # denial written just before the executor exited is raised rather than lost.
        try:
            context_stop.set()
            if context_thread is not None:
                # A repeated signal during the wait must not skip recording the end below.
                with contextlib.suppress(BaseException):
                    context_thread.join(MONITOR_FINAL_SCAN_S)
            if classification != "duplicate_ignored":
                _finish(dispatch_id, code, sig, classification or "unknown", time.time() - started,
                        empty_reply=empty_reply)
        finally:
            if timer:
                timer.cancel()
            for s, handler in previous.items():
                signal.signal(s, handler if handler is not None else signal.SIG_DFL)
    return 0 if classification == "success" else 1


class _Stopped(BaseException):
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = int(signum)


def _note(log_path, text: str) -> None:
    if log_path is None:
        return
    try:
        with Path(log_path).open("ab") as log:
            log.write(f"\n[office] {text}\n".encode())
    except OSError:
        pass


def _audit_exit(adapter: dict, prof: dict, slug: str, usage_file: Path, log_path: Path, classification: str,
                code: int | None) -> str:
    """The classification once the harness's own report is read back. A report naming another model or provider than
    the pinned slug makes the run `wrong_model`, whatever the exit code. A failed run whose output matches an adapter
    failure signature is noted with that signature's attribution (a quota or account wall is not the model's fault)."""
    if classification in ("timeout", "signal"):
        return classification
    wrong = adapters.readback_problem(adapter, prof, slug, usage_file, code=code)
    if wrong:
        _note(log_path, f"wrong model: {wrong}")
        return "wrong_model"
    sig = adapters.classify_failure(adapter, _log_tail(log_path)) if classification == "nonzero" else None
    if sig:
        _note(log_path, f"exit {code} attributed to {sig.get('attribution')} ({sig.get('id')}), not the model")
    return classification


def _log_tail(log_path, size: int = 8000) -> str:
    try:
        with Path(log_path).open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _claim_supervisor(run: dict, dispatch_id: str) -> bool:
    """Take the dispatch's one supervisor slot as the first thing a supervisor does, before preflight or the agent
    start, and record its pid then (so a launcher's startup handshake measures supervisor entry, not agent startup).
    A compare-and-set in one `BEGIN IMMEDIATE` transaction: False when the dispatch ended, or a different supervisor
    process that is still alive holds it. A claim whose process is gone (or whose pid was reused) is taken over."""
    me = os.getpid()
    con = db.connect()
    try:
        with db.transaction(con, run["id"]):
            d = state.get_dispatch(con, dispatch_id)
            if d.get("ended_at") or d["status"] in ("exited", "failed", "cancelled"):
                return False
            held = d.get("supervisor_claim")
            if held and int(held) != me and not pid_gone(int(held)) and not _pid_reused(run, dispatch_id, int(held)):
                return False
            con.execute("UPDATE dispatches SET supervisor_claim=?, pid=?, last_seen_at=? WHERE id=?",
                        (str(me), me, now_iso(), dispatch_id))
    finally:
        con.close()
    _record_identity(run["id"], dispatch_id, "supervisor", me)
    return True


def _mark(dispatch_id: str, pid_child: int) -> None:
    con = db.connect()
    try:
        owner = (state.get_dispatch(con, dispatch_id) or {}).get("run_id")
        with db.transaction(con, owner, rules=storage_rules.TRIAL_EVENTS):
            con.execute("UPDATE dispatches SET pid=?, status=CASE WHEN status='launching' THEN 'running' ELSE status END, "
                        "last_seen_at=? WHERE id=?", (os.getpid(), now_iso(), dispatch_id))
            _trial_launched(con, dispatch_id)
            run_id = state.get_dispatch(con, dispatch_id)["run_id"]
    finally:
        con.close()
    _record_identity(run_id, dispatch_id, "supervisor", os.getpid())


def _reply_file_missing(spec: dict, classification: str) -> bool:
    """A reader (reviewer, vision) that ended cleanly without writing its reply file."""
    if classification != "success" or spec.get("kind") not in read_scope.READER_KINDS or not spec.get("output"):
        return False
    out = Path(spec["output"])
    return not (out.is_file() and out.stat().st_size > 0)


def _finish(dispatch_id: str, code, sig, classification: str, wall: float, *, empty_reply: bool = False,
            only_if_open: bool = False) -> None:
    accepted = False
    con = db.connect()
    try:
        walled, reset = False, None  # `wall` is the wall-clock seconds
        if classification != "success":
            # Read the wall, which may probe the harness's quota, before the write transaction opens.
            before = state.get_dispatch(con, dispatch_id)
            if before.get("triple") and not (only_if_open and before.get("ended_at")):
                before["terminal_classification"] = classification
                if _quota_wall(state.get_run(con, before["run_id"]), before):
                    walled, reset = True, _wall_reset(before)
        version.current()  # as in _end_dispatch: resolved before the write lock
        owner = (state.get_dispatch(con, dispatch_id) or {}).get("run_id")
        with db.transaction(con, owner, rules=storage_rules.DISPATCHING):
            d = state.get_dispatch(con, dispatch_id)
            if only_if_open and d.get("ended_at"):
                return  # another process recorded the end first; a recovery never overwrites it
            if classification == "success" and d.get("triple"):
                _clear_route_cooldown(con, d["triple"], d.get("harness"), d.get("invocation_model_id"))
                keys = [routing.demotion_key(d.get("harness"), d.get("invocation_model_id"), d.get("effort"))]
                if d.get("harness") == "agy":
                    keys.append(routing.harness_demotion_key("agy"))  # an AI-credits wall is cleared by a working agy
                con.executemany("DELETE FROM route_cooldowns WHERE route=?", [(k,) for k in keys])
            status = "cancelled" if d["status"] == "cancelled" else ("exited" if classification in ("success", "nonzero", "signal", "context_cap") else "failed")
            con.execute("UPDATE dispatches SET status=?, exit_code=?, signal=?, terminal_classification=?, ended_at=?, "
                        "wall_clock_seconds=? WHERE id=?", (status, code, sig, classification, now_iso(), wall, dispatch_id))
            run = state.get_run(con, d["run_id"])
            if classification != "success" and d.get("triple"):
                d["terminal_classification"] = classification
                if walled:
                    credits = _record_route_cooldown(con, run, d, reset=reset)
                    if credits:
                        state.emit(con, run, "route.failed",
                                   f"{d['task_id'] or d['role']} agy AI credits exhausted: every agy route skipped until "
                                   f"{credits.isoformat()[:16]}Z", task_id=d["task_id"], dispatch_id=dispatch_id,
                                   payload={"harness": "agy", "reason": "ai-credits-exhausted",
                                            "demoted_until": credits.isoformat()})
            # A reviewer that ended without a reply is not a plain success: the gate re-prompts or retries it.
            state.emit(con, run, "dispatch.ended", f"{d['task_id'] or d['role']} {d['role']} ended: {classification}"
                       + (" with an empty reply: no reply file was written" if empty_reply else "")
                       + (f" (exit {code})" if code not in (None, 0) else ""), audience="runtime",
                       task_id=d["task_id"], dispatch_id=dispatch_id,
                       payload={"exit_code": code, "signal": sig, "classification": classification,
                                **({"empty_reply": True} if empty_reply else {})})
            if d["kind"] in ("planner", "executor"):
                after_worker_exit(con, run, dispatch_id)
            if d["kind"] == "planner" and _submitted(con, d):
                # If a request arrived after this planner already submitted,
                # let its session end before starting the next revision.
                pending = con.execute("SELECT 1 FROM amendments WHERE run_id=? AND class='contract' "
                                      "AND to_plan_version IS NULL LIMIT 1", (run["id"],)).fetchone()
                if pending and not state.is_terminal(state.get_run(con, run["id"])):
                    run, handed_over = planner_eligibility.adopt_inline(con, state.get_run(con, run["id"]))
                    try:
                        if handed_over:
                            queued = con.execute("SELECT group_concat('A' || seq, ', ') FROM amendments WHERE run_id=? "
                                                 "AND class='contract' AND to_plan_version IS NULL", (run["id"],)).fetchone()[0]
                            state.emit(con, run, "plan.revision_pending_inline", f"contract amendment(s) {queued} wait for "
                                       f"the orchestrator: edit {planpath.display(run)}, then office amend plan --contract")
                        else:
                            create_planner_task(con, run)
                    except Refused as err:
                        # Never roll back the recorded end: block the planner with the reason.
                        state.update_task(con, run["id"], PLANNER_TASK, status="blocked",
                                          pause_reason=f"follow-up planner refused: {err.message}")
                        state.emit(con, run, "task.blocked", f"{PLANNER_TASK} follow-up revision not launched: "
                                   f"{err.message}; {err.next_step or ''}".strip(), task_id=PLANNER_TASK)
            if d["kind"] == "executor" and d.get("task_id") and _submitted(con, d):
                # The session that submitted is gone: tasks stacked after it may start (#398).
                start_stacked(con, run, d["task_id"])
            accepted = (d["kind"] in ("planner", "executor") and classification == "success"
                        and _submitted(con, d))
    finally:
        con.close()
    if accepted:
        # R1: a worker that ended with an accepted submission leaves no pane
        # behind. Every other end keeps its pane for diagnosis (R4).
        try:
            reclaim_pane(run, dispatch_id)
        except Exception as exc:  # reclaiming must never lose the recorded end
            _launch_notice(run, d, f"pane reclaim failed: {exc}")
    con = db.connect()
    try:
        jobs.kick(con, d["run_id"])
    finally:
        con.close()


def after_worker_exit(con, run: dict, dispatch_id: str) -> None:
    """A worker that exits without submitting leaves a blocker, not a pass. A trial's worker that ends
    with no submission, no refusal and no question goes to the trial recovery instead of a relaunch on the
    route that just failed; any other end settles the trial (`submitted`, or `abandoned`)."""
    _after_worker_exit(con, run, dispatch_id)
    _close_trial(con, run, dispatch_id)


def _after_worker_exit(con, run: dict, dispatch_id: str) -> None:
    d = state.get_dispatch(con, dispatch_id)
    task = state.get_task(con, run["id"], d["task_id"]) if d.get("task_id") else None
    if task is None or task["current_dispatch_id"] != dispatch_id:
        return
    # #939: an orchestrator-requested rotation's job owns this end. Stopping the
    # old writer is neither an executor failure nor a route failure, so never
    # auto-retry it or consume a retry allowance.
    from office import executor_context
    if (executor_context.rotation_requested(d) and task["status"] in ("running", "launching")
            and not con.execute("SELECT 1 FROM revisions WHERE dispatch_id=?", (dispatch_id,)).fetchone()):
        return
    if task["status"] == "changes_required":
        # Findings arrived while this session was alive and it ended without
        # acting on them: they wait for the orchestrator (office rerun), R8.
        state.emit(con, run, "task.findings_queued", f"{task['id']} worker ended with findings open: "
                   f"office rerun {task['id']} --resume | --fresh", task_id=task["id"])
        return
    if task["status"] in ("running", "launching"):
        submitted = con.execute("SELECT 1 FROM revisions WHERE dispatch_id=?", (dispatch_id,)).fetchone()
        plan_sub = con.execute("SELECT 1 FROM plans WHERE run_id=? AND created_by=?", (run["id"], dispatch_id)).fetchone()
        if submitted or plan_sub:
            return
        refused = con.execute("SELECT summary FROM events WHERE run_id=? AND dispatch_id=? AND kind='submit.refused' "
                              "ORDER BY seq DESC LIMIT 1", (run["id"], dispatch_id)).fetchone()
        if refused:
            # The worker's submit was refused for a reason a fresh session would
            # hit again; the orchestrator must amend the scope or the brief.
            state.update_task(con, run["id"], task["id"], status="blocked", pause_reason=f"submit refused: {refused[0]}")
            first, scope = lane_repair.amend_step(con, run, task)
            amend = (f'{first}office amend {scope} --contract -- "<delta>"' if lane_repair.is_repair(task)
                     else f"office amend {scope} -- ...")
            state.emit(con, run, "task.blocked", f"{task['id']} submit refused ({refused[0]}); amend the scope "
                       f"({amend}) or the brief; work is preserved in its worktree",
                       task_id=task["id"])
            return
        wall = _quota_wall(run, d)
        if wall and _queue_trial_recovery(con, run, d, f"harness quota wall: {wall}"):
            return  # a trial that hit a quota wall before any work falls back; one that worked blocks
        if wall:
            # Relaunching on the same route lands in the same exhausted quota
            # (issue #267 A3): block at once and say so, never retry.
            state.update_task(con, run["id"], task["id"], status="blocked",
                              pause_reason=f"harness quota exhausted on {d['triple']}: {wall}")
            state.emit(con, run, "task.blocked", f"{task['id']} worker hit a harness quota wall on {d['triple']} "
                       f"({wall}); not relaunching into the same quota. After it resets: office rerun {task['id']} "
                       f"--fresh; work is preserved in its worktree", task_id=task["id"])
            return
        from office import questions
        # Only an executor that ended cleanly stopped to ask: a crashed or killed worker's last
        # line is narration, and a planner question has no amend/rerun path (review F3, F6).
        asked = _ended_on_question(run, d) if _may_end_on_question(d) else None
        if asked:
            # A worker that stopped to ask needs an answer, not the same brief again: a
            # relaunch asks the same question (run 330605a8 relaunched one twice).
            state.update_task(con, run["id"], task["id"], status="blocked",
                              pause_reason=questions.ENDED_PREFIX + asked["question"][:200])
            state.emit(con, run, "task.blocked", f"{task['id']} worker ended on a question; answer it: "
                       f"{questions.answer_command(d, asked)}; work is preserved in its worktree", task_id=task["id"])
            return
        acked = [r[0] for r in con.execute("SELECT amendment_id FROM deliveries WHERE run_id=? AND dispatch_id=? "
                                           "AND status='applied' ORDER BY applied_at NULLS FIRST", (run["id"], dispatch_id))]
        if acked and task.get("current_revision_id"):
            # An amendment relaunch whose session acknowledged it and ended without
            # submitting (D24): a blind relaunch repeats the same brief with nothing left
            # to ack. The task keeps its revision and waits for the orchestrator, whose
            # next: line names the rerun; it is not shown live.
            which = ", ".join(dict.fromkeys(acked))
            state.update_task(con, run["id"], task["id"], status="changes_required",
                              pause_reason=f"{which} applied; the session ended without submitting")
            state.emit(con, run, "task.findings_queued", f"{task['id']} applied {which} and its session ended without "
                       f"submitting: office rerun {task['id']} --resume (resubmits on the amended contract) | --fresh",
                       task_id=task["id"])
            return
        if d["kind"] == "executor" and not open_trial(con, dispatch_id) and _queue_route_fallback(con, run, task, d):
            return  # the route itself failed: logged, demoted for a TTL, and the next eligible route takes over (#845)
        if _queue_trial_recovery(con, run, d, f"worker ended ({d['terminal_classification']}) without submitting"):
            return
        # A dispatch that raised stopped on purpose (an answer, not a retry, resolves it): it is no failed attempt.
        retries = con.execute("SELECT COUNT(*) FROM dispatches d WHERE d.run_id=? AND d.task_id=? AND d.terminal_classification "
                              "IS NOT NULL AND NOT EXISTS (SELECT 1 FROM revisions r WHERE r.dispatch_id=d.id) "
                              "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.run_id=d.run_id AND e.dispatch_id=d.id "
                              "AND e.kind='task.raised')", (run["id"], task["id"])).fetchone()[0]
        limit = (state.pinned_config(run).get("verification") or {}).get("environment_retry_max", 2)
        if retries <= limit:
            state.emit(con, run, "task.relaunch", f"{task['id']} worker ended ({d['terminal_classification']}) "
                       f"without submitting; relaunching {retries}/{limit}", audience="runtime", task_id=task["id"])
            _launch_or_block(con, run, task["id"], role=d["role"])
            return
        state.update_task(con, run["id"], task["id"], status="blocked",
                          pause_reason=f"worker ended ({d['terminal_classification']}) without submitting")
        state.emit(con, run, "task.blocked", f"{task['id']} worker ended without submitting "
                   f"({d['terminal_classification']}); work is preserved in its worktree", task_id=task["id"])


# ------------------------------------------------------------------ runtime route failure and fallback (#845)

# What a harness prints when the route itself cannot run. Quota walls are handled before this (cooldown).
_ROUTE_FAILURE_SIGNATURES = (
    ("unsupported-model-effort", r"unknown model|model\b.{0,80}(not (found|supported|available|exist)|does not exist|invalid)"
                                 r"|invalid (model|effort|reasoning)|unsupported .{0,30}(effort|reasoning|model)"
                                 r"|(effort|reasoning)\b.{0,40}(not supported|invalid|unsupported)"
                                 r"|(unknown|unrecognized|invalid|unexpected) (option|flag|argument|parameter)\b.{0,60}(effort|reasoning|thinking|model)"),
    ("quota", r"quota (exceeded|exhausted|limit)|rate[- ]?limit(ed)?|\b429\b|usage limit reached|"
              r"credits? (exhausted|depleted)|weekly limit reached|credits? balance .{0,20}too low|resource_exhausted|out of (ai )?credits"),
    ("auth", r"not logged in|please run /login|authentication (failed|required)|unauthorized|\b401\b|invalid api key"),
    ("transport", r"connection (reset|refused|closed)|econnreset|etimedout|socket hang up|network (error|is unreachable)"
                  r"|service unavailable|\b50[234]\b|overloaded"),
)


def route_failure(classification: str | None, text: str) -> tuple[str, str] | None:
    """(reason class, detail) when a worker's end is a failure of its route (unsupported model or effort, auth,
    timeout, transport death, launch failure), else None. The detail is the tail of the harness log (stdout and stderr merged)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("[office]")]
    tail = "\n".join(lines[-8:])[-600:]
    if classification == "launch_failed":
        return "launch-failed", tail or "the harness executable could not be launched"
    if classification == "timeout":
        return "timeout", tail or "the worker timed out"
    if classification == "nonzero":
        for reason, pattern in _ROUTE_FAILURE_SIGNATURES:
            if re.search(pattern, tail, re.I):
                return reason, tail
    return None


def _queue_route_fallback(con, run: dict, task: dict, d: dict) -> bool:
    """Log a structured route failure, demote the route for a TTL (never permanently) and queue the fallback
    to the next eligible route. A route the user or orchestrator declared falls through the same way, with the
    notice logged (#1454); only an authorization failure stops. False when the end was not a route failure."""
    from office import gates
    failure = route_failure(d.get("terminal_classification"),
                            gates._log_text(d, paths.run_dir(run["id"]) / "dispatches" / d["id"]))
    if failure is None:
        return False
    reason, detail = failure
    now = datetime.now(timezone.utc)
    from office import cooldowns
    ttl = cooldowns.ttl(state.pinned_config(run)) if reason == "quota" \
        else timedelta(minutes=route_policy.ROUTE_FAILURE_TTL_MINUTES)
    expires = (now + ttl).isoformat()
    keys = [routing.demotion_key(d.get("harness"), d.get("invocation_model_id"), d.get("effort"))]
    if reason == "auth":
        keys.append(routing.harness_demotion_key(d.get("harness")))  # every route on a signed-out harness fails alike
    if reason == "quota":
        # Only a verified provider/account/pool receipt can demote siblings.
        # Differently authenticated accounts are never inferred to share quota.
        candidate = (d.get("route") or {}).get("candidate") or {}
        if pooled := routing.verified_shared_quota_pool_key(candidate):
            keys.append(pooled)
    for key in keys:
        con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(route) DO UPDATE SET expires_at=excluded.expires_at, updated_at=excluded.updated_at",
                    (key, expires, now.isoformat()))
    declared = bool(d.get("override_json"))
    tid = task["id"]
    state.emit(con, run, "route.failed",
               f"{tid} route {d.get('triple')} failed at runtime ({reason}): {detail.splitlines()[-1][:160] if detail else 'no output'}; "
               f"demoted until {expires[:16]}Z" + ("; declared route" if declared else "")
               + "; falling back to the next allowed rung",
               task_id=tid, dispatch_id=d["id"],
               payload={"route": d.get("triple"), "harness": d.get("harness"), "model": d.get("invocation_model_id"),
                        "effort": d.get("effort"), "reason": reason, "classification": d.get("terminal_classification"),
                        "exit_code": d.get("exit_code"), "stderr_tail": detail, "demoted_until": expires,
                        "declared": declared})
    # Authentication/authorization failures are hard security stops: a retry on
    # another model or account would silently bypass the operator's permissions.
    if reason == "auth":
        state.update_task(con, run["id"], tid, status="blocked",
                          pause_reason=f"authorization failure on {d.get('triple')}; operator intervention required")
        state.emit(con, run, "task.blocked", f"{tid} stopped after authorization failure; no automatic fallback",
                   task_id=tid, dispatch_id=d["id"])
        return True
    state.enqueue(con, run, "route_fallback", {"dispatch_id": d["id"], "task_id": tid, "reason": reason},
                  dedup_key=f"route-fallback:{d['id']}", max_attempts=2)
    return True


def job_route_fallback(con, run: dict, job: dict) -> dict:
    """Dispatch the next eligible route after a runtime route failure. The failed route is demoted, so a fresh
    reroute cannot pick it again; with no eligible route left the task blocks with the reasons."""
    d = state.get_dispatch(con, job["payload"]["dispatch_id"])
    task = state.get_task(con, run["id"], d["task_id"]) if d else None
    if task is None or task["current_dispatch_id"] != d["id"] or task["status"] not in ("running", "launching"):
        return {"skipped": "superseded"}
    tid = task["id"]
    counted = routing.launch_counts(con)
    try:
        fresh = planned_route(con, run, task, reroute=True)
        why = None if fresh.get("status") == "selected" else _route_failure(tid, fresh)
    except Refused as refused:
        fresh, why = None, refused.message
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        run = state.get_run(con, run["id"])
        task = state.get_task(con, run["id"], tid)
        if task["current_dispatch_id"] != d["id"] or task["status"] not in ("running", "launching") or state.is_terminal(run):
            return {"skipped": "state-changed"}
        if why is None and (full := routing.filled_since(con, fresh.get("candidate"), counted)):
            queue_route_wait(con, run, "route_fallback", job["payload"], datetime.now(timezone.utc), task_id=tid,
                             dedup=f"route-fallback:{d['id']}")
            return {"requeued": full}
        if why is None:
            try:
                _record_routing(con, run, fresh)
                note_route(con, run, task, fresh)
                new = request_launch(con, run, tid, role="executor", decision=fresh, base=d.get("base_commit"))
            except Refused as refused:
                why = f"the fallback was refused ({refused.message})"
            else:
                state.record_route_change(con, run, tid, d.get("triple"), fresh["selected"], kind="runtime-fallback",
                                          actor="office", dispatch_id=new,
                                          reason=f"{d.get('triple')} failed at runtime ({job['payload'].get('reason')})")
                state.emit(con, run, "route.fallback", f"{tid} fell back from {d.get('triple')} to {fresh['selected']} "
                           f"as {new} after a runtime failure ({job['payload'].get('reason')})",
                           task_id=tid, dispatch_id=new)
                return {"fallback": fresh["selected"], "dispatch": new}
        # A wall-cap or timeout stop is not a route that is out for a while: waiting would relaunch the same hang
        # every bench TTL without bound. It falls through the remaining rungs, then blocks with a named reason.
        wake = bench_wait(con, fresh) if fresh and job["payload"].get("reason") != "timeout" else None
        if wake is not None:
            if queue_route_wait(con, run, "route_fallback", job["payload"], wake, task_id=tid,
                                dedup=f"route-fallback:{d['id']}"):
                state.emit(con, run, "route.waiting", f"{tid} route {d.get('triple')} failed at runtime and every allowed "
                           f"route is benched; retrying at {wake.isoformat(timespec='minutes')} (earliest cooldown expiry or "
                           "a cooldown cleared). No action needed: it launches on its own", task_id=tid,
                           payload={"wake": wake.isoformat(), "after": d.get("triple")})
            return {"waiting_until": wake.isoformat()}
        state.update_task(con, run["id"], tid, status="blocked",
                          pause_reason=f"route {d.get('triple')} failed and no fallback is eligible: {why}"[:300])
        state.emit(con, run, "task.blocked", f"{tid} route {d.get('triple')} failed at runtime and no allowed rung "
                   f"qualifies now ({why}); work is preserved in its worktree. office inspect route {tid} shows each "
                   f"rung's rejection; office dispatch {tid} --reroute continues once the policy or availability changes",
                   task_id=tid)
    return {"blocked": why}


# ------------------------------------------------------------------ every allowed rung benched: wait (#1454)

BENCH_CATEGORIES = frozenset({"rate-limited", "route-demoted"})
BENCH_RECHECK = timedelta(minutes=10)  # a cooldown cleared by hand (office route cooldown clear) ends the wait: look again


def _bench_keys(rejections: list[dict]) -> set[str]:
    """The route_cooldowns keys that can bench the rejected rungs: invocation, demotion, harness-wide and pool."""
    keys: set[str] = set()
    for r in rejections:
        m = routing.CANDIDATE_ID_RE.match(str(r.get("candidate")))
        if m:
            harness, model, effort = m["harness"], m["model"], m["effort"]
            keys |= {routing.cooldown_key(harness, model), routing.demotion_key(harness, model, effort),
                     routing.harness_demotion_key(harness)}
            if pool := routing.shared_quota_pool_key(harness, model):
                keys.add(pool)
    return keys


def bench_wait(con, decision: dict | None) -> datetime | None:
    """When a route decision failed only because routes are benched (a quota wall, usage limit or demotion), the
    time to look again: the earliest live cooldown expiry (#1501), at most one recheck interval away so a cooldown
    cleared by hand ends the wait early. None when no bench is the cause: a deny, a capability gap or a missing
    harness needs a policy change, not time."""
    if not decision or decision.get("status") == "selected":
        return None
    benched = [r for r in decision.get("rejected") or [] if r.get("category") in BENCH_CATEGORIES]
    if not benched:
        return None
    from office import cooldowns
    now = datetime.now(timezone.utc)
    benches = cooldowns.active(con, now)
    own = _bench_keys(benched)
    benches = [b for b in benches if b["route"] in own] or benches  # an unparseable rung falls back to every bench
    soonest = parse_iso(benches[0]["expires_at"]) if benches else now
    return min(max(soonest, now), now + BENCH_RECHECK)


def queue_route_wait(con, run: dict, kind: str, payload: dict, wake: datetime, *, task_id: str, dedup: str) -> bool:
    """Queue `kind` to run at `wake`, unless one is already queued for the task. True when queued. The caller
    holds the transaction or passes none (the job's own attempt is `claimed`, so it never blocks its successor)."""
    with db.transaction(con, run["id"]):
        if con.execute("SELECT 1 FROM outbox WHERE run_id=? AND kind=? AND status='queued' "
                       "AND json_extract(payload_json,'$.task_id')=?", (run["id"], kind, task_id)).fetchone():
            return False
        return bool(state.enqueue(con, run, kind, payload, dedup_key=f"{dedup}:wait:{wake.isoformat()}",
                                  max_attempts=2, not_before=wake.isoformat()))


def _defer_for_benches(con, run: dict, task: dict, decision: dict, res: Result) -> bool:
    """Every allowed rung is cooling down: queue the dispatch for the earliest cooldown expiry instead of
    refusing it (#1454). False when no bench is the cause. Caller holds the transaction."""
    wake = bench_wait(con, decision)
    if wake is None:
        return False
    tid = task["id"]
    stamp = wake.isoformat(timespec="minutes")
    if queue_route_wait(con, run, "route_wait", {"task_id": tid}, wake, task_id=tid, dedup=f"route-wait:{tid}"):
        state.emit(con, run, "route.waiting", f"{tid} every allowed route is benched ({_route_failure(tid, decision)}); "
                   f"it launches on its own at {stamp} or once a cooldown is cleared", task_id=tid,
                   payload={"wake": wake.isoformat()})
    res.add(f"{tid} waits for a route: every allowed route is benched; it launches on its own at {stamp} or once a "
            "cooldown is cleared (office route cooldown list shows them). No action needed")
    return True


def job_route_wait(con, run: dict, job: dict) -> dict:
    """Dispatch a task that waited for a benched route. `dispatch` routes again: it launches when a rung is back,
    or queues the next wait when every rung is still benched."""
    tid = job["payload"]["task_id"]
    task = state.get_task(con, run["id"], tid)
    if task is None or task["status"] != "planned":
        return {"skipped": "state-changed"}
    dispatch(con, run, [tid])  # a Refused fails the job; jobs.on_permanent_failure returns the task to ready
    return {"dispatched": tid}


# ------------------------------------------------------------------ trial launch-failure recovery (#494)



def trial_launch_failed(con, run: dict, dispatch_id: str | None, why: str, next_step: str | None = None) -> bool:
    """A trial dispatch whose launch job failed for good: queue its recovery instead of a bare blocker.
    False when the dispatch is not a live trial. Caller holds the transaction."""
    return _queue_trial_recovery(con, run, state.get_dispatch(con, dispatch_id) if dispatch_id else None, why, next_step)


def _queue_trial_recovery(con, run: dict, d: dict | None, why: str, next_step: str | None = None) -> bool:
    """`next_step` is what the refusal that ended the launch says to do; a recovery that blocks shows it (#1781)."""
    trial = open_trial(con, (d or {}).get("id"))
    if not trial:
        return False
    # The mark keeps `_close_trial` from abandoning a trial whose recovery is on its way.
    con.execute("UPDATE route_trials SET outcome=?, updated_at=? WHERE id=?",
                (dumps({"recovery": "queued", "why": why[:300], "next_step": next_step}), now_iso(), trial["id"]))
    state.enqueue(con, run, "trial_recovery", {"dispatch_id": d["id"], "task_id": d["task_id"], "why": why[:300]},
                  dedup_key=f"trial-recovery:{d['id']}", max_attempts=2)
    state.emit(con, run, "trial.recovering", f"{d['task_id']} trial route {trial['route']} did not run to a submission "
               f"({why[:120]}); confirming its worker is gone, then falling back to {trial['fallback_route']} if no "
               "work started", audience="runtime", task_id=d["task_id"], dispatch_id=d["id"])
    return True


def _close_trial(con, run: dict, dispatch_id: str) -> None:
    """The end of a trial dispatch the recovery did not take: a revision makes it `submitted`, anything
    else `abandoned` (revoked, signalled, ended on a question or a refused submit)."""
    trial = open_trial(con, dispatch_id)
    if not trial or "recovery" in (loads(trial.get("outcome"), None) or {}):
        return
    if con.execute("SELECT 1 FROM revisions WHERE dispatch_id=?", (dispatch_id,)).fetchone():
        trial_submitted(con, dispatch_id)
    else:
        abandon_trial(con, dispatch_id, "the worker ended without a submission and without a recovery")


def _system_tool(name: str, *system: str) -> str:
    """A system tool by absolute path, so a restricted PATH (a sandbox, a test) cannot hide it."""
    return next((p for p in system if os.access(p, os.X_OK)), shutil.which(name) or name)


_PS_ROW = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(\w{3}\s+\w{3}\s+\d+\s+[\d:]{8}\s+\d{4})\s+(.*)$")


def _process_table() -> list[tuple[int, int, int, str, str, str]] | None:
    """(pid, ppid, pgid, state, start, command-and-environment) for every process, or None when the table cannot be
    trusted. `ps` runs in the C locale, so the start time parses (and matches a recorded identity) whatever the
    user's locale is; a table that does not contain this very process was misread, and says nothing.
    On Windows the table is a process snapshot: no process groups (pgid 0), no zombies, and no environment, so a
    worker is found by its recorded roots and their descendants."""
    if portable.IS_WINDOWS:
        table = portable.windows_process_table()
        return None if table is None else [(pid, ppid, 0, "R", start, name) for pid, ppid, start, name in table]
    try:
        listing = subprocess.run([_system_tool("ps", "/bin/ps", "/usr/bin/ps"), "-axeww", "-o", "pid=,ppid=,pgid=,stat=,lstart=,command="],
                                 capture_output=True,
                                 text=True, timeout=10, check=True, env={**os.environ, "LC_ALL": "C", "LANG": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [(int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4), " ".join(m.group(5).split()), m.group(6))
            for m in map(_PS_ROW.match, listing.splitlines()) if m]
    return rows if any(r[0] == os.getpid() for r in rows) else None


def _terminate_worker(pgid: int, tree: "_WorkerTree", *, term_wait: float = 3.0, kill_wait: float = 3.0) -> bool:
    """SIGTERM, then SIGKILL, the verified agent group (`pgid`, 0 for none) and every process the tree
    attributes to the worker; True once a scan finds none. A zombie is not a process that can write, and the
    scan does not count it."""
    for sig, wait in ((signal.SIGTERM, term_wait), (portable.SIGKILL, kill_wait)):
        pids = tree.scan()
        if pids is None:
            return False
        if not pids:
            return True
        if pgid > 1:
            with contextlib.suppress(OSError):
                portable.killpg(pgid, sig)
        if tree.job:
            portable.kill_group(*tree.job)  # every member at once, a child started since the scan included
        for pid in pids:
            with contextlib.suppress(OSError):
                portable.kill(pid, sig)
        deadline = time.time() + wait
        while time.time() < deadline:
            time.sleep(0.1)
            pids = tree.scan()
            if pids is None:
                return False
            if not pids:
                return True
    pids = tree.scan()
    return pids is not None and not pids


class _WorkerTree:
    """The processes of one dispatch's worker: a recorded root that is still the process it was recorded as
    (pid and start time), anything that carries the dispatch's id in its environment, and everything
    descended from either. A process that left the group (setsid) is still found by its environment.
    This process and its ancestors are never the worker, whatever they carry."""

    def __init__(self, dispatch_id: str, roots: dict[int, str], pgid: int = 0, job: tuple[int, str] | None = None) -> None:
        self.tag = re.compile(rf"(?:^|\s){_WORKER_TAG}={re.escape(dispatch_id)}(?:\s|$)")
        self.roots = roots
        self.pgid = pgid  # the verified agent's process group: every live member of it is the worker's
        self.job = job  # Windows: the recorded agent (pid, start) whose job object is that group
        self.seen: dict[int, str] = {}
        self.gone: dict[int, int] = {}  # Windows: when a recorded process was first seen exited or reused

    def scan(self, _root=None) -> set[int] | None:
        table = _process_table()
        if table is None:
            return None
        children: dict[int, list[int]] = {}
        started, parent, tagged, grouped = {}, {}, set(), set()
        for pid, ppid, pgid, state_, start, command in table:
            if state_.startswith("Z"):
                continue  # exited and waiting to be reaped: it cannot write
            children.setdefault(ppid, []).append(pid)
            started[pid], parent[pid] = start, ppid
            if self.tag.search(command):
                tagged.add(pid)
            if self.pgid > 1 and pgid == self.pgid:
                grouped.add(pid)
        if self.job:
            members = portable.group_members(*self.job)
            if members is None:
                return None  # the job exists and cannot be read: its members are unknown, not absent
            grouped |= members & started.keys()
        mine, pid = set(), os.getpid()
        while pid in parent and pid not in mine:
            mine.add(pid)
            pid = parent[pid]

        def started_by_me(pid: int) -> bool:
            seen = set()
            while pid in parent and pid not in seen:
                if pid == os.getpid():
                    return True
                seen.add(pid)
                pid = parent[pid]
            return False

        follows = portable.orphan_filter(self.gone, {**self.seen, **self.roots}, started)

        def with_descendants(seed) -> set[int]:
            out, queue = set(mine), list(seed)  # this process and its ancestors are never walked into
            while queue:
                pid = queue.pop()
                if pid not in out:
                    out.add(pid)
                    queue.extend(c for c in children.get(pid, []) if follows(pid, c))
            return out - mine

        # A named process that has since exited still links its children on Windows, where they keep its pid as ppid.
        named = {p for p, st in {**self.seen, **self.roots}.items() if started.get(p, st) == st}
        # A tag alone is not proof: the `ps`, `lsof` or `git` this process runs inherits the tag it carries. A
        # recorded identity or the agent's group stays the worker's whoever started it.
        found = with_descendants(named | grouped) | with_descendants(p for p in tagged if p not in mine and not started_by_me(p))
        found = {p for p in found if p in started and p > 1}
        self.seen.update({p: started[p] for p in found})
        return found


def _recorded_identity(run: dict, dispatch_id: str, which: str) -> dict | None:
    try:
        rec = json.loads(_identity_file(run["id"], dispatch_id, which).read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec.get("pid"), int) else None


def stop_worker_tree(run: dict, d: dict) -> tuple[bool, str]:
    """Terminate the failed dispatch's worker process tree and confirm it is gone: (confirmed, detail).

    Roots come from the identities recorded at launch (supervisor and agent, each a pid and start time)
    and the pane Herdr hosts. Closing a pane or ending a binding is not proof of exit, so after the
    signals the tree is scanned again and must be empty. A recorded process whose identity cannot be
    read (alive but no readable start time, or a live pid with no record), or a process table that cannot
    be read, is not confirmed: the caller blocks rather than starting a second writer."""
    notes: list[str] = []
    if d.get("launcher") == "herdr" and d.get("pane_id") and shutil.which("herdr"):
        try:
            notes.append(f"pane {reclaim_pane(run, d['id'], explicit=True)}")
        except Exception as exc:  # the process scan below still decides
            notes.append(f"pane close failed: {exc}")
    roots: dict[int, str] = {}
    agent_pgid = 0
    for which in ("supervisor", "agent"):
        rec = _recorded_identity(run, d["id"], which)
        if rec is None:
            continue
        pid = rec["pid"]
        if pid_state(pid) == DEAD:
            continue
        # A record made by this version carries the C-locale start; an older one only the user-locale start.
        recorded, now = ((rec["c_start"], _c_start(pid)) if rec.get("c_start") else (rec.get("start"), process_start(pid)))
        if not recorded or now is None:
            return False, f"recorded {which} pid {pid} is alive and its identity cannot be proven (start time unreadable)"
        if now == recorded:
            roots[pid] = _c_start(pid) or now
            agent_pgid = pid if which == "agent" else agent_pgid
    if not agent_pgid:
        # The leader may be gone while a member of its group is not. A group id cannot be reused while the group has
        # members, so the recorded one is the worker's unless a live process now has that pid (a new group may have it).
        try:
            recorded = int(_agent_pgid_file(run, d["id"]).read_text().strip())
        except (OSError, ValueError):
            recorded = 0
        if recorded > 1 and pid_state(recorded) == DEAD:
            agent_pgid = recorded
    pid = d.get("pid")
    if pid and pid != os.getpid() and not _recorded_identity(run, d["id"], "supervisor") and pid_alive(pid):
        return False, f"supervisor pid {pid} is alive and has no recorded identity to prove which process it is"
    job = None
    if portable.IS_WINDOWS and d.get("launcher") != "herdr":
        # The agent's job object outlives its leader and is named after it, so the record names the group even
        # once the leader is gone and its pid reused.
        rec = _recorded_identity(run, d["id"], "agent")
        job = (rec["pid"], rec["c_start"]) if rec and rec.get("c_start") else None
    tree = _WorkerTree(d["id"], roots, agent_pgid, job)
    gone = _terminate_worker(agent_pgid, tree)
    left = tree.scan()
    if not gone or left is None or left:
        return False, ("worker processes remain: " + (", ".join(map(str, sorted(left))) if left else
                                                      "the process table cannot be read, so exit is unconfirmed"
                                                      if not job else
                                                      "the process table or the agent's job object cannot be read, so exit is unconfirmed"))
    # A helper that cleared its environment and left the group carries nothing that names the dispatch. If
    # one still has the worktree as its working directory it may be writing there: not confirmed.
    if d.get("worktree") and Path(d["worktree"]).is_dir():
        for attempt in range(3):  # a closing pane's shell takes a moment to go
            holders = _cwd_holders(Path(d["worktree"]), since=parse_iso(d["started_at"]).timestamp()
                                   if d.get("started_at") else None)
            table = _process_table()
            if holders is None or table is None:
                return False, "the processes working in the worktree cannot be listed, so exit is unconfirmed"
            holders = _foreign(holders, table)
            if not holders:
                break
            time.sleep(0.5)
        else:
            names = {row[0]: row[5].split(None, 1)[0] for row in table if row[0] in holders}
            return False, ("processes with an unattributed working directory in the worktree remain: "
                           + ", ".join(f"{pid} ({names.get(pid, '?')})" for pid in sorted(holders)))
    return True, "; ".join([*notes, f"confirmed no process of {d['id']} remains"
                            + (f" (terminated {len(roots)} recorded)" if roots else "")])


def _file_stamp(path: Path) -> str:
    """What changes when a file does: link text for a symlink (never followed), else size and mtime."""
    try:
        st = path.lstat()
    except OSError:
        return "gone"
    if not stat.S_ISLNK(st.st_mode):
        return f"{st.st_size}:{st.st_mtime_ns}"
    text = os.readlink(path)
    # Windows reports an absolute target in its `\\?\` device form; the stamp keeps the path as written
    return "link:" + (text[4:] if portable.IS_WINDOWS and text.startswith("\\\\?\\") else text)


def _worktree_snapshot(wt: Path) -> dict | None:
    """HEAD, the index, and a stamp for every tracked and every non-ignored untracked path. Taken until two
    consecutive reads agree, so it describes a worktree nothing is writing. None when it never settles or git
    cannot say. The worktree is the failed agent's, so this reads names and stamps only: `git status` would
    hash content through whatever filter drivers the agent configured, and run them here."""
    def git_z(*args: str) -> list[str]:
        raw = subprocess.run(["git", "-C", str(wt), "-c", "core.fsmonitor=false", *args], capture_output=True, timeout=120)
        if raw.returncode != 0:
            raise OSError(raw.stderr.decode("utf-8", "replace"))
        return [x for x in raw.stdout.decode("utf-8", "surrogateescape").split("\0") if x]

    def once() -> dict | None:
        try:
            head = paths.git(wt, "rev-parse", "HEAD")
            index = hashlib.sha256("\0".join(git_z("ls-files", "-s", "-z")).encode("utf-8", "surrogateescape")).hexdigest()
            names = sorted({*git_z("ls-files", "-z"), *git_z("ls-files", "-o", "-z", "--exclude-standard")})
        except (OSError, subprocess.SubprocessError, paths.GitError):
            return None
        return {"head": head, "index": index, "files": {name: _file_stamp(wt / name) for name in names}}

    previous = once()
    for _ in range(4):
        time.sleep(0.2)
        current = once()
        if current is not None and current == previous:
            return current
        previous = current
    return None


def _foreign(pids: set[int], table: list[tuple]) -> set[int]:
    """`pids` that are neither this process, its ancestors, nor something this process started (the `lsof`
    that listed them, a `git` it ran: a supervisor that works from the worktree gives them that directory), and
    that still exist in `table`."""
    parent = {row[0]: row[1] for row in table}
    me, mine = os.getpid(), set()
    pid = me
    while pid in parent and pid not in mine:
        mine.add(pid)
        pid = parent[pid]

    def ours(pid: int) -> bool:
        seen = set()
        while pid in parent and pid not in seen:
            seen.add(pid)
            pid = parent[pid]
            if pid == me:
                return True
        return False

    return {p for p in pids if p in parent and p not in mine and not ours(p)}


def _proc_owner(entry: Path) -> int | None:
    """The real uid of a Linux process (`Uid:` in /proc/<pid>/status, which every user can read), or None
    when it cannot be read. Not the owner of the /proc entry: the kernel shows a non-dumpable process
    (a setuid program, one that dropped dumpability) as root's there, though this user started it."""
    try:
        for line in (entry / "status").read_text().splitlines():
            if line.startswith("Uid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _proc_started(entry: Path) -> float | None:
    """When a Linux process started (epoch seconds), from /proc/<pid>/stat, which every user can read; None
    when it cannot be read."""
    try:
        fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        btime = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                     if line.startswith("btime "))
        return btime + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _cwd_holders(wt: Path, since: float | None = None) -> set[int] | None:
    """Processes whose working directory is inside `wt`, or None when they cannot be listed. Linux reads
    /proc; elsewhere `lsof`, whose failure (nonzero beyond its "nothing found", or no listing at all) is not
    an empty answer. `since` is when the failed dispatch began: on Linux a process that hides its directory
    but started before then cannot be one its worker started."""
    root = str(wt.resolve())
    inside = lambda path: path == root or path.startswith(root + os.sep)
    if portable.IS_WINDOWS:
        cwds = portable.windows_cwds()
        if cwds is None:
            return None
        # A process keeps its directory as it was spelled (a junction, a subst or mapped drive, an 8.3 name);
        # the worktree path is resolved, so each directory is resolved the same way before comparing.
        root = os.path.normcase(root.rstrip("\\/"))
        spelled = lambda cwd: os.path.normcase(cwd).rstrip("\\/")
        return {pid for pid, cwd in cwds.items()
                if inside(spelled(os.path.normpath(cwd))) or inside(spelled(os.path.realpath(cwd)))}
    if Path("/proc/self/cwd").exists():
        holders = set()
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    if inside(os.readlink(entry / "cwd")):
                        holders.add(int(entry.name))
                except (FileNotFoundError, ProcessLookupError):
                    continue  # gone since the listing
                except PermissionError:
                    # Another account's process (init, a system daemon: its real uid is not this user's) hides
                    # its directory from this user; a worker Office started runs as this user, and a setuid
                    # program it runs keeps this user's real uid. One of this user's that keeps privileges
                    # (`systemd --user`, `(sd-pam)`) hides it too, but started at login, before the dispatch.
                    # Any other that hides it may be the one writing.
                    started = _proc_started(entry)
                    older = since is not None and started is not None and started < since - 1
                    if not older and _proc_owner(entry) in (None, os.getuid()):
                        return None
                except OSError:
                    return None  # a process whose directory cannot be read may be the one writing
        return holders
    try:
        proc = subprocess.run([_system_tool("lsof", "/usr/sbin/lsof", "/usr/bin/lsof"), "-nP", "-a", "-d", "cwd", "-F", "pn"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, 1) or not proc.stdout.strip():
        return None
    holders, pid = set(), None
    for line in proc.stdout.splitlines():
        if line[:1] == "p" and line[1:].isdigit():
            pid = int(line[1:])
        elif line[:1] == "n" and pid and inside(line[1:]):
            holders.add(pid)
    return holders


def work_started(con, d: dict, ddir: Path) -> tuple[bool, str]:
    """Whether the failed worker did meaningful work, once its process tree is confirmed gone: a submitted
    revision, a commit past the dispatch's base, or a worktree that now differs from the one the launch left
    (any tracked change or non-ignored untracked file). Ambiguity counts as work: an unreadable snapshot, or
    a worktree that was launched on with no baseline recorded, blocks the fallback."""
    if con.execute("SELECT 1 FROM revisions WHERE dispatch_id=?", (d["id"],)).fetchone():
        return True, "a revision was submitted"
    if not d.get("worktree") or not (Path(d["worktree"]) / ".git").exists():
        return False, "the dispatch never got a worktree"
    wt = Path(d["worktree"])
    after = _worktree_snapshot(wt)
    if after is None:
        return True, "the worktree could not be snapshotted, so work cannot be ruled out"
    try:
        before = json.loads((ddir / "worktree-baseline.json").read_text())
    except (OSError, ValueError):
        started = [n for n in ("launch.json", "agent.identity", "supervisor.identity", "agent.pgid") if (ddir / n).exists()]
        if d.get("launcher") or d.get("pid") or started:
            return True, "the worktree has no launch baseline to compare against, so work cannot be ruled out"
        return False, "no agent was ever launched in this dispatch"
    if after["head"] != before["head"]:
        return True, f"the branch moved from {str(before['head'])[:8]} to {after['head'][:8]}"
    changed = sorted(p for p in {*after["files"], *before["files"]} if after["files"].get(p) != before["files"].get(p))
    if after["index"] != before.get("index", after["index"]):
        changed.insert(0, "the index")
    if changed:
        return True, "the worktree changed after launch: " + ", ".join(changed[:5]) + (" ..." if len(changed) > 5 else "")
    return False, "no revision, no commit and no worktree change since the launch"


def _recovery_blocked(con, run: dict, d: dict, trial: dict, status: str, reason: str, next_step: str, *,
                      exited: bool = False) -> dict:
    """Stop here: the worktree and the lease stay as they are, the trial is settled and the task blocks with
    a next step. Nothing is launched and no lease moves. A dispatch whose worker is confirmed gone is ended,
    so it does not stay a live session for the next dispatch to refuse on; one whose exit is not confirmed is
    left as it is. The task keeps every next step a refusal gave: the one in `reason`, and the failed launch's (#1781)."""
    reason = with_next(reason, (loads(trial.get("outcome"), None) or {}).get("next_step"))
    with db.transaction(con, run["id"], rules=storage_rules.TRIAL_EVENTS):
        task = state.get_task(con, run["id"], d["task_id"])
        if exited:
            _end_failed_dispatch(con, run, d["id"], "launch_failed")
        set_trial_status(con, trial, status, origin="recovery", detail=reason, outcome={"recovery": "blocked", "why": reason})
        if task and task["current_dispatch_id"] == d["id"] and task["status"] in ("running", "launching"):
            state.update_task(con, run["id"], task["id"], status="blocked", pause_reason=cut_reason(f"trial {trial['route']}: {reason}", 300))
            state.emit(con, run, "task.blocked", f"{d['task_id']} trial route {trial['route']} failed: {reason}; no fallback "
                       f"was started. {next_step}", task_id=d["task_id"], dispatch_id=d["id"])
    return {"recovery": "blocked", "reason": reason}


def _end_failed_dispatch(con, run: dict, dispatch_id: str, classification: str) -> None:
    """Record the end of a dispatch whose worker is confirmed gone and never reported one. Caller holds the tx."""
    ended = con.execute("UPDATE dispatches SET status=CASE WHEN status='cancelled' THEN status ELSE 'failed' END, "
                        "terminal_classification=COALESCE(terminal_classification, ?), ended_at=? "
                        "WHERE id=? AND ended_at IS NULL", (classification, now_iso(), dispatch_id)).rowcount
    if ended:
        d = state.get_dispatch(con, dispatch_id)
        state.emit(con, run, "dispatch.ended", f"{d.get('task_id') or d['role']} {d['role']} ended: {classification}",
                   audience="runtime", task_id=d.get("task_id"), dispatch_id=dispatch_id,
                   payload={"exit_code": None, "signal": None, "classification": classification})


def _recovery_fallback(con, run: dict, task: dict, d: dict, trial: dict) -> tuple[dict | None, str]:
    """The recorded fallback route, decided again from live evidence (quota, trust, permission, floors)."""
    recorded = (d.get("route") or {}).get("discovery") or {}
    route = trial["fallback_route"]
    if not recorded.get("fallback"):
        return None, f"the dispatch recorded no fallback payload for {route}"
    try:
        fresh = candidates.route_role(con, state.pinned_config(run), run, "executor", task_id=task["id"], exact=route,
                                      dispatch_kind="fix" if task.get("current_dispatch_id") else "fresh")
    except Refused as refused:  # e.g. policy-unreadable: the fallback cannot be shown to be permitted
        return None, with_next(f"the recorded fallback {route} cannot be confirmed ({refused.message})", refused.next_step)
    if fresh.get("status") != "selected" or fresh.get("selected") != route:
        why = "; ".join(f"{r['candidate']}: {r['reason']}" for r in (fresh.get("rejected") or [])[:2]) or fresh.get("status")
        return None, f"the recorded fallback {route} no longer qualifies ({why})"
    fresh["route_source"] = "router"
    return fresh, ""


def job_trial_recovery(con, run: dict, job: dict) -> dict:
    """A failure inside the recovery blocks the task with its reason: a dead worker and a trial left open
    would otherwise wait for nobody."""
    progress = {"exited": False}
    try:
        return _trial_recovery(con, run, job, progress)
    except db.StaleAttempt:
        raise
    except Exception as exc:
        return _recovery_crashed(con, run, job["payload"]["dispatch_id"], f"{type(exc).__name__}: {exc}",
                                 exited=progress["exited"], refused_next=getattr(exc, "next_step", None)) or _reraise(exc)


def _reraise(exc: BaseException):
    raise exc


def _recovery_crashed(con, run: dict, dispatch_id: str, err: str, *, exited: bool = False,
                      refused_next: str | None = None) -> dict | None:
    """The recovery failed (an exception in it, or its job failed for good): block the task and settle the
    trial, so neither waits for a recovery that is not coming. None when there is no open trial."""
    d = state.get_dispatch(con, dispatch_id)
    trial = open_trial(con, dispatch_id) if d else None
    if not trial:
        return None
    return _recovery_blocked(con, run, d, trial, "abandoned", with_next(f"the recovery itself failed ({err[:200]})", refused_next),
                             f"The worktree is preserved; office rerun {d['task_id']} --fresh, or office dispatch "
                             f"{d['task_id']} --reroute", exited=exited)


def trial_recovery_failed(con, run: dict, job: dict, err: str, refused_next: str | None = None) -> None:
    """A trial_recovery job that failed for good (killed twice, a version mismatch): the same block. Caller holds
    the transaction."""
    _recovery_crashed(con, run, job["payload"].get("dispatch_id"), err, refused_next=refused_next)


def _trial_recovery(con, run: dict, job: dict, progress: dict) -> dict:
    """The outbox job behind a trial's launch failure (#494). In order: end the failed worker's process
    tree and confirm it is gone; decide from the revisions, commits and a stable worktree snapshot whether
    work started; and only for a confirmed pre-work failure release the trial's lease, end its binding, mark
    `launch-failed` and dispatch the recorded fallback, after re-checking the gates a dispatch checks. Any
    other outcome blocks with a next step and leaves the worktree and lease alone."""
    d = state.get_dispatch(con, job["payload"]["dispatch_id"])
    trial = open_trial(con, d["id"]) if d else None
    if not trial:
        return {"skipped": "not an open trial"}
    task = state.get_task(con, run["id"], d["task_id"])
    if task is None or task["current_dispatch_id"] != d["id"] or task["status"] not in ("running", "launching"):
        with db.transaction(con, run["id"], rules=storage_rules.TRIAL_EVENTS):
            abandon_trial(con, d["id"], "the task no longer belongs to this dispatch")
        return {"skipped": "superseded"}
    tid = task["id"]
    rerun_hint = f"office rerun {tid} --fresh (after reading the worktree), or office dispatch {tid} --reroute"
    exited, detail = stop_worker_tree(run, state.get_dispatch(con, d["id"]))
    if not exited:
        return _recovery_blocked(con, run, d, trial, "abandoned", f"its worker process could not be confirmed gone ({detail})",
                                 f"Stop the process by hand and confirm it with ps, then {rerun_hint}. The worktree and "
                                 f"lease {d.get('lease_id')} are preserved")
    progress["exited"] = True
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    meaningful, evidence = work_started(con, state.get_dispatch(con, d["id"]), ddir)
    if meaningful:
        return _recovery_blocked(con, run, d, trial, "abandoned", f"work had started ({evidence})",
                                 f"The worktree {d.get('worktree')} is preserved; {rerun_hint}", exited=True)
    counted = routing.launch_counts(con)
    fallback, why = _recovery_fallback(con, run, task, d, trial)
    if fallback is None:
        return _recovery_blocked(con, run, d, trial, "launch-failed", why,
                                 f"The worker is gone and no work started; route it again: office dispatch {tid} --reroute",
                                 exited=True)
    from office import plans, queuecmd
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        run = state.get_run(con, run["id"])
        task = state.get_task(con, run["id"], tid)
        cur = state.get_dispatch(con, d["id"])
        try:
            if task["current_dispatch_id"] != d["id"] or task["status"] not in ("running", "launching") or not open_trial(con, d["id"]):
                raise Refused("state-changed", f"{tid} changed during the recovery")
            if state.is_terminal(run):
                raise Refused("run-terminal", f"run is {run['phase']}")
            plans.require_dispatchable(con, run)
            plans.require_scope_clear(con, run, tid)
            if full := routing.filled_since(con, fallback.get("candidate"), counted):
                raise Refused("route-full", full)
            held = queuecmd.paused_block(con, run["id"], tid)
            if held:
                raise Refused("scheduler-paused", f"{held['id']} is paused by the operator")
            fresh_lease = live_lease(con, run["id"], cur["lease_id"]) if cur.get("lease_id") else None
            if cur.get("lease_id") and not fresh_lease:
                raise Refused("lease-lost", f"{cur['lease_id']} is no longer this dispatch's live lease")
        except Refused as refused:
            reason = with_next(f"a gate no longer allows the fallback ({refused.message})", refused.next_step)
        else:
            reason = None
            now = now_iso()
            _end_failed_dispatch(con, run, d["id"], "launch_failed")
            if cur.get("lease_id"):
                con.execute("UPDATE leases SET released_at=?, revoke_reason='trial launch failed before any work' "
                            "WHERE id=? AND released_at IS NULL AND revoked_at IS NULL", (now, cur["lease_id"]))
                con.execute("INSERT INTO ownership_events(id, run_id, role, scope, prior_holder, new_holder, event, created_at) "
                            "VALUES(?,?,?,?,?,?,?,?)", (uuid.uuid4().hex, run["id"], "executor", tid, d["id"], None,
                                                        "release", now))
            if cur.get("session_id") and cur.get("harness"):
                con.execute("UPDATE session_bindings SET ended_at=? WHERE harness=? AND session_id=? AND run_id=? "
                            "AND ended_at IS NULL", (now, cur["harness"], cur["session_id"], run["id"]))
            set_trial_status(con, trial, "launch-failed", origin="recovery", detail=f"pre-work launch failure: {evidence}")
            _record_routing(con, run, fallback)
            note_route(con, run, task, fallback)
            new = request_launch(con, run, tid, role="executor", decision=fallback, base=cur.get("base_commit"))
            state.record_route_change(con, run, tid, trial["route"], fallback["selected"], kind="trial-fallback",
                                      actor="office", dispatch_id=new,
                                      reason=f"trial launch failed before any work ({job['payload'].get('why')})")
            set_trial_status(con, trial, "fell-back", origin="recovery", dispatch_id=new,
                             detail=f"dispatched known-working {fallback['selected']} as {new}",
                             outcome={"recovery": "fell-back", "fallback_dispatch": new})
            state.emit(con, run, "trial.fell_back", f"{tid} trial route {trial['route']} failed before any work; "
                       f"dispatched {fallback['selected']} as {new}", task_id=tid, dispatch_id=new)
    if reason:
        return _recovery_blocked(con, run, d, trial, "launch-failed", reason,
                                 f"The worker is gone and no work started; resolve that, then office dispatch {tid} --reroute",
                                 exited=True)
    if cur.get("launcher") == "herdr" and cur.get("pane_id"):
        with _pane_lock(run):
            _unreserve_pane(run, cur["pane_id"])
    return {"recovery": "fell-back", "fallback_dispatch": new}


def _may_end_on_question(d: dict) -> bool:
    return d.get("role") == "executor" and d.get("terminal_classification") == "success"


def _ended_on_question(run: dict, d: dict) -> dict | None:
    """The question a worker's final message ended on, saved where `office wait`
    finds it (question.json), or None."""
    from office import questions
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    from office import gates
    try:
        with open(gates.log_path(d, ddir), "rb") as fh:  # only the final message matters: read the tail
            fh.seek(0, os.SEEK_END)
            start = max(fh.tell() - 16384, 0)
            fh.seek(start)
            tail = fh.read().decode("utf-8", errors="replace")
        if start:
            tail = tail.split("\n", 1)[-1]  # the first line is cut mid-line
        q = questions.final_question(tail)
    except OSError:
        return None
    if q:
        atomic_write_json(ddir / "question.json", q)
    return q


def quota_reading(harness: str | None, model: str | None = None) -> dict:
    """The harness's quota probe (cached, so a failure path rarely pays for a live probe) read for `model`'s family;
    {} when the harness has no adapter or the probe raises."""
    adapter = adapters.load_all().get(harness or "")
    if not adapter:
        return {}
    try:
        return candidates.quota_for_candidate({"harness": harness, "adapter_id": adapter.get("id"), "model_id": model},
                                              candidates.probe_quota(adapter)) or {}
    except Exception:
        return {}


def _probe_wall(d: dict) -> tuple[str, datetime | None] | None:
    """(evidence, reset time) when the harness's quota probe reads OUT now for a dispatch whose session launched.
    The reset is the probe's parseable future reset_time, else None. A dispatch that never launched has no quota to
    be out of, and none is probed for it."""
    if not d.get("harness") or not d.get("launched_at"):
        return None
    reading = quota_reading(d["harness"], d.get("invocation_model_id") or d.get("model"))
    if not cooldowns.quota_out(reading):
        return None
    reset = cooldowns.parse_reset(reading.get("reset_time"))
    return (f"probe OUT, resets {reset:%Y-%m-%dT%H:%MZ}" if reset else "probe OUT"), reset


def _wall_reset(d: dict) -> datetime | None:
    """The probe's reset time for a quota wall's cooldown expiry, only while the probe reads OUT."""
    probed = _probe_wall(d)
    return probed[1] if probed else None


def _quota_wall(run: dict, d: dict, *, silent: bool = False, tail: str = "") -> str | None:
    """The evidence that a dispatch ended on a quota/rate-limit wall: the harness's own wall line, else the
    quota probe reading OUT (#1606). Only the last few log lines count: the harness prints the wall last, while the
    worker's narration above it may mention quotas for any reason. A failed exit counts, and so does `silent`: a
    reviewer that ended with no reply or never acknowledged its brief (a canary failure), whose `tail` is its saved
    pane text."""
    if not silent and d.get("terminal_classification") in (None, "success"):
        return None
    from office import gates
    text = gates._log_text(d, paths.run_dir(run["id"]) / "dispatches" / d["id"])
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("[office]")][-5:]
    lines += [ln.strip() for ln in tail.splitlines() if ln.strip()][-gates.PANE_WALL_LINES:]
    for line in lines[::-1]:
        if gates._quota_signature(line):
            return line[:200]
    # The adapter's own quota/account signatures (Hermes exits 2 for every failed turn, so its text decides).
    sig = adapters.classify_failure(adapters.load_all().get(d.get("adapter_id") or ""), "\n".join(lines))
    if sig and sig.get("attribution") == "quota/account":
        return next((ln[:200] for ln in lines[::-1] if str(sig["pattern"]).lower() in ln.lower()), str(sig["pattern"]))
    probed = _probe_wall(d)
    return probed[0] if probed else None


def silent_quota_wall(run: dict, d: dict, *, tail: str = "") -> tuple[str, datetime | None] | None:
    """(evidence, reset time) when a reviewer that failed silently did so on a quota wall (#1606), else None."""
    wall = _quota_wall(run, d, silent=True, tail=tail)
    return (wall, _wall_reset(d)) if wall else None


def release_recovered_cooldowns(con, now: datetime | None = None) -> list[str]:
    """Release the until-reset cooldowns whose harness no longer reads OUT on a fresh probe (an account switch or an
    early reset): routing then sees the route again. A probe that cannot read keeps the cooldown. Returns the keys."""
    now = now or datetime.now(timezone.utc)
    recovered = []
    for key in cooldowns.until_reset_routes(con, now):
        harness, _, model = key.partition("/")
        reading = quota_reading(harness, model if model != "*" else None)
        percent = reading.get("tightest_remaining_percent")
        if reading.get("status") == "ok" and isinstance(percent, (int, float)) and percent > 0:
            recovered.append(key)
    if recovered:
        with db.transaction(con, rules=(storage_rules.ROUTE_COOLDOWNS,)):
            cooldowns.release(con, recovered)
    return recovered


def _cooldown_key(route: str, harness: str | None = None,
                  invocation_model_id: str | None = None) -> str:
    from office.routing import cooldown_key
    route_harness, _, model_effort = route.partition("/")
    model = model_effort.rsplit("@", 1)[0] if model_effort else ""
    # Dispatch rows retain the concrete invocation identity; legacy/direct callers
    # fall back to the route identity with its effort suffix removed.
    return cooldown_key(harness or route_harness.split("@", 1)[0], invocation_model_id or model)


def _clear_route_cooldown(con, route: str, harness: str | None = None,
                          invocation_model_id: str | None = None) -> None:
    con.execute("DELETE FROM route_cooldowns WHERE route=?",
                (_cooldown_key(route, harness, invocation_model_id),))


_AI_CREDITS_WALL = re.compile(r"AI credits balance is too low", re.I)


def _ai_credits_wall(run: dict, d: dict) -> bool:
    """agy printed its account-wide AI-credits wall in the last log lines (not narration above them)."""
    from office import gates
    text = gates._log_text(d, paths.run_dir(run["id"]) / "dispatches" / d["id"])
    return any(_AI_CREDITS_WALL.search(ln) and not ln.startswith("[office]")
               for ln in [ln.strip() for ln in text.splitlines() if ln.strip()][-5:])


def _record_route_cooldown(con, run: dict, d: dict, *, now: datetime | None = None,
                           reset: datetime | None = None) -> datetime | None:
    """Persist a quota wall for this invocation across efforts, runs and processes. An agy AI-credits wall
    also cools the whole harness; returns that expiry, else None. `reset` is the quota probe's future reset time
    while it reads OUT: the cooldown then lasts until it (released early by a re-probe that no longer reads OUT)."""
    now = now or datetime.now(timezone.utc)
    # A short cooldown, never the provider's whole usage window: the next dispatch after it tries the route again, and a
    # repeat hit cools it once more. An account switch can restore headroom long before the window resets. Only a probe
    # that reads OUT with a known reset benches the route until it: a retry before then fails the same way.
    cfg = state.pinned_config(run)
    until_reset = bool(reset and reset > now)
    expires = cooldowns.expiry(cfg, reset, now).astimezone(timezone.utc)
    cooldowns.bench(con, _cooldown_key(d.get("triple") or "", d.get("harness"), d.get("invocation_model_id")),
                    expires, now, until_reset=until_reset)
    if not (d.get("harness") == "agy" and _ai_credits_wall(run, d)):
        return None
    # The AI-credits wall is account-wide: it has no model reset time, so the whole harness cools for the short ttl.
    short = (now + cooldowns.ttl(cfg)).astimezone(timezone.utc)
    cooldowns.bench(con, routing.harness_demotion_key("agy"), short, now)
    return short


def job_notify_worker(con, run: dict, job: dict) -> dict:
    """Best-effort native nudge to a live Herdr-hosted worker. Delivery truth
    stays in runs.db and rides on the worker's next office command."""
    from office import gates
    payload = job["payload"]
    d = state.get_dispatch(con, payload["dispatch_id"])
    unblock = bool(payload.get("unblock"))
    if not d or d.get("launcher") != "herdr" or not d.get("pane_id") or d["status"] != "running" \
            or (unblock and not gates._agent_alive(herdr_agent_name(d["id"]))):
        if unblock and d:
            _amendment_undelivered(con, run, payload, d)
        return {"sent": False}
    text = payload.get("text", "office status has an update for you.")
    try:
        with fenced_pane(run, d) as pane:
            landed = submit_prompt(pane, text, pane=pane)
    except PaneMismatch as exc:
        with db.transaction(con, run["id"]):
            state.emit(con, run, "prompt", f"{d.get('task_id') or d['id']} {d['id']}: native nudge refused, pane "
                       f"{d['pane_id']} is not this dispatch's: {exc}", audience="runtime",
                       task_id=d.get("task_id"), dispatch_id=d["id"])
        if unblock:
            _amendment_undelivered(con, run, payload, d)
        return {"sent": False, "refused": str(exc)}
    if unblock:
        if landed == "landed":
            from office import submit
            with db.transaction(con, run["id"]):
                task = state.get_task(con, run["id"], payload["task_id"])
                # Still this dispatch's own block (a revoke or newer owner since keeps its blocker).
                current = con.execute("SELECT amendment_id FROM deliveries WHERE run_id=? AND task_id=? AND dispatch_id=? "
                                      "AND status IN ('queued','delivered') ORDER BY target_version DESC LIMIT 1",
                                      (run["id"], payload["task_id"], d["id"])).fetchone()
                # Only the current amendment for the current block lifts it; a stale notice leaves it.
                fresh = bool(current and current["amendment_id"] == payload.get("amendment_id")
                             and submit.block_id(con, d["id"]) == payload.get("block_id"))
                if task and fresh and task["current_dispatch_id"] == d["id"] and submit.unblock_self(con, run, task):
                    state.emit(con, run, "task.unblocked", f"{task['id']} unblocked: {payload.get('amendment_id')} "
                               "delivered to the live worker, which resubmits", audience="runtime", task_id=task["id"],
                               dispatch_id=d["id"])
        else:
            _amendment_undelivered(con, run, payload, d)
    return {"sent": True, "landed": landed}


def _amendment_undelivered(con, run: dict, payload: dict, d: dict) -> None:
    """The amendment could not be confirmed delivered to a live agent: the blocker
    stays, and the orchestrator is told what to do instead."""
    from office import db
    from office import submit
    tid = payload["task_id"]
    with db.transaction(con, run["id"]):
        task = state.get_task(con, run["id"], tid)
        current = con.execute("SELECT amendment_id FROM deliveries WHERE run_id=? AND task_id=? AND dispatch_id=? "
                              "AND status IN ('queued','delivered') ORDER BY target_version DESC LIMIT 1",
                              (run["id"], tid, d["id"])).fetchone()
        # Only while this dispatch still owns the task, blocked by this block, with this delivery
        # current: otherwise the notice is stale and "revoke" would hit the current owner.
        if not (task and task["current_dispatch_id"] == d["id"] and submit.self_blocked(task)
                and submit.block_id(con, d["id"]) == payload.get("block_id")
                and current and current["amendment_id"] == payload.get("amendment_id")):
            return
        from office import raising
        covered = [r for r in raising.open_raises(con, run, dispatch_id=d["id"]) if raising.scope_covers(con, r)]
        how = (f'office answer {tid} -- "{payload.get("amendment_id")} added the requested paths to your scope" '
               "delivers it and resumes the worker, or office revoke "
               if covered else "office revoke ")
        state.emit(con, run, "task.amend_undelivered", f"{tid} {payload.get('amendment_id')} not confirmed delivered "
                   f"to {d['id']}; its blocker stays: {how}{tid}, then office rerun {tid} --resume|--fresh",
                   task_id=tid, dispatch_id=d["id"])


def _launch_or_block(con, run: dict, task_id: str, **kw) -> str | None:
    """An internal relaunch (auto-relaunch, stacked start): a refusal blocks the task with
    its reason instead of rolling back the transition that asked for it."""
    try:
        return request_launch(con, run, task_id, **kw)
    except Refused as err:
        state.update_task(con, run["id"], task_id, status="blocked", pause_reason=f"relaunch refused: {err.message}")
        state.emit(con, run, "task.blocked", f"{task_id} not relaunched: {err.message}; {err.next_step or ''}".strip(),
                   task_id=task_id)
        return None


def stack_released(con, run: dict, holder_id: str, *, rows: state.TaskRows | None = None) -> str | None:
    """Why a task stacked after `holder_id` may start now (a phrase), or None. The holder was
    accepted, or it submitted and no session of it is live: in a convergence RECHECK a submitted
    task can wait on its lane for a long time, and its ended session edits nothing (#398)."""
    holder = state.read_task(con, run["id"], holder_id, rows) or {}
    if holder.get("status") == "accepted":
        return "is already accepted"
    if (holder.get("current_revision_id") and holder.get("status") not in ("running", "launching")
            and _live_session(con, run["id"], holder_id) is None):
        return f"submitted {holder['current_revision_id']} and has no live session"
    return None


def _live_session(con, run_id: str, task_id: str) -> str | None:
    from office import gates
    return gates.live_task_session(con, run_id, task_id)


def start_stacked(con, run: dict, holder_task: str) -> list[str]:
    """Revisit eligible queued stacks whenever a holder's lease is released.

    Also retry stacks whose original holder released earlier, but whose own
    scopes were still held by an unrelated active dispatch (#539). A stacked
    task whose scope remains live stays queued. Caller holds tx."""
    started = []
    if not stack_released(con, run, holder_task):
        return started
    # A queued task may still be stacked behind an older, already-accepted
    # holder: when a different task's lease clears, retry all eligible stacks
    # instead of only those whose original holder just ended (#539).
    for t in state.tasks(con, run["id"]):
        after = t.get("stack_after")
        if t["status"] == "queued" and after and stack_released(con, run, after):
            if scope_holder(con, run, t):
                continue
            graph = {x["id"]: x["depends"] for x in state.tasks(con, run["id"])}
            parts: list = []
            try:
                base = _base_for(con, run, t, graph, after, parents=parts)
            except Refused as err:
                # Acceptance must not raise out of its own transition: pause the dependent with the reason.
                state.update_task(con, run["id"], t["id"], status="paused", pause_reason=err.message)
                state.emit(con, run, "task.paused", f"PAUSED {t['id']}: {err.message}; {err.next_step or ''}".strip(),
                           task_id=t["id"], payload={"reason": err.message})
                continue
            if _launch_or_block(con, run, t["id"], role="executor", base=base, extra={"base_parents": parts}):
                started.append(t["id"])
    return started
