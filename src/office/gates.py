"""Gate engine: revision-bound verdicts, selective invalidation, bounded
convergence, and the single acceptance evaluator.

Two review contracts (office.contract), chosen by the run's pin:

v3.1 — verdicts PASS | CHANGES_REQUIRED | PLAN_DEFECT | BRIEF_DEFECT |
UNAVAILABLE. Every task revision gets checks, an independent code review and,
when applicable, a visual review. Acceptance requires every required gate to
PASS on the task's current revision, the worker's applied version to be
current, and no open plan defect on the task's scope.

convergence-v1 (#337) — a task revision gets only its deterministic checks;
the executor's four-lens self-review is enforced by preflight. Independent
code and visual review happen once per ownership/composition lane on the
composed result (office.convergence). A checks gate records APPROVED (all
pass) or RECHECK (a failure) with review status COMPLETED; a check that cannot
run is UNAVAILABLE status with no verdict. Nothing unavailable, malformed,
stale, or missing is ever treated as approved.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from office import (
    briefs, candidates, contract, db, jobs, paths, planfile, portable, review_parse, routing, state, storage_rules, verification_coverage, version, worktree_setup,
)
from office.result import Result
from office.state import Refused, Usage
from office.util import atomic_write_json, cut_reason, dumps, now_iso, pid_alive, sha256_bytes, sha256_obj

TASK_GATES = ("checks", "code_review", "visual")
ATTEMPT_FILE = "review-attempt.json"  # what a launched reviewer dispatch leaves for the job that settles it
SETTLE_KEY = "review_settle"  # the job payload key naming the launched dispatch a re-entered review job settles
# #1516 startup canary: every reviewer brief asks the reviewer to write its per-dispatch nonce to CANARY_ACK first.
CANARY_RECORD = "canary.json"  # the nonce and launch time Office keeps in the dispatch dir
CANARY_ACK = "ack.txt"  # where the reviewer writes the nonce
CANARY_FAILED = "canary-failed.txt"  # why the canary failed, for the settle that follows
CANARY_TAIL = "canary-tail.txt"  # the last pane/log lines of a reviewer that failed its canary, saved before its pane closes
CANARY_TAIL_LINES, CANARY_TAIL_BYTES = 40, 8192
FULL_BRIEF_FILE = "brief-full.md"  # the full brief, beside the short one a resumed reviewer is given (#1719)
MAX_DIFF_CHARS = 120_000


def cap_diff(diff: str) -> str:
    """Cap a review diff and say so, so the reviewer knows to read the checkout."""
    if len(diff) > MAX_DIFF_CHARS:
        return diff[:MAX_DIFF_CHARS] + "\n[diff truncated; inspect the checkout for the rest]"
    return diff


# ------------------------------------------------------------------ planning

def acknowledged_no_change(con, rev_id: str | None) -> bool:
    """#1138: the revision was submitted with `--no-change` (its receipt records the reason). Checks alone never
    accept it: an independent code review of it must PASS first."""
    row = con.execute("SELECT self_review_json FROM revisions WHERE id=?", (rev_id,)).fetchone() if rev_id else None
    try:
        return bool(row and row["self_review_json"] and json.loads(row["self_review_json"]).get("no_change"))
    except (ValueError, AttributeError):
        return False


def plan_for_revision(con, run: dict, task: dict, rev_id: str, changed: list[str], d: dict) -> dict:
    """Create gate rows for a new revision and queue the first step. Caller holds tx."""
    no_change = acknowledged_no_change(con, rev_id)
    if contract.is_convergence(run):
        return _plan_for_revision_convergence(con, run, task, rev_id, no_change)
    from office import visual
    g = run.get("gates") or {}
    rows, summary = {}, []
    if task["checks"]:
        rows["checks"] = _new_gate(con, run, task, rev_id, "checks", f"checks:{rev_id}", "queued")
        summary.append("checks running")
    if g.get("code_review") or no_change:
        rows["code_review"] = _new_gate(con, run, task, rev_id, "code_review", f"code:{rev_id}",
                                        "waiting" if "checks" in rows else "queued")
        summary.append("code-review queued")
    applicability = visual.applicability(con, run, task, changed)
    if applicability["status"] in ("required", "probe"):
        key = visual.input_key(con, run, task, rev_id, applicability)
        reuse = _reusable(con, run, task, "visual", key)
        if reuse:
            gid = _new_gate(con, run, task, rev_id, "visual", key, "done", verdict="PASS", reused_from=reuse["id"],
                            evidence_status=reuse["evidence_status"])
            rows["visual"] = gid
            summary.append("visual evidence reused (no presentation change)")
        else:
            rows["visual"] = _new_gate(con, run, task, rev_id, "visual", key, "waiting" if "checks" in rows else "queued")
            summary.append("visual-review queued")
    if "checks" in rows:
        state.enqueue(con, run, "run_checks", {"gate_id": rows["checks"], "task_id": task["id"], "revision_id": rev_id},
                      dedup_key=f"checks:{rows['checks']}", max_attempts=2)
    else:
        start_waiting(con, run, task["id"], rev_id)
    if not rows:
        summary.append("no gates configured")
        # No gate will ever finish to trigger acceptance, so evaluate it now;
        # the evaluator accepts only when policy explicitly requires no gate.
        if evaluate_acceptance(con, run, task["id"]):
            summary.append("accepted (no gate required by policy)")
    return {"gates": rows, "summary": summary}


def _plan_for_revision_convergence(con, run: dict, task: dict, rev_id: str, no_change: bool = False) -> dict:
    """#337: a task revision gets its deterministic checks only. Independent code
    and visual review run once per lane on the composed result. An acknowledged
    no-change revision (#1138) also gets its own code review: it has no diff for
    the lane review to find, so checks alone must not accept it."""
    rows, summary = {}, []
    if no_change:
        rows["code_review"] = _new_gate(con, run, task, rev_id, "code_review", f"code:{rev_id}",
                                        "waiting" if task["checks"] else "queued")
        summary.append("no change acknowledged: code-review queued")
    if task["checks"]:
        rows["checks"] = _new_gate(con, run, task, rev_id, "checks", f"checks:{rev_id}", "queued")
        state.enqueue(con, run, "run_checks", {"gate_id": rows["checks"], "task_id": task["id"], "revision_id": rev_id},
                      dedup_key=f"checks:{rows['checks']}", max_attempts=2)
        summary.append("checks running; lane convergence review follows")
    else:
        summary.append("no checks declared; lane convergence review follows")
        if no_change:
            start_waiting(con, run, task["id"], rev_id)
        if evaluate_acceptance(con, run, task["id"]):
            summary.append("task verified (lane convergence pending)")
    return {"gates": rows, "summary": summary}


def _new_gate(con, run, task, rev_id, kind, key, status, *, verdict=None, reused_from=None, evidence_status=None,
              escalated=0, round_no=None) -> str:
    gid = "G" + uuid.uuid4().hex[:8]
    if round_no is None:
        round_no = current_round(con, run["id"], task["id"], kind)
    con.execute("INSERT INTO gates(id, run_id, subject, task_id, revision_id, plan_version, kind, input_key, status, verdict, "
                "evidence_status, round, escalated, reused_from, created_at, finished_at, contract) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (gid, run["id"], "task", task["id"], rev_id, run["plan_version"], kind, key, status, verdict, evidence_status,
                 round_no, escalated, reused_from, now_iso(), now_iso() if status == "done" else None, contract.of(run)))
    return gid


def _reusable(con, run, task, kind, key):
    row = con.execute("SELECT * FROM gates WHERE run_id=? AND task_id=? AND kind=? AND input_key=? AND verdict='PASS' "
                      "AND status IN ('done','stale') ORDER BY created_at DESC LIMIT 1", (run["id"], task["id"], kind, key)).fetchone()
    return dict(row) if row else None


def current_round(con, run_id: str, task_id: str, kind: str) -> int:
    rows = con.execute("SELECT DISTINCT revision_id FROM gates WHERE run_id=? AND task_id=? AND kind=? AND "
                       "verdict IN ('CHANGES_REQUIRED','RECHECK') AND escalated=0", (run_id, task_id, kind)).fetchall()
    return len(rows) + 1


def start_waiting(con, run: dict, task_id: str, rev_id: str) -> list[str]:
    """After deterministic checks pass, dispatch code and visual review together
    on the same fixed revision (Q6)."""
    started = []
    for g in con.execute("SELECT * FROM gates WHERE run_id=? AND task_id=? AND revision_id=? AND status IN ('waiting','queued') "
                         "AND kind IN ('code_review','visual')", (run["id"], task_id, rev_id)).fetchall():
        g = dict(g)
        con.execute("UPDATE gates SET status='queued' WHERE id=?", (g["id"],))
        if g["kind"] == "code_review":
            state.enqueue(con, run, "review", {"gate_id": g["id"], "task_id": task_id}, dedup_key=f"review:{g['id']}",
                          max_attempts=2)
        else:
            state.enqueue(con, run, "visual_capture", {"gate_id": g["id"], "task_id": task_id},
                          dedup_key=f"capture:{g['id']}", max_attempts=2)
        started.append(g["kind"])
    return started


def review_unavailable(gate: dict) -> bool:
    """A finished review that returned no verdict: no reviewer could answer (UNAVAILABLE), the one that
    answered left no readable reply (ATTENTION, v3.1; INVALID_RESULT, convergence-v1), or every route hit a
    quota or auth wall. None of these is a verdict, and none spends a substantive round."""
    return gate["verdict"] in ("UNAVAILABLE", "REVOKED", "ATTENTION") \
        or gate.get("review_status") in (*contract.NO_ANSWER, contract.INVALID_RESULT)


def unavailable_review_block(con, run: dict, task: dict) -> dict | None:
    """The unavailable or invalid code-review gate that alone blocks the task's current
    (submitted) revision, or None when the task is blocked for another reason."""
    rev_id = task.get("current_revision_id")
    if task["status"] != "blocked" or not rev_id:
        return None
    latest = {g["kind"]: g for g in required_gates(con, run, task, rev_id)}
    code = latest.get("code_review")
    if not code or code["status"] != "done" or not review_unavailable(code):
        return None
    if any(g["status"] == "done" and g["verdict"] != "PASS" for k, g in latest.items() if k != "code_review"):
        return None  # another gate failed too; a re-review alone would not unblock it
    return code


def review_pin(review_as: str | None, cli: str | None = None, external: bool = False, *,
               quote: str | None = None) -> dict | None:
    """The pin of a reviewer route (`--review-as` / `office review --as`), or None. It is the user's (`by: user`) only
    when the command carried their `--quote`; otherwise the orchestrator chose it."""
    return {"as": review_as, "cli": cli, "external": bool(external), "by": "user" if (quote or "").strip() else "orchestrator"} \
        if review_as else None


def store_review_pin(con, run: dict, scope_id: str, tids: list[str], pin: dict, *, role: str = "code_reviewer") -> None:
    """Store `pin` as the reviewer pin of each task in `tids` (a task, or the tasks of lane `scope_id`) and record a
    `route.changed` (kind repin) event by the pin's actor, as a plan re-pin does. Caller holds the tx."""
    before = next((t["review_override"].get("as") for t in (state.get_task(con, run["id"], tid) for tid in tids)
                   if t and t.get("review_override")), None)
    for tid in tids:
        state.update_task(con, run["id"], tid, review_override=pin)
    state.record_route_change(con, run, scope_id, before, pin["as"], kind="repin", actor=pin.get("by") or "orchestrator",
                              stage=role, reason=f"the {role} was re-pinned on {', '.join(tids)} (--review-as / --as)",
                              extra={"notice": "review"})


def uncovered_pin_tasks(con, run: dict, tids: list[str], pin: dict) -> list[str]:
    """The tasks of `tids` the pinned reviewer route does not cover: the lane reviewer reads the first pin among them."""
    return [tid for tid in tids if ((state.get_task(con, run["id"], tid) or {}).get("review_override") or {}).get("as")
            != pin["as"]]


def pin_notices(con, run: dict, tids: list[str], pin: dict, roles: list[str]) -> list[str]:
    """What a stored reviewer pin does not do: it is dropped for a role its route cannot serve, or it covers only some
    tasks of a lane (the lane reviewer still reads it). One line each, naming the tasks left uncovered."""
    lines = []
    for role in roles:
        try:
            candidates.declared_decision(pin["as"], flag="--review-as", role=role, config=state.pinned_config(run),
                                         run_id=run["id"])
        except Refused as exc:
            lines.append(f"pinned reviewer {pin['as']} is dropped for the {role} (its route cannot serve that role: "
                         f"{exc}); that review routes normally")
    uncovered = uncovered_pin_tasks(con, run, tids, pin) if len(tids) > 1 else []
    if uncovered:
        lines.append(f"pinned reviewer {pin['as']} covers only some tasks of this lane; no pin on "
                     f"{', '.join(uncovered)} (office review <lane> --as {pin['as']} pins them all)")
    return lines


def set_integration_pin(con, run: dict, pin: dict | None) -> None:
    """Store (or clear, with None) the user's pin of the integration reviewer, where `reviewer_pin` reads it. Caller
    holds the tx."""
    landing = dict((state.get_run(con, run["id"]) or run).get("landing") or {})
    integ = dict(landing.get("integration") or {})
    integ["review_override"] = pin
    landing["integration"] = integ
    state.update_run(con, run["id"], landing=landing)


def stored_review_pin(con, run: dict, role: str, gate: dict | None = None) -> dict | None:
    """The pin stored for this review, before the role check `reviewer_pin` applies."""
    if role == "plan_reviewer":
        return (run.get("plan_review") or {}).get("review_override")
    tids = _gate_task_ids(con, run, gate)
    pin = next((t["review_override"] for t in (state.get_task(con, run["id"], tid) for tid in tids)
                if t and t.get("review_override")), None)
    if not tids and role == "integration_reviewer":
        # The composed integration names no task or scope: its pin is the one on the run's integration record.
        pin = ((run.get("landing") or {}).get("integration") or {}).get("review_override")
    return pin


def gate_task_sizes(con, run: dict, gate: dict | None, role: str | None = None) -> dict[str, str]:
    """The size of each task a review gate covers (#1363): its task, its lane's tasks, or, for the integration
    reviewer whose gate names neither, every live task of the run. A plan review covers no task: {}."""
    tids = _gate_task_ids(con, run, gate)
    if not tids and role == "integration_reviewer":
        from office.dispatch import PLANNER_TASK
        tids = [r[0] for r in con.execute("SELECT id FROM tasks WHERE run_id=? AND status != 'cancelled' AND id != ?",
                                          (run["id"], PLANNER_TASK))]
    return {tid: state.task_size(state.get_task(con, run["id"], tid)) for tid in tids}


def _gate_task_ids(con, run: dict, gate: dict | None) -> list[str]:
    """The tasks a task-scoped or lane review gate covers."""
    tids = [gate["task_id"]] if gate and gate.get("task_id") else []
    if not tids and gate and gate.get("scope"):
        from office import convergence
        tids = list((convergence.find_scope(con, run, gate["scope"]) or {}).get("tasks") or [])
    return tids


def reviewer_pin(con, run: dict, role: str, gate: dict | None = None) -> dict | None:
    """The one place a user's reviewer pin is read, for any role (code, convergence, visual, integration, plan).

    A task-scoped review (the gate names a task, or a lane whose tasks are listed in its scope) reads the first
    `review_override` on those tasks; the plan reviewer has no task and reads the run's plan-review record, and the
    integration reviewer, whose gate names neither a task nor a scope, reads the run's integration record
    (`set_integration_pin` stores it). Pins already
    stored on a running run keep working. A pin whose route lacks what `role` requires (a code reviewer's route
    cannot judge screenshots, say) does not apply to that role: it returns None and the role routes normally."""
    run = state.get_run(con, run["id"]) or run
    pin = stored_review_pin(con, run, role, gate)
    if not pin:
        return None
    try:
        candidates.declared_decision(pin["as"], flag="--review-as", role=role, config=state.pinned_config(run),
                                     run_id=run["id"])
    except Refused:
        return None
    return pin


def review_pin_inert(run: dict) -> str | None:
    """Why a user's code-reviewer pin has no effect on this run, or None (#727): its gear runs no code review,
    so a pinned route never reviews (a convergence lane that changes a security-sensitive path still gets one)."""
    if (run.get("gates") or {}).get("code_review"):
        return None
    lane = " (a lane that changes a security-sensitive path still gets one convergence review)" \
        if contract.is_convergence(run) else ""
    return f"gear {run.get('gear') or 'unknown'} runs no code review, so the pinned reviewer never runs{lane}"


def tried_reviewer_routes(con, where: str, params: tuple) -> list[str]:
    """Every route a reviewer dispatch already ran on the gates `where` selects (columns of `g`), so
    the next review of the same revision starts on another route. A dispatch the orchestrator revoked is no
    failure of its route (#1007): that route stays eligible."""
    # Drive from the selected gates and probe only their run's events (events_run is keyed by run_id): the probe
    # used to scan the whole events table once per dispatch of every run, a multi-minute read on a large runs.db.
    return [r[0] for r in con.execute(
        "SELECT d.triple FROM gates g JOIN dispatches d ON d.gate_id=g.id "
        f"WHERE d.triple IS NOT NULL AND COALESCE(d.terminal_classification,'')!='revoked' AND {where} "
        "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.run_id=g.run_id AND e.dispatch_id=d.id "
        "AND e.kind='dispatch.revoked') "
        "GROUP BY d.triple ORDER BY MIN(d.started_at) NULLS FIRST, MIN(d.rowid)", params)]


def review_rerun_exclusions(con, run: dict, task: dict, code: dict, *, pin: dict | None = None) -> list[str]:
    """The routes a review-only re-run of the task's blocked revision starts away from: every route that revision's
    earlier code reviews already ran on, unless a reviewer is pinned. A read of the dispatch history that does not
    need the write lock: `office review` computes it before it opens its transaction."""
    if pin or task.get("review_override"):
        return []
    return tried_reviewer_routes(con, "g.run_id=? AND g.task_id=? AND g.revision_id=? AND g.kind='code_review'",
                                 (run["id"], task["id"], code["revision_id"]))


def rerun_unavailable_review(con, run: dict, task: dict, *, pin: dict | None = None, next_route: bool = False,
                             tried: list[str] | None = None) -> str | None:
    """Queue a fresh code review of the task's current revision when that
    revision is blocked only because its code review returned no verdict
    (UNAVAILABLE or ATTENTION). The submission is kept, no executor is
    launched and no round is spent. `pin` re-pins the reviewer (only the
    explicit review-only commands pass it); `next_route` starts on a route
    this revision's earlier attempts did not use, unless a reviewer is pinned; `tried` is that route list when the
    caller already read it (`review_rerun_exclusions`), outside its transaction.
    Returns the new gate id, or None when that is not the block. Caller holds the tx."""
    code = unavailable_review_block(con, run, task)
    if code is None:
        return None
    rev_id = code["revision_id"]
    if pin:
        store_review_pin(con, run, task["id"], [task["id"]], pin)
    payload = {"task_id": task["id"]}
    if next_route:
        tried = review_rerun_exclusions(con, run, task, code, pin=pin) if tried is None else tried
        if tried and not (pin or task.get("review_override")):
            payload["exclude_routes"] = tried
    gid = _new_gate(con, run, task, rev_id, "code_review", f"{code['input_key']}:rerun:{uuid.uuid4().hex[:6]}",
                    "queued", round_no=code["round"], escalated=code["escalated"])
    state.enqueue(con, run, "review", {"gate_id": gid, **payload}, dedup_key=f"review:{gid}", max_attempts=2)
    state.update_task(con, run["id"], task["id"], status="submitted", pause_reason=None)
    was = code["verdict"] or code.get("review_status")
    state.emit(con, run, "gate.rerun", f"{task['id']} code review re-run on {rev_id} (was {was})", task_id=task["id"])
    return gid


def orchestrator_task_review(con, run: dict, tid: str, report: Path) -> Result:
    """The orchestrator reviews a v3.1 task revision itself once no reviewer answered it (#326):
    recorded as a degraded, non-independent review with who, route and revision, never as a waiver.
    The session that produced the revision cannot review it."""
    from office import convergence
    if os.environ.get("OFFICE_DISPATCH_ID") or os.environ.get("OFFICE_ROLE"):
        raise Refused("worker-cannot-review", "a producer or worker may not review; the fallback is the orchestrator's")
    if state.is_terminal(run):
        raise Refused("run-terminal", f"{run['id'][:8]} is {run['phase']}; nothing to review")
    if contract.is_convergence(run):
        raise Usage("bad-review-target", f"{tid} has no task code review under {contract.CONVERGENCE}: its lane "
                          "is reviewed", next_step=f"office review L-{tid}:convergence --report <file>")
    if not report.is_file():
        raise Usage("no-report", f"no review file at {report}")
    parsed = review_parse.parse(_last_block(report.read_text(encoding="utf-8", errors="replace")), contract=contract.of(run))
    if not parsed.valid or not parsed.verdict:
        raise Refused("report-invalid", "the report is not a valid review: " + "; ".join(parsed.errors[:3] or ["no verdict"]),
                            next_step="rewrite it in the review format, then retry")
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        run = state.get_run(con, run["id"])
        if state.is_terminal(run):
            raise Refused("run-terminal", f"{run['id'][:8]} is {run['phase']}; nothing to review")
        task = state.get_task(con, run["id"], tid)
        code = unavailable_review_block(con, run, task) if task else None
        if code is None:
            raise Refused("fallback-not-allowed", f"{tid}: the orchestrator reviews only a task blocked solely on a code "
                                "review no reviewer answered", scope=tid, next_step="office status")
        rev_id = code["revision_id"]
        me = convergence.orchestrator_session()
        if {k["id"] for k in me["keys"] if k["harness"] not in ("herdr", "proc")} \
                & convergence.producer_sessions(con, run, {"tasks": [tid]})[0]:
            raise Refused("self-review-prohibited", f"{tid}: this session produced {rev_id}, so it cannot review it",
                                scope=tid, next_step=f"office review {tid} --as <harness>/<model>[@effort] (another reviewer), "
                                                     "or a different orchestrator session may review it")
        who = me["primary"] or "orchestrator (session not identified)"
        route = "orchestrator (degraded, non-independent)"
        gid = _new_gate(con, run, task, rev_id, "code_review", f"{code['input_key']}:orchestrator:{uuid.uuid4().hex[:6]}",
                        "queued", round_no=code["round"], escalated=code["escalated"])
        con.execute("UPDATE gates SET independence=? WHERE id=?", (contract.DEGRADED, gid))
        state.record_evidence(con, run["id"], "review_output", report, task_id=tid, revision_id=rev_id, gate_id=gid,
                              meta={"route": "orchestrator", "independence": contract.DEGRADED, "by": who,
                                    "revision": rev_id, "replaces_gate": code["id"]})
        state.update_task(con, run["id"], tid, status="submitted", pause_reason=None)
        ingest_task_gate(con, run, gid, {"verdict": parsed.verdict, "parsed": parsed, "route": route,
                                         "summary": f"{parsed.verdict} by {who}: degraded, non-independent orchestrator review "
                                                    f"of {rev_id} after no reviewer answered"})
        state.emit(con, run, "review.degraded_fallback", f"{tid} code review of {rev_id} by {who} ({route}): {parsed.verdict}",
                   task_id=tid)
    jobs.kick(con, run["id"])
    return Result(lines=[f"{tid} code review {parsed.verdict} recorded on {rev_id} as a degraded, non-independent "
                               f"orchestrator review by {who} (not a waiver)"], next="exceptions only; office status")


def review_only(con, run: dict, target: str, *, review_as: str | None = None, review_cli: str | None = None,
                review_external: bool = False, quote: str | None = None) -> Result:
    """`office review <task|lane> [--as <route>]`: re-dispatch only the review of the same immutable
    revision on the named route, or the next fallback one. It never launches an executor and keeps a
    pinned reviewer unless `--as` re-pins it. v3.1 task reviews and convergence-v1 lane reviews."""
    if os.environ.get("OFFICE_DISPATCH_ID") or os.environ.get("OFFICE_ROLE"):
        raise Refused("worker-cannot-review", "a producer, planner or reviewer cannot start a review; the orchestrator does")
    if (review_cli or review_external) and not review_as:
        raise Usage("invalid-override", "--cli/--external need --as <harness>/<model>[@effort]")
    if review_cli and review_external:
        raise Usage("invalid-override", "a CLI review and an external review are mutually exclusive")
    if state.is_terminal(run):
        raise Refused("run-terminal", f"{run['id'][:8]} is {run['phase']}; nothing to review")
    if review_as and not re.match(r"[LS]-", target, re.I):  # a lane checks the role of each gate it re-runs
        candidates.declared_decision(review_as, flag="--as", role="code_reviewer", config=state.pinned_config(run),
                                    run_id=run["id"])
    pin = review_pin(review_as, review_cli, review_external, quote=quote)
    if ":" in target and not re.match(r"[LS]-", target, re.I):
        raise Usage("bad-review-target", f"{target!r} is not a task, lane or shared scope",
                    next_step="office review T1 | office review L-T1[:convergence|visual]")
    if re.match(r"[LS]-", target, re.I):
        from office import convergence
        lines = convergence.review_only(con, run, target, pin=pin)  # reads first, then one short write transaction
    else:
        tid = target.upper()
        if contract.is_convergence(run):
            raise Usage("bad-review-target", f"under {contract.CONVERGENCE} a task has no review of its own: its lane is reviewed",
                        next_step="office review L-<task>[:convergence|visual] --as <route> (office inspect convergence lists the scopes)")
        # Every read, the dispatch-history scan included, runs before the write lock is taken; the transaction
        # re-reads the block it acts on, refuses if it moved, and only writes.
        def blocked_review() -> tuple[dict, dict, dict]:
            current = state.get_run(con, run["id"])
            if state.is_terminal(current):
                raise Refused("run-terminal", f"{current['id'][:8]} is {current['phase']}; nothing to review")
            task = state.get_task(con, current["id"], tid)
            if task is None:
                raise Usage("bad-review-target", f"{target!r} is not a task, lane or shared scope",
                                  next_step="office review T1 --as <route> | office review L-T1[:convergence|visual] --as <route>")
            code = unavailable_review_block(con, current, task)
            if code is None:
                raise Refused("nothing-to-review", f"{tid} is not blocked solely on a code review that returned no "
                                    "verdict; there is no review-only recovery to run", scope=tid, next_step="office status")
            return current, task, code

        def fingerprint(task: dict, code: dict) -> tuple:
            return (code["id"], code["revision_id"], task["current_revision_id"], dumps(task.get("review_override")))

        seen_run, seen_task, seen_code = blocked_review()
        tried = review_rerun_exclusions(con, seen_run, seen_task, seen_code, pin=pin)
        with db.transaction(con, run["id"]):
            run, task, code = blocked_review()
            if fingerprint(task, code) != fingerprint(seen_task, seen_code):
                raise Refused("review-state-changed", f"{tid}: its blocked review or reviewer pin changed while this "
                              "command prepared the re-run; nothing was written", scope=tid,
                              next_step=f"office status, then office review {tid} again")
            gid = rerun_unavailable_review(con, run, task, pin=pin, next_route=True, tried=tried)
            kept = (state.get_task(con, run["id"], tid).get("review_override") or {}).get("as")
            lines = [f"{tid} code review re-run on {task['current_revision_id']} (gate {gid}, "
                     + (f"reviewer {kept}" + ("" if pin else ", pinned by the user and kept; --as names another")
                        if kept else "next fallback reviewer route") + "); the submission is kept, no executor launched"]
    jobs.kick(con, run["id"])
    return Result(lines=lines, next="exceptions only; office status")


def rerun_unavailable_checks(con, run: dict, task: dict) -> bool:
    """`office resume`: re-plan the gates of the task's current revision when
    its checks were UNAVAILABLE (a timeout under host load, say). The
    submission is kept and no executor is launched. Caller holds the tx."""
    if task["status"] != "blocked" or not (task.get("pause_reason") or "").startswith("checks gate unavailable"):
        return False
    rev = con.execute("SELECT * FROM revisions WHERE id=?", (task["current_revision_id"],)).fetchone()
    if rev is None:
        return False
    rev = dict(rev)
    changed = json.loads(rev["changed_json"] or "[]")
    state.update_task(con, run["id"], task["id"], status="submitted", pause_reason=None)
    plan_for_revision(con, run, state.get_task(con, run["id"], task["id"]), rev["id"], changed,
                      state.get_dispatch(con, rev["dispatch_id"]))
    state.emit(con, run, "gate.rerun", f"{task['id']} checks re-run on {rev['id']} (were UNAVAILABLE)", task_id=task["id"])
    return True


def stale_open_gates(con, run: dict, task_id: str, new_rev: str) -> None:
    """A new revision supersedes the old one: unfinished gates on it never run
    or, if already running, are ingested as stale audit evidence."""
    con.execute("UPDATE gates SET status='cancelled', stale_reason=? WHERE run_id=? AND task_id=? AND revision_id!=? "
                "AND status IN ('waiting','queued')", (f"superseded by {new_rev}", run["id"], task_id, new_rev))
    con.execute("UPDATE outbox SET status='cancelled', finished_at=? WHERE run_id=? AND status='queued' AND "
                "json_extract(payload_json,'$.task_id')=? AND kind IN ('run_checks','review','visual_capture','visual_review')",
                (now_iso(), run["id"], task_id))


def mark_unavailable(con, run: dict, gate_id: str, reason: str) -> None:
    g = con.execute("SELECT * FROM gates WHERE id=?", (gate_id,)).fetchone()
    if g is None or g["status"] in ("done", "stale", "cancelled"):
        return
    if g["subject"] == "lane":
        # A lane gate closes as every other unavailable lane review does (status, no verdict, the scope
        # settled), so waive and the fallback see the same gate (#453).
        from office import convergence
        convergence.ingest(con, state.get_run(con, run["id"]), gate_id,
                           {"status": contract.UNAVAILABLE, "summary": cut_reason(reason, 500)})
        return
    con.execute("UPDATE gates SET status='done', verdict='UNAVAILABLE', summary=?, finished_at=? WHERE id=?",
                (cut_reason(reason, 500), now_iso(), gate_id))
    if g["task_id"] and g["subject"] == "task":
        state.emit(con, run, "gate.unavailable", f"{g['task_id']} {g['kind']} UNAVAILABLE: {reason[:140]}; "
                   "valid unrelated results are preserved", task_id=g["task_id"])
    elif g["subject"] == "integration":
        state.emit(con, run, "gate.unavailable", f"integration {g['kind']} UNAVAILABLE: {reason[:140]}")


# ------------------------------------------------------------------ deterministic checks

def job_run_checks(con, run: dict, job: dict) -> dict:
    gate = dict(con.execute("SELECT * FROM gates WHERE id=?", (job["payload"]["gate_id"],)).fetchone())
    if gate["status"] not in ("queued", "running"):
        return {"skipped": gate["status"]}
    task = state.get_task(con, run["id"], gate["task_id"])
    rev = dict(con.execute("SELECT * FROM revisions WHERE id=?", (gate["revision_id"],)).fetchone())
    d = state.get_dispatch(con, rev["dispatch_id"])
    with db.transaction(con, run["id"]):
        cur = con.execute("UPDATE gates SET status='running', started_at=? WHERE id=? AND status IN ('queued','running')",
                          (now_iso(), gate["id"]))
        if cur.rowcount == 0:
            return {"skipped": "gate already decided"}
    restack = bool(json.loads(rev.get("refs_json") or "{}").get("clean_restack_from"))
    if restack:
        # The immutable restack never modifies the original executor's checkout.
        path = None
        try:
            path = detached_checkout(run, rev["commit_sha"], f"restack-check-{gate['id']}",
                                     purpose="check", require_setup=True)
            outcome = run_commands(con, run, task["checks"], path, rev, gate)
        except (paths.GitError, state.Refused, OSError) as exc:
            outcome = {"verdict": "UNAVAILABLE", "summary": f"clean restack checks could not run: {exc}"}
        finally:
            if path:
                remove_checkout(run, path)
    else:
        outcome = run_commands(con, run, task["checks"], Path(d["worktree"]), rev, gate)
    if outcome["verdict"] == "CHANGES_REQUIRED" and not restack:
        try:
            newer = frozenset()
            if ":amend:" in (gate.get("input_key") or ""):
                from office import lane_repair
                if lane_repair.is_repair(task):
                    newer = unjudged_repair_checks(con, run, task, but=gate["id"])
                else:
                    prior = state.get_plan(con, run["id"], int(gate["plan_version"]) - 1)
                    old = next((t for t in (prior or {}).get("tasks", []) if t["id"] == task["id"]), None)
                    # If the old version is unavailable, fail closed: no baseline waiver.
                    newer = frozenset(task["checks"]) - frozenset(old["checks"] if old else [])
            outcome["preexisting"] = preexisting_failures(
                con, run, rev, gate, outcome, exclude_commands=newer)
        except Exception:  # a failure to classify must not lose the checks result: it counts against the task
            outcome["preexisting"] = []
    from office import rebase_carry
    try:
        rebase_carry.judge_removal(con, run, rev["commit_sha"])  # git work, so before the transaction that accepts
    except Exception:  # a failure to judge must not lose the checks result: the commit stays unchecked, unaccepted
        pass
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        ingest_task_gate(con, state.get_run(con, run["id"]), gate["id"], outcome)
    return {"verdict": outcome["verdict"]}


def unjudged_repair_checks(con, run: dict, repair: dict, but: str = "") -> frozenset[str]:
    """The checks of a lane repair that were amended in since its commit last passed, or since it was submitted if it
    never did, however many amendments that took (#1784). `but` is the gate being judged now. Without it, a gate still
    open counts as passed: its result is on the way."""
    rows = con.execute("SELECT plan_version, verdict, status FROM gates WHERE run_id=? AND revision_id=? AND kind='checks' "
                       "AND id!=? ORDER BY created_at", (run["id"], repair["current_revision_id"], but)).fetchall()
    counts = [r["plan_version"] for r in rows
              if r["verdict"] == "APPROVED" or (not but and r["status"] in ("queued", "running"))]
    known = counts[-1:] or [r["plan_version"] for r in rows][:1]
    prior = state.get_plan(con, run["id"], known[0]) if known else None
    # No plan lists a repair: its checks are its members'. An unavailable plan fails closed: every check is new.
    return frozenset(repair["checks"]) - frozenset(
        c for t in (prior or {}).get("tasks", []) if t["id"] in repair["depends"] for c in t["checks"])


# ------------------------------------------------------------------ pre-existing failures

_FAILURE_LINE = re.compile(r"\b(?:FAILED|FAIL|ERRORS?|FAILURES?)\b|✕|✖|×|--- FAIL|^not ok\b", re.I)
_VOLATILE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds)\b|0x[0-9a-f]+", re.I)


def failure_signature(out: str, roots: tuple[str, ...]) -> frozenset[str]:
    """The failures a check printed, with checkout paths and timings removed so
    the same failure on two checkouts compares equal: every line carrying a
    failure marker (any case). Output with none is compared whole, never by its
    tail: a failure the task added higher up must not look pre-existing."""
    def norm(line: str) -> str:
        for root in roots:
            line = line.replace(root, "<root>")
        return " ".join(_VOLATILE.sub("<n>", line).split())
    lines = [norm(line) for line in out.splitlines() if line.strip()]
    return frozenset(line for line in lines if _FAILURE_LINE.search(line)) or frozenset(lines)


def _roots(path: Path) -> tuple[str, ...]:
    return tuple(dict.fromkeys((str(path.resolve()), str(path))))


_RUNNER_PYTEST_CODES = frozenset({2, 3, 4, 5})  # interrupted, internal error, usage error, nothing collected
_RUNNER_SHELL_CODES = frozenset({126, 127})     # not executable, command not found


def unrunnable_reason(r: dict, checkout: Path) -> str | None:
    """Why a failing check never ran its tests, so its failure says nothing about
    the base: the revision run exited with a runner usage/environment code, or a
    test path the check names exists in the task's checkout but not on base (#1175)."""
    cmd = r["command"]
    if r["exit"] in _RUNNER_SHELL_CODES or (r["exit"] in _RUNNER_PYTEST_CODES and "pytest" in cmd):
        return f"exited {r['exit']}, a runner usage/environment code: the check did not run its tests"
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return None
    for tok in tokens:
        path = tok.split("::", 1)[0]
        if path.endswith(".py") and not path.startswith("-") and (Path(r["cwd"]) / path).exists() \
                and not (checkout / path).exists():
            return f"test path {path} does not exist on the base commit"
    return None


def preexisting_failures(con, run: dict, rev: dict, gate: dict, outcome: dict, *,
                         allow_unchanged: bool = False, exclude_commands: frozenset[str] = frozenset()) -> list[dict]:
    """Which failing checks of this revision fail the same way on its base
    commit. A check is pre-existing only when the base run has the same nonzero
    exit status and the same failures, neither run timed out, and the task's
    output names no file the task changed. Base output is kept as evidence on
    the gate. A revision that changes no file is never pre-existing: it did
    nothing to the failing check. Anything not proven pre-existing counts
    against the task."""
    base = rev.get("base_commit")
    failing = [(f"C{i}", r) for i, r in enumerate(outcome.get("results") or [], start=1) if r["exit"] != 0]
    if not base or not failing:
        return []
    repo = Path(run["repo_root"])
    changed = [p for p in paths.git(repo, "diff", "--name-only", "--no-renames", "-z", base, rev["commit_sha"],
                                    check=False).split("\0") if p]
    if not changed and not allow_unchanged:
        return []
    cfgv = state.pinned_config(run).get("verification") or {}
    evdir = paths.run_dir(run["id"]) / "evidence" / (gate.get("task_id") or "integration") / rev["id"]
    found = []
    with check_slot(check_concurrency(cfgv)):
        try:
            checkout = detached_checkout(run, base, f"preexisting-{gate['id']}", purpose="check")
        except Exception:  # no base checkout, no proof: the failure counts against the task
            return []
        try:
            for code_id, r in failing:
                # An amendment's newly declared check is a NEW requirement:
                # failing on base does not excuse it (#802).
                if r["command"] in exclude_commands:
                    continue
                reason = unrunnable_reason(r, checkout)
                if reason:
                    _mark_unrunnable(outcome, code_id, reason)
                    continue
                head = Path(r["log"]).read_text(encoding="utf-8", errors="replace")
                if r["exit"] == 124 or runner_timeout(head) or any(p in head for p in changed):
                    continue
                timeout, _ = check_timeout(cfgv, r["command"])
                code, out = _run_check(r["command"], checkout, timeout, _check_env(run))
                log = evdir / (Path(r["log"]).stem + ".base.log")
                log.write_text(out, encoding="utf-8")
                os.chmod(log, 0o600)
                same = (code == r["exit"] and not runner_timeout(out)
                        and failure_signature(out, _roots(checkout)) == failure_signature(head, _roots(Path(r["cwd"]))))
                with db.transaction(con, run["id"]):
                    state.record_evidence(con, run["id"], "preexisting_check_output", log, task_id=gate.get("task_id"),
                                          revision_id=rev["id"], gate_id=gate["id"],
                                          meta={"command": r["command"], "exit": code, "base_commit": base,
                                                "preexisting": same})
                if same:
                    found.append({"code": code_id, "command": r["command"], "exit": code, "base_commit": base,
                                  "log": str(log)})
        finally:
            remove_checkout(run, checkout)
    return found


def _mark_unrunnable(outcome: dict, code_id: str, reason: str) -> None:
    """Name the check as blocking in the gate output: it could not run, so it is never pre-existing."""
    for f in (outcome.get("parsed").findings if outcome.get("parsed") else []):
        if f["code"] == code_id:
            f["summary"] = f"blocking, cannot be pre-existing ({reason}): {f['summary']}"


def run_commands(con, run: dict, commands: list[str], cwd: Path, rev: dict, gate: dict, *,
                 check_tree: bool = True, environment: dict[str, str] | None = None) -> dict:
    cfgv = state.pinned_config(run).get("verification") or {}
    with check_slot(check_concurrency(cfgv)):
        return _run_commands(con, run, commands, cwd, rev, gate, cfgv, check_tree=check_tree, environment=environment)


def check_concurrency(cfgv: dict) -> int:
    """How many check suites may run at once across every run on this host.
    N parallel full test suites push load past the CPU count and turn per-test
    timeouts into flakes (issue #268); 0 or unset means max(1, CPUs // 4)."""
    n = int(cfgv.get("check_concurrency") or 0)
    return n if n > 0 else max(1, (os.cpu_count() or 1) // 4)


@contextlib.contextmanager
def check_slot(limit: int, *, poll: float = 2.0):
    """Hold one of `limit` host-wide check slots (flock'd files under the state
    home, released by the kernel if this process dies). Waits for a free one."""
    slots = paths.state_home() / "check-slots"
    slots.mkdir(parents=True, exist_ok=True)
    while True:
        for i in range(limit):
            fh = open(slots / f"slot-{i}.lock", "a")
            try:
                portable.lock_exclusive(fh, blocking=False)
            except OSError:
                fh.close()
                continue
            try:
                yield i
            finally:
                portable.unlock(fh)
                fh.close()
            return
        time.sleep(poll)


def _tracked_diff_snapshot(cwd: Path) -> dict[str, str]:
    """Tracked per-file worktree patches, including files already dirty at submit.

    A revision may legitimately have tracked edits relative to HEAD; comparing
    only with HEAD after a check falsely blames a read-only check (#623).
    """
    diff = paths.git(cwd, "diff", "--no-ext-diff", "--no-renames", "--binary", "HEAD", "--",
                     check=False)
    names = [p for p in paths.git(cwd, "diff", "--no-ext-diff", "--no-renames", "--name-only",
                                 "-z", "HEAD", "--", check=False).split("\0") if p]
    chunks = re.split(r"(?m)^diff --git ", diff)[1:] if diff else []
    if len(names) != len(chunks):
        # Never silently miss an unexplained tracked change. The generic
        # revision-integrity check remains the fallback on malformed output.
        return {"<unparsed tracked diff>": diff}
    return dict(zip(names, chunks))


def _tracked_stat_snapshot(cwd: Path) -> dict[str, tuple[int, int, int, int, int] | None]:
    """Supplement the final Git diff with evidence of tracked writes later undone.

    A check may edit and restore a file before exiting, leaving an identical
    worktree patch. ctime changes even if the check restores mtime and content;
    an inode change also detects atomic replacements. Ignore untracked outputs.
    """
    names = paths.git(cwd, "ls-files", "-z", "--", check=False).split("\0")
    snapshot = {}
    for name in names:
        if not name:
            continue
        try:
            info = (cwd / name).lstat()
        except FileNotFoundError:
            snapshot[name] = None
        else:
            snapshot[name] = (info.st_mode, info.st_size, info.st_mtime_ns,
                              info.st_ctime_ns, info.st_ino)
    return snapshot


def check_timeout(cfgv: dict, command: str) -> tuple[int, str]:
    """(seconds, setting) one check command runs under. The full suite runs under
    verification.full_suite_timeout_seconds or check_timeout_seconds, whichever is
    larger. The setting is the one that binds, so a timeout names what to raise."""
    check = int(cfgv.get("check_timeout_seconds", 1800))
    if verification_coverage.is_full_suite(command):
        full = int(cfgv.get("full_suite_timeout_seconds") or 0)
        if full <= 0:  # unset, blank, or non-positive: the default
            full = 7200
        if full >= check:
            return full, "full_suite_timeout_seconds"
    return check, "check_timeout_seconds"


def _run_commands(con, run: dict, commands: list[str], cwd: Path, rev: dict, gate: dict, cfgv: dict, *,
                  check_tree: bool = True, environment: dict[str, str] | None = None) -> dict:
    from office.submit import matches_revision
    evdir = paths.run_dir(run["id"]) / "evidence" / (gate.get("task_id") or "integration") / rev["id"]
    evdir.mkdir(parents=True, exist_ok=True)
    findings, results = [], []
    for i, command in enumerate(commands, start=1):
        if check_tree and not matches_revision(cwd, rev["commit_sha"], paths.run_dir(run["id"]) / "tmp"):
            return {"verdict": "STALE", "summary": "worktree changed after submit; checks cannot bind to the revision"}
        log = evdir / f"check-{i}.log"
        started = time.time()
        env = _check_env(run) if environment is None else {**environment, "PYTHONDONTWRITEBYTECODE": "1"}
        if verification_coverage._complete_pytest_command(command):
            env.pop("PYTEST_ADDOPTS", None)
            env.pop("PYTEST_PLUGINS", None)
        from office import shell_safety
        if shell_safety.unsafe_manual_push(command):
            detail = "refusing unowned manual Git push in check command; use Office-owned task PR sync"
            return {"verdict": "CHANGES_REQUIRED",
                    "parsed": review_parse.Parsed(verdict="CHANGES_REQUIRED", findings=[{
                        "code": f"C{i}", "severity": "material", "location": command,
                        "summary": detail, "action": "remove the unsafe manual remote write"}]),
                    "route": "deterministic", "summary": detail, "results": results}
        # Integration checks use a composed checkout (not the task's revision),
        # but must still fail closed when the check mutates tracked source.
        before_tracked = _tracked_diff_snapshot(cwd)
        before_stats = _tracked_stat_snapshot(cwd)
        timeout, setting = check_timeout(cfgv, command)
        timed_out = f"timed out after {timeout}s; raise verification.{setting} to allow a longer run"
        code, out = _run_check(command, cwd, timeout, env)
        # Only Office's own kill is a timeout: a process that exits 124 itself is not.
        killed = isinstance(out, _TimedOut)
        # Office's own timeout (124) or a test runner's per-test timeout (exit 1)
        # under host load is the environment, not the code (issue #267 A2).
        loaded = host_overloaded() if code == 124 or (code != 0 and runner_timeout(out)) else None
        if loaded:
            out = f"{loaded}\n{out}"
        log.write_text(out, encoding="utf-8")
        os.chmod(log, 0o600)
        passed = code == 0
        results.append({"command": command, "exit": code, "seconds": round(time.time() - started, 2), "log": str(log),
                        "cwd": str(cwd)})
        with db.transaction(con, run["id"]):
            state.record_evidence(con, run["id"], "check_output", log, task_id=gate.get("task_id"),
                                  revision_id=rev["id"], gate_id=gate["id"], meta={"command": command, "exit": code})
            con.execute("INSERT INTO validations(id, dispatch_id, kind, command, passed, known_bad_proven, evidence_hash, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?)", (uuid.uuid4().hex, rev["dispatch_id"], "check", command, int(passed), 0,
                                                    sha256_bytes(out.encode()), now_iso()))
        # Even with task revision matching disabled for integration, a check
        # must not pass against source it rewrote and then restored (#623).
        # A check can rewrite a tracked artifact after submit. Capture the
        # actual culprit instead of returning a bare STALE verdict (#623).
        after_tracked = _tracked_diff_snapshot(cwd)
        after_stats = _tracked_stat_snapshot(cwd)
        changed_paths = sorted(path for path in
                               before_tracked.keys() | after_tracked.keys() | before_stats.keys() | after_stats.keys()
                               if before_tracked.get(path) != after_tracked.get(path)
                               or before_stats.get(path) != after_stats.get(path))
        if changed_paths:
            detail = (f"check {command!r} mutated tracked files: {', '.join(changed_paths)}; "
                      "gate is stale. Make the check read-only or commit intentional generated outputs")
            with db.transaction(con, run["id"]):
                state.emit(con, run, "gate.check_mutated_tree", detail, task_id=gate.get("task_id"),
                           payload={"gate": gate["id"], "revision": rev["id"],
                                    "command": command, "paths": changed_paths})
            return {"verdict": "STALE", "summary": detail, "results": results,
                    "mutating_check": {"command": command, "paths": changed_paths}}
        if loaded:
            what = timed_out if killed else "exited 124" if code == 124 else "hit a test-runner timeout"
            return {"verdict": "UNAVAILABLE", "summary": f"`{command}` {what}; {loaded}; "
                    "rerun when the host is quieter: office resume", "results": results}
        if code == 127 or ("command not found" in out[-400:] and code != 0):
            return {"verdict": "UNAVAILABLE", "summary": f"check command not found: {command}", "results": results}
        if code != 0 and (runner := _missing_runner(command, out)):
            # #739: the interpreter this check ran with has no test runner. That is the
            # environment, not the code: say so instead of CHANGES_REQUIRED.
            return {"verdict": "UNAVAILABLE", "results": results,
                    "summary": f"`{command}`: the interpreter it ran with has no `{runner}` module; run the check "
                               f"in the repository's environment (for example `uv run python -m {runner}` or "
                               f"`.venv/bin/python -m {runner}`) by amending the check, then office resume"}
        if not passed:
            tail = "\n".join(out.strip().splitlines()[-12:])
            why = f"check {timed_out}" if killed else f"check failed (exit {code})"
            action = f"raise verification.{setting} or shorten the check" if killed else "make this check pass"
            findings.append({"code": f"C{i}", "severity": "material", "location": command,
                             "summary": f"{why}: {tail[-600:]}", "action": action})
        if check_tree and not matches_revision(cwd, rev["commit_sha"], paths.run_dir(run["id"]) / "tmp"):
            return {"verdict": "STALE", "summary": "worktree changed while checks ran", "results": results}
    verdict = "PASS" if not findings else "CHANGES_REQUIRED"
    parsed = review_parse.Parsed(verdict=verdict, findings=findings)
    return {"verdict": verdict, "parsed": parsed, "results": results, "route": "deterministic",
            "summary": f"{len(commands) - len(findings)}/{len(commands)} checks passed"}


def _missing_runner(command: str, out: str) -> str | None:
    """The module a check runs as its tool (`python -m X`, or a bare `X` command) when the
    output says that very module is missing; None otherwise, so a test's own failed
    import stays a real failure."""
    missing = re.search(r"No module named '?([A-Za-z0-9_.]+)'?", out[-2000:])
    if not missing:
        return None
    name = missing.group(1)
    # The whole `-m` target or command word, so `No module named 'pkg.sub'` from inside
    # `python -m pkg.tests` (the project's own import) is never read as a missing tool.
    end = r"(?=$|[\s;&|])"
    runs = (re.search(rf"(?:^|[\s;&|])-m\s+{re.escape(name)}{end}", command)
            or re.match(rf"\s*{re.escape(name)}{end}", command))
    return name if runs else None


class _TimedOut(str):
    """Output of a check Office killed at its limit. Only _run_check makes one, so a check that
    prints the timeout text and exits 124 itself still reads as a plain str, not a kill."""


# cmd.exe's (English) "command not found": it is the only sign, since cmd.exe /c then exits 1 like a failing check.
_CMD_NOT_FOUND = re.compile(r"^'[^'\r\n]+' is not recognized as an internal or external command", re.M)


def _run_check(command: str, cwd: Path, timeout: int, env: dict) -> tuple[int, str]:
    """(exit code, output) of one check command. It runs in its own process
    group, which inherits the job's execution lock (#403): no replacement
    attempt of this job can start its checks while any process of this one
    lives, and a timeout stops the whole group, not just the shell."""
    # popen_group: on Windows a job object holds every process the check starts, so a timeout reaches a grandchild
    # whose parent already exited (Git Bash's processes do not keep a Windows parent chain for `taskkill /T`).
    proc = portable.popen_group(**portable.shell_run_args(command, env), cwd=str(cwd), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                pass_fds=jobs.attempt_lock_fds())
    jobs.register_child(proc.pid)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        code = proc.returncode
        try:
            portable.killpg(proc.pid, 0)  # something the check started still runs: Office's exit ends it
        except ProcessLookupError:
            portable.release_group(proc.pid)  # empty: close the Windows job handle (a no-op elsewhere)
        except OSError:
            pass
        if portable.IS_WINDOWS and code == 1 and _CMD_NOT_FOUND.search(stderr or ""):
            code = 127  # cmd.exe exits 1 for a missing command; a POSIX shell's 127 is what every caller classifies
        return code, (stdout or "") + (stderr or "")
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            portable.killpg(proc.pid, portable.SIGKILL)
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:  # a process left the group and holds the pipe
            stdout, stderr = "", ""
        return 124, _TimedOut(f"timed out after {timeout}s\n{(stdout or '') + (stderr or '')}")


def host_overloaded() -> str | None:
    """A timeout under heavy host load (parallel suites) is the environment,
    not the code: the same tree that timed out at 1800s with load 100+ passed
    in 223s alone. Says why when the 1-minute load is over twice the CPU count."""
    averages = portable.loadavg()
    if averages is None:
        return None
    load = averages[0]
    cpus = os.cpu_count() or 1
    limit = float(os.environ.get("OFFICE_CHECK_LOAD_FACTOR", "2")) * cpus
    return f"host load {load:.0f} exceeds {limit:.0f} ({cpus} CPUs)" if load > limit else None


_RUNNER_TIMEOUT = re.compile(
    r"Test timed out in \d+\s*ms"                 # vitest
    r"|Exceeded timeout of \d+\s*ms"              # jest
    r"|Timeout of \d+\s*ms exceeded"              # mocha
    r"|Test timeout of \d+\s*ms exceeded"         # playwright
    r"|\+{3,} Timeout \+{3,}|Failed: Timeout >",  # pytest-timeout
    re.I)


def runner_timeout(out: str) -> bool:
    """A test runner's own per-test timeout fired. Exits nonzero like any
    failure, so on its own it proves nothing; under host load it is the
    environment. The rerun on `office resume` still catches a real failure."""
    return bool(_RUNNER_TIMEOUT.search(out))


def _check_env(run: dict) -> dict:
    env = dict(os.environ)
    for k in list(env):
        if k.startswith("OFFICE_") and k not in ("OFFICE_DATA_HOME", "OFFICE_STATE_HOME"):
            env.pop(k)
    # Checks judge the submitted source, never a cached compile of an older one.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


# ------------------------------------------------------------------ reviewers

def reviewer_route_rejections(decision: dict, *, max_items: int = 6) -> str:
    """Short, truthful routing rejection detail for gate receipts and office status."""
    request = decision.get("request") or {}
    seed = request.get("preferred_seed") or []
    preferred = {routing.candidate_id(c) for c in request.get("candidates") or []
                 if routing.preferred_rank(c, seed) is not None}
    entries = list(decision.get("rejected") or []) + list(decision.get("skipped") or [])
    entries.sort(key=lambda item: (item.get("candidate") not in preferred,
                                   str(item.get("candidate") or "")))
    seen, reasons = set(), []
    for item in entries:
        name, why = item.get("candidate"), item.get("reason")
        if not name or not why or (name, why) in seen:
            continue
        seen.add((name, why))
        reasons.append(f"{name}: {why}")
    if not reasons:
        return ""
    suffix = f"; {len(reasons) - max_items} more rejected" if len(reasons) > max_items else ""
    return "; rejected: " + "; ".join(reasons[:max_items])[:420] + suffix


def _cooling_pin(con, run: dict, pinned: dict, role: str) -> tuple[str, str] | None:
    """(route, expires_at) when the user-pinned reviewer's route is in a quota or runtime cooldown now, else None (#958)."""
    cand = candidates.declared_decision(pinned["as"], flag="--review-as", role=role, config=state.pinned_config(run),
                                        run_id=run["id"])["candidate"]
    until = candidates.route_cooldown_until(con, cand)
    return (routing.candidate_id(cand), until) if until else None


def _reserve_blocked_pin(run: dict, pinned: dict, role: str) -> tuple[str, str] | None:
    """(route, why) when the user-pinned reviewer's route would cross the run's protected quota reserve, else None."""
    cand = candidates.declared_decision(pinned["as"], flag="--review-as", role=role, config=state.pinned_config(run),
                                        run_id=run["id"])["candidate"]
    why = candidates.reserve_block(cand, state.pinned_config(run), role)
    return (routing.candidate_id(cand), why) if why else None


ROUTE_FAILURE_CLASSES = ("wall", "launch", "silent")


def _failed_pin(run: dict, pinned: dict, role: str, history: list[dict]) -> tuple[str, str] | None:
    """(route, reason) when the pinned reviewer's route already failed an attempt of this gate with a route failure."""
    cand = candidates.declared_decision(pinned["as"], flag="--review-as", role=role, config=state.pinned_config(run),
                                        run_id=run["id"])["candidate"]
    triple = routing.candidate_id(cand)
    return next(((triple, a["failure"]["reason"]) for a in reversed(history)
                 if a["triple"] == triple and a["failure"] and a["failure"]["class"] in ROUTE_FAILURE_CLASSES), None)


def reviewer_outcome(convergence: bool, kind: str, *, summary: str, parsed=None, route: str | None = None,
                     dispatch_id: str | None = None, producer_route: str | None = None,
                     env_failures: int | None = None) -> dict:
    """The one result shape of `run_reviewer`. `kind` is completed | evidence_blocked | invalid | unavailable | revoked | deferred.
    A convergence run reads `status` (only COMPLETED carries a verdict); a v3.1 run reads `verdict`
    (`ATTENTION` for an unreadable reply, `UNAVAILABLE` for an exhausted chain, `REVOKED` for a stopped reviewer)."""
    status = {"completed": contract.COMPLETED, "evidence_blocked": contract.EVIDENCE_BLOCKED,
              "invalid": contract.INVALID_RESULT, "unavailable": contract.UNAVAILABLE, "revoked": contract.REVOKED,
              "deferred": contract.DEFERRED}[kind]
    legacy = {"invalid": "ATTENTION", "unavailable": "UNAVAILABLE", "revoked": "REVOKED"}
    answered = kind in ("completed", "evidence_blocked")
    verdict = parsed.verdict if answered and parsed and (kind == "completed" or not convergence) else None
    if not convergence and kind in legacy:
        verdict = legacy[kind]
    out = {"verdict": verdict, "parsed": parsed if answered else None, "route": route}
    if dispatch_id:
        out["dispatch_id"] = dispatch_id
    out["summary"] = summary
    if kind != "unavailable":
        out["producer_route"] = producer_route
    if kind == "revoked":
        out["revoked"] = True
    if convergence:
        out["status"] = status
        if kind == "unavailable":
            out["exhausted"] = True
        if env_failures is not None:
            out["env_failures"] = env_failures
    return out


# Automatic re-dispatches of a review that returned no verdict, per gate (a manual `office review` makes a new gate).
REVIEW_REDISPATCH_MAX = 1


def redispatch_max(run: dict) -> int:
    """How many times a review that returned no verdict is re-dispatched on its own, per gate."""
    return int((run.get("gates") or {}).get("review_redispatch_max", REVIEW_REDISPATCH_MAX))


def _fallback_state(job: dict | None) -> dict | None:
    """The fallback state a reviewing job carries: epoch (which round of attempts this is), chain_epoch (the first
    epoch of the current chain: a redispatch starts a fresh chain, a REVIEWED_COMMIT re-run continues it), redispatches
    and commit retries spent, and what a REVIEWED_COMMIT re-run resumes and corrects. None for a caller that runs in
    no job: it drives its own attempts."""
    if job is None:
        return None
    return {"epoch": 0, "chain_epoch": 0, "redispatches": 0, "commit_retries": 0, "resume_from": None,
            "correction": None, **(job["payload"].get("review_fallback") or {})}


def review_attempts(con, gate_id: str) -> list[dict]:
    """The reviewer dispatches of one gate, oldest first: route, harness, the chain (`epoch`) each ran in and the
    failure it recorded, if any. The one source of route exclusion and attempt count, so nothing about a failed
    route lives in memory."""
    out = []
    for r in con.execute("SELECT id, triple, harness, route_json FROM dispatches WHERE gate_id=? AND kind='reviewer' "
                         "ORDER BY started_at NULLS FIRST, rowid", (gate_id,)):
        try:
            meta = (json.loads(r["route_json"] or "{}") or {}).get("review_attempt") or {}
        except ValueError:
            meta = {}
        out.append({"id": r["id"], "triple": r["triple"], "harness": r["harness"],
                    "epoch": int(meta.get("epoch") or 0), "failure": meta.get("failure")})
    return out


def route_exclusions(attempts: list[dict]) -> set[str]:
    """The routes, and the whole harnesses behind a quota, auth or silent wall (R13), that the recorded failed attempts
    rule out. A route whose brief pointer never landed is not excluded: it runs once more, and that run records its
    own failure. A revoked dispatch records none, so its route stays eligible."""
    out: set[str] = set()
    for a in attempts:
        failure = a["failure"]
        if not failure or failure["class"] == "pointer":
            continue
        out.add(a["triple"])
        if failure.get("harness_wide") and a["harness"]:
            out.add(f"harness:{a['harness']}")
    return out


def image_cap_exclusions(kind: str, count: int) -> set[str]:
    """`harness:<id>` for every harness whose `kind` launch profile sets `max_images` below `count` (#1501)."""
    from office import adapters
    out: set[str] = set()
    for hid, adapter in adapters.load_all().items():
        cap = (adapters.profile(adapter, kind) or {}).get("max_images")
        if isinstance(cap, int) and not isinstance(cap, bool) and 0 < cap < count:
            out.add(f"harness:{hid}")
    return out


def _record_failure(con, gate: dict, dispatch_id: str, cls: str, reason: str, *, harness_wide: bool = False,
                    environment: bool = True, count: bool = True) -> None:
    """Record on the dispatch row why this reviewer attempt did not settle its review. `environment` also labels it
    an adapter/environment failure for scoring; `count` adds it to the gate's env_failures. Caller holds the tx."""
    row = con.execute("SELECT route_json FROM dispatches WHERE id=?", (dispatch_id,)).fetchone()
    route = json.loads(row["route_json"] or "{}") if row else {}
    meta = route.setdefault("review_attempt", {})
    count = count and "failure" not in meta  # a retried settle records the same attempt's failure once
    meta["failure"] = {"class": cls, "reason": reason[:600], **({"harness_wide": True} if harness_wide else {})}
    con.execute("UPDATE dispatches SET route_json=? WHERE id=?", (dumps(route), dispatch_id))
    if environment:
        con.execute("UPDATE dispatches SET attribution='adapter', outcome='environment_failure' WHERE id=?", (dispatch_id,))
    if count:
        con.execute("UPDATE gates SET env_failures=env_failures+1 WHERE id=?", (gate["id"],))


def run_reviewer(con, run: dict, gate: dict, role: str, brief: str, *, cwd: Path, plan_review: bool = False,
                 visual: bool = False, images: list[Path] | None = None, include_dirs: list[Path] | None = None,
                 exclude: list[str] | None = None, kind: str | None = None, resume_from: str | None = None,
                 prefer_not: list[str] | None = None, job: dict | None = None,
                 resumed_brief: tuple[str, str] | None = None) -> dict:
    """Route, launch, and parse one independent review. One call is one attempt: one dispatch on one route, chosen
    once and recorded on the dispatch row. When that attempt fails to settle the review, the next route runs:

    * `job` names the reviewing job (its `kind` and `payload` rebuild the review): a failed attempt queues one
      `review_fallback` job that re-runs it on the next eligible route and this returns `{"fallback_queued": id}`;
      the caller ingests nothing. Once every eligible route has failed, a convergence run's review (an integration
      review of any run) is re-dispatched, up to `gates.review_redispatch_max` times, before the unavailable outcome
      is returned to be ingested.
    * With no `job` (a caller outside the job flow) the attempts run here, one after another, until one settles
      the review or the chain is exhausted, each waited on.
    * A `job` launches the reviewer without waiting and queues a `review_supervise` job (this returns
      `{"supervise_queued": id, "dispatch_id": ...}`; the caller ingests nothing and keeps the review's checkout). That
      job waits for the dispatch to end and re-enters the reviewing job with `review_settle` set, which lands here to
      record the result like an executor's supervised end. `{"fallback_queued": id}` is also set, so a caller that
      only knows the fallback job leaves the gate open.

    Which routes failed comes from this gate's recorded dispatches, never from memory. v3.1 bounds the attempts by
    `environment_retry_max`; the convergence contract walks the whole eligible chain (#337). None of it spends a
    substantive round.

    `resume_from` names an earlier reviewer dispatch to continue (a plan-defect redirect with --reviewer same): its
    session is resumed on the chain's first attempt when the harness can, else a fresh session runs on the same
    route. `prefer_not` lists routes a review-only re-run starts away from: they are used again only when no other
    route qualifies.

    `resumed_brief` is (reviewer dispatch id, brief): a shorter brief written only for an attempt that really resumes
    that reviewer's session, with `brief` saved beside it (#1719). Every other attempt gets `brief`."""
    fb = _fallback_state(job)
    settling = ((job or {}).get("payload") or {}).get(SETTLE_KEY)
    # A job carries its chain's epochs. A caller outside the job flow starts a fresh chain on each call, so what an
    # earlier call of the same gate failed on is preferred against but eligible again.
    if fb:
        epoch, chain_epoch = fb["epoch"], fb["chain_epoch"]
        if epoch > 0:
            # Past the first round the job's own `resume_from` (a plan-defect redirect) belongs to a chain that is over:
            # only a REVIEWED_COMMIT re-run resumes a reviewer, and it carries that in the fallback state.
            resume_from = fb["resume_from"]
    else:
        epoch = max((a["epoch"] + 1 for a in review_attempts(con, gate["id"])), default=0)
        chain_epoch = epoch
    while True:
        if settling:
            outcome, step = settle_review(con, run, gate, settling["dispatch_id"])
            settling = None  # a failed attempt's next route launches afresh
        else:
            outcome, step = _review_attempt(con, run, gate, role, brief, cwd=cwd, plan_review=plan_review, visual=visual,
                                            images=images, include_dirs=include_dirs, exclude=exclude, kind=kind,
                                            resume_from=resume_from, prefer_not=prefer_not, epoch=epoch,
                                            chain_epoch=chain_epoch, supervise=job is not None,
                                            resumed_brief=resumed_brief)
        concluded = _conclude_attempt(con, run, gate, job, outcome, step)
        if concluded is not None:
            return concluded
        # no job to carry the next attempt: it runs here


def _conclude_attempt(con, run: dict, gate: dict, job: dict | None, outcome: dict | None, step: dict | None) -> dict | None:
    """What `run_reviewer` returns for one attempt's (outcome, step), or None when the next attempt runs in this call."""
    if step is None:
        return outcome
    if step.get("closed"):
        # The gate closed before the attempt launched: nothing to ingest, and the caller leaves the gate as it is.
        return {"fallback_queued": f"none: gate {step['closed']}", "skipped": step["closed"]}
    if step.get("launched"):
        queued = queue_review_supervise(con, run, gate, job, step["launched"])
        return {"supervise_queued": queued, "fallback_queued": queued, "dispatch_id": step["launched"]}
    if step.get("redispatch"):
        queued = queue_review_fallback(con, run, gate, job, step["reason"], redispatch=True,
                                       dispatch_id=step.get("dispatch_id")) if job is not None else None
        return {"fallback_queued": queued} if queued else outcome
    if job is None:
        return None
    return {"fallback_queued": queue_review_fallback(con, run, gate, job, step["reason"], dispatch_id=step["dispatch_id"])}


def settle_reviewer(con, run: dict, gate: dict, job: dict) -> dict:
    """The result of the reviewer a `review_supervise` job waited on, in the shape `run_reviewer` returns to a job: the
    outcome to ingest, or `{"fallback_queued": id}` when its attempt failed and the next route is queued. The reviewing
    job calls this instead of rebuilding the review it already launched."""
    outcome, step = settle_review(con, run, gate, job["payload"][SETTLE_KEY]["dispatch_id"])
    return _conclude_attempt(con, run, gate, job, outcome, step)


def queue_review_fallback(con, run: dict, gate: dict, job: dict, reason: str, *, redispatch: bool = False,
                          commit_retry: dict | None = None, dispatch_id: str | None = None) -> str | None:
    """Queue the one `review_fallback` job that re-runs `job`'s review of `gate` on the next eligible route. The
    next attempt of the same chain (the default), a fresh chain after the whole chain failed (`redispatch`, bounded
    by `gates.review_redispatch_max`, returns None once spent), or a re-run that asks the reviewer to correct its
    REVIEWED_COMMIT (`commit_retry` = {resume_from, correction}). Starts no round. Returns the job id."""
    fb = _fallback_state(job)
    nxt = dict(fb)
    if redispatch:
        if fb["redispatches"] >= redispatch_max(run):
            return None
        nxt.update(redispatches=fb["redispatches"] + 1, epoch=fb["epoch"] + 1, chain_epoch=fb["epoch"] + 1,
                   resume_from=None, correction=None)
    elif commit_retry:
        nxt.update(commit_retries=fb["commit_retries"] + 1, epoch=fb["epoch"] + 1, **commit_retry)
    origin_payload = {k: v for k, v in job["payload"].items() if k not in ("review_fallback", SETTLE_KEY)}
    how = "redispatch" if redispatch else "commit" if commit_retry else "next"
    scope = gate.get("task_id") or gate.get("scope") or gate.get("subject") or "plan"
    with db.transaction(con, run["id"]):
        job_id = state.enqueue(con, run, "review_fallback",
                               {"gate_id": job["payload"].get("gate_id") or gate["id"],
                                "origin": {"kind": job["kind"], "payload": origin_payload},
                                "fallback": nxt, "reason": reason[:300]},
                               dedup_key=f"review_fallback:{gate['id']}:{dispatch_id or uuid.uuid4().hex[:8]}:{how}",
                               max_attempts=2)
        state.emit(con, run, "review.fallback_queued", f"{scope} review {gate['id']}: {reason[:200]}; "
                   f"re-running it ({how}, attempt chain {nxt['epoch']})", task_id=gate.get("task_id"),
                   dispatch_id=dispatch_id, payload={"gate": gate["id"], "how": how, "epoch": nxt["epoch"], "job": job_id})
    return job_id or "queued"


def review_launched(outcome: dict | None) -> bool:
    """Whether `run_reviewer` left its reviewer running under a queued `review_supervise` job: the caller ingests nothing
    and keeps the checkout the reviewer reads until that job settles it."""
    return bool(outcome and outcome.get("supervise_queued"))


def queue_review_supervise(con, run: dict, gate: dict, job: dict, dispatch_id: str) -> str | None:
    """Queue the `review_supervise` job that records the result of the reviewer `dispatch_id` once it submits or its
    dispatch ends. It carries `job`'s kind and payload (its fallback chain included) so it can re-enter the reviewing
    job. Returns the job id."""
    origin_payload = {k: v for k, v in job["payload"].items() if k != SETTLE_KEY}
    scope = gate.get("task_id") or gate.get("scope") or gate.get("subject") or "plan"
    with db.transaction(con, run["id"]):
        job_id = state.enqueue(con, run, "review_supervise",
                               {"gate_id": gate["id"], "dispatch_id": dispatch_id,
                                "origin": {"kind": job["kind"], "payload": origin_payload}},
                               dedup_key=f"review_supervise:{dispatch_id}", max_attempts=3)
        state.emit(con, run, "review.launched", f"{scope} review {gate['id']}: reviewer {dispatch_id} launched; "
                   "its result is recorded when it submits or ends", audience="runtime", task_id=gate.get("task_id"),
                   dispatch_id=dispatch_id, payload={"gate": gate["id"], "job": job_id})
    return job_id or "queued"


def release_launched_review(con, run: dict, gate_id: str, dispatch_id: str) -> None:
    """Free what a launched reviewer held when no settle will run for it (its gate closed, went stale or was revoked):
    the checkout it read, its detached snapshot and its lease. Safe to repeat."""
    for name in (f"review-{gate_id}", f"converge-{gate_id}", f"integration-{gate_id}"):
        path = paths.run_dir(run["id"]) / "checkouts" / name
        if path.exists():
            remove_checkout(run, path)
    ddir = paths.run_dir(run["id"]) / "dispatches" / dispatch_id
    snapshot = _launch_spec_file(ddir / ATTEMPT_FILE).get("snapshot")
    if snapshot and Path(snapshot).exists():
        _drop_review_snapshot(Path(run["repo_root"]), Path(snapshot))
    with db.transaction(con, run["id"]):
        con.execute("UPDATE leases SET released_at=? WHERE dispatch_id=? AND released_at IS NULL AND revoked_at IS NULL",
                    (now_iso(), dispatch_id))


def _launch_spec_file(path: Path) -> dict:
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def job_review_supervise(con, run: dict, job: dict) -> dict:
    """Wait for the launched reviewer's dispatch to end, then re-enter the job that launched it to record its result.
    A claim that dies is reclaimed by the next office command and waits again."""
    p = job["payload"]
    gate = con.execute("SELECT status FROM gates WHERE id=?", (p["gate_id"],)).fetchone()
    if gate is None or gate["status"] not in ("queued", "running"):
        release_launched_review(con, run, p["gate_id"], p["dispatch_id"])
        _reclaim_ended_reviewer(con, run, p["dispatch_id"])
        return {"skipped": gate["status"] if gate else "missing"}
    from office import dispatch as dispatch_mod
    ddir = paths.run_dir(run["id"]) / "dispatches" / p["dispatch_id"]
    await_canary(con, run, p["dispatch_id"], ddir)  # a reviewer that never acknowledged its brief ends here (#1516)
    ended = dispatch_mod._wait_terminal(p["dispatch_id"])
    origin = p["origin"]
    inner = {**job, "kind": origin["kind"],
             "payload": {**origin["payload"], "gate_id": p["gate_id"], SETTLE_KEY: {"dispatch_id": p["dispatch_id"]}}}
    result = jobs.handler(origin["kind"])(con, run, inner) or {}
    if "skipped" in result:  # the origin job found its gate or composition gone: nothing will settle the reviewer
        release_launched_review(con, run, p["gate_id"], p["dispatch_id"])
        _reclaim_ended_reviewer(con, run, p["dispatch_id"])
    return {"ended": ended.get("terminal"), **result}


def _reclaim_ended_reviewer(con, run: dict, dispatch_id: str) -> None:
    """Close the pane of a reviewer whose gate no settle will reach (#1443): the settled paths in run_reviewer
    reclaim it, a skipped one never does. Only an ended dispatch is reclaimed; a live reviewer keeps its pane."""
    row = con.execute("SELECT status FROM dispatches WHERE id=?", (dispatch_id,)).fetchone()
    if row is None or row["status"] not in ("exited", "failed", "cancelled"):
        return
    from office import dispatch as dispatch_mod
    with contextlib.suppress(Exception):  # a failed close leaves the pane as it was; the skip still stands
        dispatch_mod.reclaim_pane(run, dispatch_id)


def job_review_fallback(con, run: dict, job: dict) -> dict:
    """Re-run the reviewing job that queued this fallback, on the next eligible route (its attempts and exclusions are
    read from the gate's recorded dispatches)."""
    p = job["payload"]
    inner = {**job, "kind": p["origin"]["kind"],
             "payload": {**p["origin"]["payload"], "gate_id": p["gate_id"], "review_fallback": p["fallback"]}}
    return jobs.handler(p["origin"]["kind"])(con, run, inner) or {}


def _unavailable(con, convergence: bool, gate: dict, failures: list[str], cooled_pin) -> dict:
    if cooled_pin:  # first, so the summary truncation below never cuts the recovery (#958)
        failures = [cooled_pin_recovery(con, gate["id"], *cooled_pin), *failures]
    summary = ("every eligible reviewer route failed: " + "; ".join(failures)[:560]) if convergence \
        else "; ".join(failures)[:600]
    return reviewer_outcome(convergence, "unavailable", summary=summary, env_failures=len(failures) if convergence else None)


def _review_attempt(con, run: dict, gate: dict, role: str, brief: str, *, cwd: Path, plan_review: bool, visual: bool,
                    images: list[Path] | None, include_dirs: list[Path] | None, exclude: list[str] | None,
                    kind: str | None, resume_from: str | None, prefer_not: list[str] | None,
                    epoch: int, chain_epoch: int = 0, supervise: bool = False,
                    resumed_brief: tuple[str, str] | None = None) -> tuple[dict | None, dict | None]:
    """One reviewer attempt. Returns (outcome, step): step None is a settled result to ingest; a step with no outcome
    is a failed attempt whose next route runs; a step with `redispatch` carries the exhausted or unreadable outcome,
    which a job may re-dispatch before ingesting it. With `supervise` the reviewer is launched without waiting and the
    step is `{"launched": dispatch_id}`: `settle_review` settles it once the dispatch ends."""
    # Route from the run as stored now, not the snapshot the calling job loaded: one
    # convergence job runs every self-review subagent in turn, and a user re-pin
    # (office config --apply-routing) made meanwhile must reach the next reviewer.
    run = state.get_run(con, run["id"]) or run
    from office import dispatch as dispatch_mod
    dispatch_mod.release_recovered_cooldowns(con)  # a route benched until its quota reset returns once a probe reads headroom
    counted = routing.launch_counts(con)
    convergence = contract.is_convergence(run)
    limit = int((run.get("gates") or {}).get("environment_retry_max", 2)) if not convergence else 12
    rc = contract.of(run)
    producer = _producer_route(con, gate)
    history = review_attempts(con, gate["id"])
    attempts = [a for a in history if a["epoch"] == epoch]
    first = not attempts
    # A convergence run's review, and an integration review of any run, is re-dispatched once its chain is spent.
    redispatchable = (convergence or role == "integration_reviewer")
    recorded = [a for a in history if a["failure"]]
    # Excluded: the caller's and every recorded failure of the current chain (a walled harness included). A re-run goes
    # to the next eligible route: only a route that newly qualifies is tried, never a known failure again (a manual
    # `office review` may retry one). A redispatch starts a new chain once the last one exhausted every route, so the
    # routes (and harnesses) the exhausted chain failed on are eligible again: they may have recovered.
    excluded = set(exclude or []) | route_exclusions([a for a in history if chain_epoch <= a["epoch"] <= epoch])
    soft = set(prefer_not or [])
    failures = [a["failure"]["reason"] for a in recorded if a["failure"]["class"] != "invalid"]  # every chain's, for the summary
    # A user-pinned code reviewer (dispatch --review-as) replaces routing.
    # Independence is per agent: every reviewer is a fresh dispatch and session,
    # never the producer's, so the producer's model or family is not excluded.
    pinned = reviewer_pin(con, run, role, gate)
    role_dropped = None if pinned else stored_review_pin(con, run, role, gate)  # a pin this role's gate dropped
    # #958: a pinned route still in a quota or usage-limit cooldown is not launched into the same wall. The review moves
    # to the next eligible route with a notice. The pin stays on the task, so a later review checks it again.
    cooled_pin = _cooling_pin(con, run, pinned, role) if pinned else None
    if cooled_pin:
        pinned = None
    # The protected quota reserve binds a pinned route as it binds a routed one, for every reviewer role.
    reserved_pin = _reserve_blocked_pin(run, pinned, role) if pinned else None
    if reserved_pin:
        pinned = None
    # A pinned route that already failed this gate with a route failure (a quota or auth wall, model_not_found, a 402,
    # an empty reply) is not launched into the same failure again: the review moves to the next fallback with a notice.
    dropped_pin = _failed_pin(run, pinned, role, history) if pinned else None
    if dropped_pin:
        pinned = None
        # The failed attempt's full exclusions, so a harness-wide wall also rules out the rest of that harness.
        excluded |= {dropped_pin[0]} | route_exclusions([a for a in history if a["triple"] == dropped_pin[0]])
    profile_kind = kind or ("vision" if visual else "reviewer")
    capped = image_cap_exclusions(profile_kind, len(images or [])) if visual else set()
    # A pinned route whose harness caps the images one reviewer reads is not handed a bigger set: the same coverage
    # miss would follow (#1501). The review moves to the next eligible route with a notice; the pin stays on the task.
    capped_pin = None
    if pinned and f"harness:{pinned['as'].split('/', 1)[0].split('@', 1)[0]}" in capped:
        capped_pin = (pinned["as"], f"the pinned route {pinned['as']} cannot take {len(images or [])} screenshots "
                                    "(its harness's vision profile sets max_images below that)")
        pinned = None
    if capped:
        # A harness whose launch profile caps the images one reviewer reads does not take a bigger set (#1501).
        excluded |= capped
        if first:
            with db.transaction(con, run["id"]):
                state.emit(con, run, "review.image_cap", f"{gate.get('task_id') or gate.get('scope') or 'plan'} {role}: "
                           f"{len(images or [])} screenshots exceed the max_images of "
                           f"{', '.join(sorted(c.split(':', 1)[1] for c in capped))}; those harnesses are skipped",
                           task_id=gate.get("task_id"), payload={"gate": gate["id"], "screenshots": len(images or []),
                                                                 "excluded": sorted(capped)})
    if first and resume_from:
        resume, same_route = _reviewer_resume(con, run, resume_from, profile_kind, cwd, gate_id=gate["id"])
    else:
        resume, same_route = None, None
    if same_route and f"harness:{same_route.split('/', 1)[0].split('@', 1)[0]}" in capped:
        resume, same_route = None, None  # the resumed reviewer's harness cannot take this many images
    if pinned and same_route and routing.candidate_id(
            candidates.declared_decision(pinned["as"], flag="--review-as", role=role,
                                         config=state.pinned_config(run), run_id=run["id"])["candidate"]) != same_route:
        resume, same_route = None, None  # the pin names another reviewer than the one that would be resumed
    # (route, why) of the attempt the next route replaces: first the route this review was asked to start away from
    started_away = [r for r in [*(exclude or []), *(prefer_not or [])] if not r.startswith("harness:")]
    last_failed: tuple[str, str] | None = ((started_away[-1], "an earlier attempt on that route did not settle this review")
                                           if started_away and not pinned else None)
    if cooled_pin:
        last_failed = (cooled_pin[0], f"the pinned route {cooled_pin[0]} is in a cooldown until {cooled_pin[1][:16]}Z")
    elif reserved_pin:
        last_failed = (reserved_pin[0], f"the pinned route {reserved_pin[0]}: {reserved_pin[1]}")
    elif capped_pin:
        last_failed = capped_pin
    if role_dropped and not (cooled_pin or reserved_pin):
        last_failed = (role_dropped["as"], f"the pinned route {role_dropped['as']} cannot serve the {role}; routed normally")
    if recorded:
        last_failed = (recorded[-1]["triple"], recorded[-1]["failure"]["reason"])
    if dropped_pin:
        last_failed = (dropped_pin[0], f"the pinned route {dropped_pin[0]} failed on an earlier attempt of this review "
                                       f"({dropped_pin[1]}); the pin is dropped for this review")
    # A route whose launch pointer never landed (#790) runs once more, in a fresh session, before any fallback.
    last = attempts[-1] if attempts else None
    retry = last["triple"] if last and last["failure"] and last["failure"]["class"] == "pointer" else None
    if len(attempts) > limit:
        return _unavailable(con, convergence, gate, failures, cooled_pin), \
            ({"redispatch": True, "reason": "every eligible reviewer route failed",
              "dispatch_id": attempts[-1]["id"]} if redispatchable and not pinned else None)
    if retry and pinned:
        decision = candidates.declared_decision(pinned["as"], flag="--review-as", role=role,
                                                config=state.pinned_config(run), run_id=run["id"],
                                                scope=gate["id"], claim=True)
        decision["launch"] = {k: pinned[k] for k in ("cli", "external") if pinned.get(k)}
    elif retry:
        decision = candidates.route_role(con, state.pinned_config(run), run, role, task_id=gate.get("task_id"), exact=retry)
        if decision.get("status") != "selected":
            excluded.add(retry)
            decision = candidates.route_role(con, state.pinned_config(run), run, role, task_id=gate.get("task_id"),
                                             exclude=excluded | soft)
    elif first and same_route:
        decision = candidates.route_role(con, state.pinned_config(run), run, role, task_id=gate.get("task_id"),
                                         exact=same_route)
        if decision.get("status") != "selected":
            if resume:
                with db.transaction(con, run["id"]):
                    notify_fallback(con, run, resume["parent"], f"its route {same_route} cannot run now "
                                    f"({decision.get('status')})", None, gate_id=gate["id"])
            resume = None
            decision = candidates.route_role(con, state.pinned_config(run), run, role,
                                             task_id=gate.get("task_id"), exclude=excluded)
    elif pinned:
        decision = candidates.declared_decision(pinned["as"], flag="--review-as", role=role,
                                                config=state.pinned_config(run), run_id=run["id"],
                                                scope=gate["id"], claim=True)
        decision["launch"] = {k: pinned[k] for k in ("cli", "external") if pinned.get(k)}
    else:
        decision = candidates.route_role(con, state.pinned_config(run), run, role, task_id=gate.get("task_id"),
                                         exclude=excluded | soft)
        if decision.get("status") != "selected" and soft:
            soft = set()  # nothing else qualifies: the routes tried before may have recovered
            decision = candidates.route_role(con, state.pinned_config(run), run, role, task_id=gate.get("task_id"),
                                             exclude=excluded)
    if decision.get("status") != "selected" and role == "visual_reviewer" and not pinned:
        # A reviewer failure may leave the next preferred route unproven.
        # Prove further eligible candidates and immediately re-route within
        # this same gate; a failed/protected primary never ends the chain.
        from office import conformance
        conformance.ensure_vision_route(con, run, state.pinned_config(run), exclude=excluded | soft)
        decision = candidates.route_role(con, state.pinned_config(run), run, role,
                                         task_id=gate.get("task_id"), exclude=excluded | soft)
    if decision.get("status") != "selected":
        failures.append(f"no qualifying {role} route ({decision.get('status')})"
                        + (f"; {candidates.protected_quota_remedy(run, role, gate.get('task_id'))}"
                           if decision.get("status") == "protected_quota_would_be_consumed" else "")
                        + reviewer_route_rejections(decision))
        return _unavailable(con, convergence, gate, failures, cooled_pin), \
            ({"redispatch": True, "reason": failures[-1], "dispatch_id": attempts[-1]["id"] if attempts else None}
             if redispatchable and not pinned else None)
    cand = decision["candidate"]
    triple = routing.candidate_id(cand)
    with db.transaction(con, run["id"], rules=(storage_rules.ROUTE_CONCURRENCY,)):
        # The gate may have closed since this attempt was queued (a re-pin superseded it, #1516): no reviewer launches
        # into it and it is never set back to running.
        closed = con.execute("SELECT status FROM gates WHERE id=? AND status NOT IN ('queued', 'running')",
                             (gate["id"],)).fetchone()
        if closed is None and plan_review and convergence:
            # A newer plan revision may have got its own review since this job started: the older one launches nothing.
            from office import plans
            newer = plans.newer_review(con, run, gate)
            if newer:
                plans.supersede_review(con, run, gate, newer)
                closed = {"status": "stale"}
        full = closed is None and routing.filled_since(con, cand, counted)
        if closed is None and not full:
            dispatch_id = _reviewer_dispatch(con, run, gate, role, decision, epoch=epoch)
            con.execute("UPDATE gates SET status='running', route=?, route_json=?, started_at=COALESCE(started_at, ?) "
                        "WHERE id=? AND status IN ('queued', 'running')",
                        (triple, dumps(decision.get("selection_disclosure")), now_iso(), gate["id"]))
    if closed is not None:
        return None, {"closed": closed["status"]}
    if full:  # other dispatches took the route's last room since it was selected: select again
        return _review_attempt(con, run, gate, role, brief, cwd=cwd, plan_review=plan_review, visual=visual, images=images,
                               include_dirs=include_dirs, exclude=exclude, kind=kind, resume_from=resume_from,
                               prefer_not=prefer_not, epoch=epoch, chain_epoch=chain_epoch, supervise=supervise,
                               resumed_brief=resumed_brief)
    with db.transaction(con, run["id"], rules=(storage_rules.ROUTE_CONCURRENCY,)):
        from office import dispatch as dispatch_budget
        dispatch_budget.note_daily_budget(con, run, cand, task_id=gate.get("task_id"))
        if last_failed and last_failed[0] != triple:
            review_route_notice(con, run, gate, role, last_failed[0], triple, last_failed[1], dispatch_id=dispatch_id)
        elif not last_failed and not pinned and (skipped := _skipped_primary(decision, cand)):
            review_route_notice(con, run, gate, role, skipped[0], triple, skipped[1], dispatch_id=dispatch_id,
                                skip_class=skipped[2])
        if pinned and not gate.get("task_id") and len(tids := _gate_task_ids(con, run, gate)) > 1 \
                and (uncovered := uncovered_pin_tasks(con, run, tids, pinned)):
            review_route_notice(con, run, gate, role, pinned["as"], triple,
                                f"the pin covers only some tasks of {gate.get('scope')}; no pin on {', '.join(uncovered)}",
                                dispatch_id=dispatch_id, kind="pin-partial")
    ddir = paths.run_dir(run["id"]) / "dispatches" / dispatch_id
    ddir.mkdir(parents=True, exist_ok=True)
    output = ddir / "reply.txt"
    from office import dispatch as dispatch_mod
    d = state.get_dispatch(con, dispatch_id)
    _record_reviewer_packet(con, run, gate, role, d, ddir, epoch=epoch)
    launch_form = decision.get("launch") or {}
    if resume:
        # The resumed reviewer continues its parent's session: it records that
        # id, so the next RECHECK round can resume it again.
        with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
            con.execute("UPDATE dispatches SET resumed_from=?, session_id=COALESCE(session_id, ?) WHERE id=?",
                        (resume["parent"], resume["session_id"], dispatch_id))
    guard = _worktree_guard(d, profile_kind, cwd)
    # A guarded reviewer reviews a detached snapshot of the reviewed commit, so an edit another process makes
    # to the shared task worktree meanwhile is not the reviewer's write. The snapshot is removed once the review is
    # settled.
    snapshot = (_review_snapshot(cwd, ddir / "snapshot") or _evidence_copy(cwd, ddir / "snapshot")) if guard else None
    short = None
    if resume and resumed_brief and not (pinned or cooled_pin or reserved_pin or dropped_pin or capped or role_dropped) \
            and _continues(con, run, resume, resumed_brief[0], profile_kind):
        short = resumed_brief[1]
    if snapshot:
        # The reviewer reads only the snapshot: a path in its brief, its include dirs or its images that names the
        # shared checkout would let a concurrent edit there reach the review.
        brief = _retarget_text(brief, cwd, snapshot)
        short = short and _retarget_text(short, cwd, snapshot)
        include_dirs = [_retarget_path(p, cwd, snapshot) for p in include_dirs] if include_dirs else include_dirs
        images = [_retarget_path(p, cwd, snapshot) for p in images] if images else images
    # What the reviewer is shown, after any retargeting, with its startup canary first (#1516).
    _write_brief(ddir, brief, short)
    if guard and not snapshot:
        # This harness has no read-only sandbox: the snapshot is its only isolation, so it never runs in the shared
        # checkout (an edit another process makes there would pass for the reviewer's write). The attempt fails and
        # the next route runs.
        reason = (f"{triple}: no isolated snapshot of the reviewed commit could be created, and a reviewer on a "
                  "harness with no read-only sandbox does not run in the shared worktree")
        with db.transaction(con, run["id"]):
            dispatch_mod._end_failed_dispatch(con, run, dispatch_id, "launch_failed")
            con.execute("UPDATE leases SET released_at=? WHERE id=? AND released_at IS NULL AND revoked_at IS NULL",
                        (now_iso(), d.get("lease_id")))
            _record_failure(con, gate, dispatch_id, "snapshot", reason)
        if pinned:
            return _unavailable(con, convergence, gate, [*failures, reason], cooled_pin), None
        return None, {"reason": reason, "dispatch_id": dispatch_id}
    # A job launches the reviewer and ends: a `review_supervise` job settles it once it ends.
    detach = supervise
    launched = False
    try:
        if snapshot:
            guard = _worktree_guard(d, profile_kind, snapshot)
        before = guard(None) if guard else None
        attempt = _Attempt(run=run, gate=gate, role=role, plan_review=plan_review, visual=visual, profile_kind=profile_kind,
                           screenshots=[Path(i).name for i in images or []], triple=triple, dispatch_id=dispatch_id,
                           pinned=bool(pinned), cooled_pin=cooled_pin, failures=failures, attempts=attempts,
                           producer=producer, ddir=ddir, drop_cwd=cwd)
        if detach:
            atomic_write_json(ddir / ATTEMPT_FILE, {**attempt.persisted(), "snapshot": str(snapshot) if snapshot else None,
                                                    "before": before, "repo": run["repo_root"]})
        dispatch_mod.launch(run, d, profile_kind, ddir, cwd=snapshot or cwd, wait=not detach, output=output,
                            images=images, include_dirs=include_dirs, cli=launch_form.get("cli"),
                            external=bool(launch_form.get("external")), resume=resume,
                            before_wait=lambda: await_canary(con, run, dispatch_id, ddir))
        launched = True
    finally:
        if snapshot and not launched:  # once launched, its settle fingerprints the snapshot and then removes it
            _drop_review_snapshot(cwd, snapshot)
    if detach:
        return None, {"launched": dispatch_id}
    return _settle_review(con, attempt, guard=guard, before=before, snapshot=snapshot)


def _continues(con, run: dict, resume: dict, prior: str, profile_kind: str) -> bool:
    """Whether `resume` really continues the session of reviewer `prior`: a recorded session, resumed directly or
    through resumes that each did continue theirs, on a harness whose pane takes a resume (#1719)."""
    from office import adapters
    if not resume.get("session_id"):
        return False
    dispatch_id = resume["parent"]
    parent = state.get_dispatch(con, dispatch_id) or {}
    adapter = adapters.load_all().get(parent.get("adapter_id") or parent.get("harness") or "")
    if adapters.pane_hosts_supervisor(adapter, profile_kind):  # such a pane runs the headless form, never the resume
        return False
    while dispatch_id and dispatch_id != prior:
        if started_fresh(run, dispatch_id):
            return False
        dispatch_id = (state.get_dispatch(con, dispatch_id) or {}).get("resumed_from")
    return bool(dispatch_id)


def _write_brief(ddir: Path, brief: str, short: str | None) -> None:
    """Write the reviewer's brief.md: `brief`, or `short` with `brief` saved beside it and named right after the
    ROLE line. Any error on the way to the short one leaves the full one (#1719)."""
    if short:
        full = ddir / FULL_BRIEF_FILE
        try:
            full.write_text(brief, encoding="utf-8")
            role, _, rest = short.partition("\n")
            (ddir / "brief.md").write_text(canary_brief(ddir, (
                f"{role}\nIf this session does not already hold your review of an earlier commit of this work, read "
                f"{full} in full before anything else and review from it: you are not the reviewer the text below is "
                f"written for.\n{rest}")), encoding="utf-8")
            return
        except Exception:
            with contextlib.suppress(OSError):
                full.unlink()
    (ddir / "brief.md").write_text(canary_brief(ddir, brief), encoding="utf-8")


def started_fresh(run: dict, dispatch_id: str) -> bool:
    """Whether a dispatch meant to resume a session started a new one (its pane never came up)."""
    return bool(_launch_spec_file(paths.run_dir(run["id"]) / "dispatches" / dispatch_id / "launch.json")
                .get("headless_fresh"))


def read_short_brief(con, run: dict, dispatch_id: str) -> bool:
    """Whether reviewer `dispatch_id` really continued the session its short brief was written for (#1719). One left
    for a person to start cannot be told from a fresh session."""
    if not (paths.run_dir(run["id"]) / "dispatches" / dispatch_id / FULL_BRIEF_FILE).is_file():
        return False
    d = state.get_dispatch(con, dispatch_id) or {}
    return d.get("launcher") != "external" and not started_fresh(run, dispatch_id)


@dataclass
class _Attempt:
    """What settling one reviewer dispatch needs, whether the launching call or a later `review_supervise` job settles it."""
    run: dict
    gate: dict
    role: str
    plan_review: bool
    visual: bool
    profile_kind: str
    screenshots: list[str]
    triple: str
    dispatch_id: str
    pinned: bool
    cooled_pin: tuple | list | None
    failures: list[str]
    attempts: list[dict]
    producer: str | None
    ddir: Path
    drop_cwd: Path

    def persisted(self) -> dict:
        """The part a settling job cannot recompute: what the route decided before the reviewer ran (a pin that began to
        cool because this very attempt failed must still read as pinned)."""
        return {"role": self.role, "plan_review": self.plan_review, "visual": self.visual,
                "profile_kind": self.profile_kind, "screenshots": self.screenshots, "triple": self.triple,
                "pinned": self.pinned, "cooled_pin": list(self.cooled_pin) if self.cooled_pin else None,
                "failures": self.failures, "producer": self.producer}


def _attempt_from_record(con, run: dict, gate: dict, dispatch_id: str) -> tuple[_Attempt, dict] | None:
    """The attempt a launched reviewer dispatch recorded for its settling job, with the raw record, or None."""
    ddir = paths.run_dir(run["id"]) / "dispatches" / dispatch_id
    try:
        rec = json.loads((ddir / ATTEMPT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("role") is None:
        return None
    history = review_attempts(con, gate["id"])
    me = next((a for a in history if a["id"] == dispatch_id), None)
    attempts = [a for a in history if me and a["epoch"] == me["epoch"] and a["id"] != dispatch_id]
    return _Attempt(run=state.get_run(con, run["id"]) or run, gate=gate, role=rec["role"], plan_review=bool(rec["plan_review"]),
                    visual=bool(rec["visual"]), profile_kind=rec["profile_kind"], screenshots=list(rec.get("screenshots") or []),
                    triple=rec["triple"], dispatch_id=dispatch_id, pinned=bool(rec.get("pinned")),
                    cooled_pin=tuple(rec["cooled_pin"]) if rec.get("cooled_pin") else None,
                    failures=list(rec.get("failures") or []), attempts=attempts, producer=rec.get("producer"), ddir=ddir,
                    drop_cwd=Path(rec.get("repo") or run["repo_root"])), rec


def settle_review(con, run: dict, gate: dict, dispatch_id: str) -> tuple[dict | None, dict | None]:
    """Record the end of a launched reviewer dispatch: its outcome, or the step that follows a failed attempt (the same
    pair `_review_attempt` returns). The settling half of an attempt a job launched without waiting."""
    found = _attempt_from_record(con, run, gate, dispatch_id)
    if found is None:
        raise Refused("review-attempt-missing", f"reviewer dispatch {dispatch_id} left no launch record to settle from")
    attempt, rec = found
    d = state.get_dispatch(con, dispatch_id)
    snapshot = Path(rec["snapshot"]) if rec.get("snapshot") else None
    if "changed" in rec:
        # An earlier settle took the guard's verdict and dropped the snapshot before it died: that verdict stands, and a
        # fingerprint of the removed snapshot would read as a change.
        guard, before = (lambda _before, changed=rec["changed"]: changed), None
    else:
        guard, before = (_worktree_guard(d, attempt.profile_kind, snapshot) if snapshot else None), rec.get("before")
    return _settle_review(con, attempt, guard=guard, before=before, snapshot=snapshot)


def _record_guard_result(ddir: Path, changed) -> None:
    """Keep the guard's verdict on the launch record before the snapshot it judged is removed, for a settle that retries."""
    path = ddir / ATTEMPT_FILE
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        atomic_write_json(path, {**rec, "changed": changed})
    except (OSError, ValueError):
        pass


def _settle_review(con, a: _Attempt, *, guard, before, snapshot: Path | None) -> tuple[dict | None, dict | None]:
    """The reviewer dispatch has ended: read what it left and return (outcome, step) as `_review_attempt` does."""
    from office import dispatch as dispatch_mod
    run, gate, role, triple, dispatch_id, ddir = a.run, a.gate, a.role, a.triple, a.dispatch_id, a.ddir
    plan_review, visual, producer, pinned, cooled_pin = a.plan_review, a.visual, a.producer, a.pinned, a.cooled_pin
    failures, attempts, screenshots = a.failures, a.attempts, a.screenshots
    convergence = contract.is_convergence(run)
    rc = contract.of(run)
    output = ddir / "reply.txt"
    try:
        d = state.get_dispatch(con, dispatch_id)
        with db.transaction(con, run["id"]):
            con.execute("UPDATE leases SET released_at=? WHERE id=? AND released_at IS NULL AND revoked_at IS NULL",
                        (now_iso(), d.get("lease_id")))
        with contextlib.suppress(Exception):  # a session probe never costs a review its reply
            dispatch_mod.backfill_session(con, run, d)
            d = state.get_dispatch(con, dispatch_id)
        if dispatch_mod.was_revoked(con, d):
            # The orchestrator stopped this reviewer on purpose (#1007): not a route failure, no fallback, no demotion,
            # nothing recorded against its route, so it stays eligible.
            summary = f"{triple}: revoked by the orchestrator; no fallback route was taken"
            return reviewer_outcome(convergence, "revoked", summary=summary, route=triple, dispatch_id=dispatch_id,
                                    producer_route=producer), None
        _note_headless_reviewer(con, run, d, a.profile_kind)
        changed = guard(before) if guard else None
        if snapshot and (ddir / ATTEMPT_FILE).is_file():
            _record_guard_result(ddir, changed)
    finally:
        if snapshot:
            _drop_review_snapshot(a.drop_cwd, snapshot)

    def failed(cls: str, reason: str, **kw) -> tuple[dict | None, dict]:
        """This attempt did not settle the review: record why on its dispatch, then the next route runs (a pinned
        reviewer never substitutes another: the review ends unavailable)."""
        with db.transaction(con, run["id"]):
            _record_failure(con, gate, dispatch_id, cls, reason, **kw)
        if pinned:
            return _unavailable(con, convergence, gate, [*failures, reason], cooled_pin), None
        return None, {"reason": reason, "dispatch_id": dispatch_id}

    if changed:
        # A reviewer on a harness without a read-only sandbox touched the worktree: its verdict is not
        # trusted. The route is degraded and the chain moves on; a pinned reviewer ends the gate.
        reason = (f"{triple}: degraded, the worktree changed during the review ({changed}); the check ran on "
                  "the reviewer's own snapshot, so the reviewer made the change")
        dispatch_mod.reclaim_pane(run, dispatch_id)
        with db.transaction(con, run["id"]):
            state.emit(con, run, "review.worktree_changed", f"{gate.get('task_id') or gate.get('scope') or 'plan'} "
                       f"{role} {dispatch_id} on {triple}: {changed}", task_id=gate.get("task_id"),
                       dispatch_id=dispatch_id, payload={"route": triple, "gate": gate["id"], "changed": changed})
        return failed("degraded", reason)
    text = _strip_canary(_reply_text(d, ddir, output), ddir)
    parsed = review_parse.parse(_last_block(text), plan_review=plan_review, visual=visual, contract=rc,
                                screenshots=screenshots if visual else None)
    wrote_file = output.is_file() and output.stat().st_size > 0
    pane_terminal_status = _reviewer_pane_terminal_without_reply(d, output)
    # Wall signatures come from the harness log, never from the review
    # itself (a review of quota code must not read as a quota wall).
    log_text = "" if wrote_file else _log_text(d, ddir)
    # A pane agent prints its quota wall only in the pane. Read before any re-prompt, so a walled
    # reviewer moves to another harness at once instead of minutes later (run 12922516, 2026-11-02).
    pane_wall = None if wrote_file else _pane_quota_wall(d, ddir)
    launch_failed = ((d.get("terminal_classification") != "success" or pane_terminal_status) and not wrote_file) \
        or _quota_signature(log_text) or _auth_signature(log_text) or bool(pane_wall)
    def pointer_retry() -> tuple[None, dict] | None:
        """T1 recorded that this reviewer's brief pointer never reached its agent (#790): the route is not at fault, so
        it runs once more, in a fresh session, before any fallback route is taken. Once per route and gate."""
        if pointer_retried_on(attempts, triple) or not _launch_spec(ddir).get("retry_same_route"):
            return None
        with db.transaction(con, run["id"]):
            state.emit(con, run, "review.retry_same_route", f"{gate.get('task_id') or gate.get('scope') or 'plan'} "
                       f"{role} {dispatch_id}: its brief pointer never landed; re-running once on the same route "
                       f"{triple} before any fallback", task_id=gate.get("task_id"), dispatch_id=dispatch_id,
                       payload={"route": triple, "gate": gate["id"]})
            _record_failure(con, gate, dispatch_id, "pointer", f"{triple}: launch pointer never landed", count=False)
        return None, {"reason": f"{triple}: launch pointer never landed", "dispatch_id": dispatch_id}

    canary = _canary_failure(ddir)
    if canary:
        # The reviewer never acknowledged its brief (#1516): it never started, so the route failed to launch and the
        # next one runs at once, after the one same-route retry a held brief pointer gets. Nothing is re-prompted.
        dispatch_mod.reclaim_pane(run, dispatch_id)
        sample = _canary_sample(ddir)
        if convergence and sample.get("busy_at_timeout") is True:
            # Independent review is still required. Do not spend another route just because the host was busy.
            # Affirmative provider quota/auth evidence still wins over the local load observation.
            auth = _auth_signature(log_text) or _auth_signature(_saved_tail(ddir))
            if auth:
                return failed("wall", canary + " [auth]", harness_wide=True)
            quota, evidence = _record_quota_wall(con, run, dispatch_id, ddir,
                                                 known=bool(pane_wall) or _quota_signature(log_text))
            if quota:
                return failed("wall", canary + _quota_tag(quota, evidence), harness_wide=True)
            summary = (f"{canary}; no route cooldown or fallback; run office resume once load drops to retry the "
                       "independent review")
            with db.transaction(con, run["id"]):
                state.emit(con, run, "review.canary_deferred", summary, task_id=gate.get("task_id"),
                           dispatch_id=dispatch_id, payload={"route": triple, "gate": gate["id"], **sample})
            return reviewer_outcome(convergence, "deferred", summary=summary, route=triple,
                                    dispatch_id=dispatch_id, env_failures=len(failures) if convergence else None), None
        if (retried := pointer_retry()):
            return retried
        # A reviewer that never started on a harness whose quota is OUT hit the wall silently (#1606).
        quota, evidence = _record_quota_wall(con, run, dispatch_id, ddir)
        return failed("wall" if quota else "launch", canary + _quota_tag(quota, evidence), harness_wide=quota)
    if not launch_failed and (text.strip() or wrote_file) and (late := unacked_at_end(run, d, ddir)):
        # No verdict is accepted without the brief's nonce (#1516): a reviewer that left a reply, readable or not, but
        # never acknowledged its brief failed to launch, so the next route runs and nothing is re-prompted. One that
        # left nothing at all falls under the empty-reply rule below.
        with db.transaction(con, run["id"]):
            state.emit(con, run, "review.canary_failed", f"{gate.get('task_id') or gate.get('scope') or 'plan'} {role} "
                       f"{dispatch_id}: {late}; the next reviewer route runs", task_id=gate.get("task_id"),
                       dispatch_id=dispatch_id, payload={"route": triple, "gate": gate["id"], "at_end": True,
                                **_canary_sample(ddir), **_tail_payload(_persist_canary_tail(d, ddir))})
        dispatch_mod.reclaim_pane(run, dispatch_id)
        return pointer_retry() or failed("launch", late)
    if not parsed.valid and not launch_failed and not text.strip() and not wrote_file:
        # The reviewer ended with no reply file and no reply text (#1516): it never worked (a brief it could not read,
        # a startup dialog, a quota wall the harness did not report). That is a failed launch: no re-prompt goes to
        # the ended session and the next route runs, for every harness and every contract.
        with db.transaction(con, run["id"]):
            state.emit(con, run, "review.empty_reply", f"{gate.get('task_id') or gate.get('scope') or 'plan'} {role} "
                       f"{dispatch_id} on {triple} ended: {d.get('terminal_classification')} with an empty reply: "
                       "no reply file was written", task_id=gate.get("task_id"), dispatch_id=dispatch_id,
                       payload={"route": triple, "gate": gate["id"], "classification": d.get("terminal_classification")})
        dispatch_mod.reclaim_pane(run, dispatch_id)
        if (retried := pointer_retry()):
            return retried
        log_text = _log_text(state.get_dispatch(con, dispatch_id), ddir, pane=True)
        wall = "quota" if _quota_signature(log_text) else "auth" if _auth_signature(log_text) else None
        quota, evidence = (False, None) if wall == "auth" else _record_quota_wall(con, run, dispatch_id, ddir,
                                                                                 known=wall == "quota")
        # Only a recognised quota or auth wall (or the quota probe reading OUT), or a second silent route on the same
        # harness, rules out the whole harness; one empty session drops only its own route.
        repeated = any(a.get("harness") == d.get("harness") and (a.get("failure") or {}).get("class") == "silent"
                       for a in attempts if a.get("id") != dispatch_id)
        return failed("silent", f"{triple}: no reply, the session ended with an empty reply and was not re-prompted"
                      + (" [auth]" if wall == "auth" else _quota_tag(quota, evidence)),
                      harness_wide=bool(wall) or quota or repeated)
    if not parsed.valid and not launch_failed:
        # The reviewer wrote a reply that is missing its parts or unparseable. Its work is not discarded and no other
        # reviewer is substituted: the same session is asked to rewrite the file with the exact errors (R11). Results
        # come only from the file (R13), never from pane or transcript text.
        # Read before re-prompting: the loop moves an unreadable reply aside to reply.invalid-N.txt,
        # and a headless reply may have come from the harness log rather than the file (#399).
        replied = bool(text.strip())
        text, parsed, attention = _reprompt_until_valid(con, run, d, ddir, output, parsed,
                                                        plan_review=plan_review, visual=visual,
                                                        screenshots=screenshots if visual else None)
        if attention and replied and parsed.coverage_only and convergence and not pinned:
            # A full verdict that left screenshots undescribed (#1501: Hydrogen low described 14 of 332). The same route
            # given the same images fails the same way, so the next route runs instead of a same-route redispatch.
            total = len(screenshots or [])
            reason = (f"{triple}: its reply described {total - len(parsed.missing_observations)} of {total} screenshots "
                      f"({'; '.join(parsed.errors[:1])})")
            with db.transaction(con, run["id"]):
                state.emit(con, run, "review.coverage_miss", f"{gate.get('task_id') or gate.get('scope') or 'plan'} "
                           f"{role} {dispatch_id}: {reason}; the next reviewer route runs", task_id=gate.get("task_id"),
                           dispatch_id=dispatch_id, payload={"route": triple, "gate": gate["id"], "screenshots": total,
                                                             "missing": len(parsed.missing_observations)})
            dispatch_mod.reclaim_pane(run, dispatch_id)
            return failed("coverage", reason, environment=False, count=False)
        if attention:
            with db.transaction(con, run["id"]):
                state.record_evidence(con, run["id"], "review_output", output if output.is_file() else None,
                                      task_id=gate.get("task_id"), revision_id=gate.get("revision_id"),
                                      gate_id=gate["id"], meta={"route": triple, "exit": d.get("exit_code")},
                                      digest=sha256_bytes(text.encode()))
                if convergence and not pinned:
                    _record_failure(con, gate, dispatch_id, "invalid", attention, environment=False, count=False)
            outcome = reviewer_outcome(convergence, "invalid", summary=attention, route=triple, dispatch_id=dispatch_id,
                                       producer_route=producer)
            return outcome, ({"redispatch": True, "reason": attention, "dispatch_id": dispatch_id}
                             if convergence and not pinned else None)
        d = state.get_dispatch(con, dispatch_id)
    if parsed.valid and text and not (output.is_file() and output.stat().st_size):
        # The reply came from the headless harness's stdout log (no reply
        # file and no `-o` to write one, #399). Keep it as the reply file:
        # later steps (an INTAKE_GAP's decision) re-read the evidence path.
        output.write_text(text, encoding="utf-8")
    with db.transaction(con, run["id"]):
        state.record_evidence(con, run["id"], "review_output", output if output.is_file() else None,
                              task_id=gate.get("task_id"), revision_id=gate.get("revision_id"), gate_id=gate["id"],
                              meta={"route": triple, "exit": d.get("exit_code")},
                              digest=sha256_bytes(text.encode()))
    if parsed.valid:
        # A valid reply file is the result, whatever the exit classification.
        # The reviewer is done: snapshot and close its pane (R1).
        dispatch_mod.reclaim_pane(run, dispatch_id)
        return reviewer_outcome(convergence, "completed" if parsed.verdict or not convergence else "evidence_blocked",
                                summary=f"{parsed.verdict or parsed.evidence_status} by {triple}", parsed=parsed,
                                route=triple, dispatch_id=dispatch_id, producer_route=producer,
                                env_failures=len(failures) if convergence else None), None
    # Only a launch failure reaches here: the agent never produced a reply
    # (never started, died first, or hit an auth or quota wall). That is the
    # one case where another route is substituted.
    log_text = _log_text(d, ddir)
    reason = f"{triple}: exit {d.get('exit_code')} ({d.get('terminal_classification')}) with no reply"
    if pane_terminal_status:
        reason += f" (Herdr pane status {pane_terminal_status})"
    wall = "quota" if pane_wall or _quota_signature(log_text) else "auth" if _auth_signature(log_text) else None
    if wall == "auth":
        reason += " [auth]"
    else:
        quota, evidence = _record_quota_wall(con, run, dispatch_id, ddir, known=wall == "quota")
        wall = "quota" if quota else None
        reason += _quota_tag(quota, pane_wall or evidence)
    return failed("wall" if wall else "launch", reason, harness_wide=bool(wall))


def _quota_tag(quota: bool, evidence: str | None) -> str:
    return f" [quota: {evidence}]" if quota and evidence else " [quota]" if quota else ""


def _saved_tail(ddir: Path) -> str:
    """The pane text kept for a failed reviewer: its canary tail, else the pane tail a log read saved."""
    for name in (CANARY_TAIL, "pane-tail.txt"):
        with contextlib.suppress(OSError):
            return (ddir / name).read_text(encoding="utf-8", errors="replace")[-CANARY_TAIL_BYTES:]
    return ""


def _record_quota_wall(con, run: dict, dispatch_id: str, ddir: Path, *, known: bool = False) -> tuple[bool, str | None]:
    """Whether this reviewer's silent failure (no reply, or a canary it never acknowledged) was a quota wall, and its
    evidence (#1606): a wall line in its log or saved pane text, or its harness's quota probe reading OUT. `known` is a
    wall the caller already read. A wall benches the route (the next dispatch on any run skips it) until the probe's
    reset time while it reads OUT, else for the cooldown ttl."""
    from office import dispatch as dispatch_mod
    d = state.get_dispatch(con, dispatch_id)
    found = dispatch_mod.silent_quota_wall(run, d, tail=_saved_tail(ddir))
    if not found and not known:
        return False, None
    with db.transaction(con, run["id"], rules=(storage_rules.ROUTE_COOLDOWNS,)):
        dispatch_mod._record_route_cooldown(con, run, d, reset=found[1] if found else None)
    return True, found[0] if found else None


def _persist_canary_tail(d: dict, ddir: Path) -> Path | None:
    """Write the last pane/log lines of a reviewer that failed its canary to `canary-tail.txt` in its dispatch dir,
    bounded, so the cause outlives the pane (#1606). Call before the pane is reclaimed. Best effort."""
    with contextlib.suppress(Exception):
        lines = [ln.rstrip() for ln in _log_text(d, ddir, pane=True).splitlines() if ln.strip()]
        body = "\n".join(lines[-CANARY_TAIL_LINES:])[-CANARY_TAIL_BYTES:]
        if body:
            (ddir / CANARY_TAIL).write_text(body + "\n", encoding="utf-8")
            return ddir / CANARY_TAIL
    return None


def _tail_payload(path: Path | None) -> dict:
    return {"tail": str(path)} if path else {}


def pointer_retried_on(attempts: list[dict], triple: str) -> bool:
    """Whether an earlier attempt on `triple` already took the one same-route retry for a launch pointer that never landed."""
    return any(a["triple"] == triple and a["failure"] and a["failure"]["class"] == "pointer" for a in attempts)


def _review_snapshot(cwd: Path, dest: Path) -> Path | None:
    """A detached worktree of `cwd`'s HEAD at `dest`, or None when it cannot be made (a guarded reviewer's attempt
    then fails: it never runs in `cwd` itself)."""
    try:
        if dest.exists():
            _drop_review_snapshot(cwd, dest)
        proc = subprocess.run(["git", "-C", str(cwd), "worktree", "add", "--detach", "--force", str(dest), "HEAD"],
                              capture_output=True, text=True, encoding="utf-8")
    except OSError:
        return None
    return dest if proc.returncode == 0 else None


def _evidence_copy(cwd: Path, dest: Path) -> Path | None:
    """A plain copy of `cwd` at `dest` when it is a directory of evidence (a visual review's captures) and no checkout,
    else None: a checkout whose snapshot could not be made is never copied around the failure."""
    try:
        if not Path(cwd).is_dir() or subprocess.run(["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
                                                     capture_output=True, text=True, encoding="utf-8").returncode == 0:
            return None
        portable.rmtree(dest, ignore_errors=True)
        shutil.copytree(cwd, dest)
        return dest
    except OSError:
        portable.rmtree(dest, ignore_errors=True)  # a copy that stopped half way is no snapshot
        return None


def _retarget_path(path: Path, cwd: Path, snapshot: Path) -> Path:
    """`path` as it sits in `snapshot` when it is `cwd` or lies under it, else unchanged."""
    try:
        return snapshot / Path(path).relative_to(cwd)
    except ValueError:
        return Path(path)


def _retarget_text(text: str, cwd: Path, snapshot: Path) -> str:
    """`text` with every path of the checkout `cwd` (and of anything under it) naming `snapshot` instead."""
    return re.sub(re.escape(str(cwd)) + r"(?![\w\-]|\.\w)", lambda _m: str(snapshot), text)


def _snapshot_paths(brief: str, include_dirs: list[Path] | None, cwd: Path, snapshot: Path) -> tuple[str, list[Path] | None]:
    """A guarded review's brief and include dirs pointed at its snapshot: paths of the shared checkout `cwd` move to
    `snapshot`, so the reviewer cannot read the concurrently mutable checkout. Directories outside it are kept."""
    return (_retarget_text(brief, cwd, snapshot),
            None if include_dirs is None else [_retarget_path(i, cwd, snapshot) for i in include_dirs])


def _drop_review_snapshot(cwd: Path, snapshot: Path) -> None:
    with contextlib.suppress(OSError):
        subprocess.run(["git", "-C", str(cwd), "worktree", "remove", "--force", str(snapshot)],
                       capture_output=True, text=True, encoding="utf-8")
    portable.rmtree(snapshot, ignore_errors=True)
    with contextlib.suppress(OSError):
        subprocess.run(["git", "-C", str(cwd), "worktree", "prune"], capture_output=True, text=True, encoding="utf-8")


def _worktree_guard(d: dict, profile_kind: str, cwd: Path):
    """For a reviewer profile that declares `verify_worktree_unchanged` (a harness with no read-only
    sandbox), return `guard(before) -> dict | str | None`: `guard(None)` takes the fingerprint (HEAD,
    tracked diff, status, untracked file contents) and `guard(before)` returns the names of what changed,
    or None. Returns None when the profile does not ask for the check. Gitignored files and `.git/` are
    not fingerprinted (caches and build outputs change outside the reviewer); the harness's read-only
    mode is the write barrier for them. Untracked bytecode under `__pycache__/` and untracked files under tool
    caches (`.pytest_cache`, ...) are skipped too, gitignored or not: a reviewer that imports a module leaves
    bytecode behind without editing the code under review (#1182). A sourceless `*.pyc` elsewhere still counts."""
    from office import adapters
    adapter = adapters.load_all().get(d.get("adapter_id") or d.get("harness") or "")
    if not (adapters.profile(adapter or {}, profile_kind) or {}).get("verify_worktree_unchanged"):
        return None

    def git(*args: str) -> str:
        try:
            proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8")
        except OSError as exc:
            return f"unverifiable: {exc}"
        return f"unverifiable: git exited {proc.returncode}" if proc.returncode else proc.stdout

    def fingerprint() -> dict:
        untracked = sha256_bytes(b"".join(
            name.encode() + b"\0" + _file_digest(Path(cwd) / name).encode()
            for name in sorted(git("ls-files", "--others", "--exclude-standard", "-z").split("\0"))
            if name and not _is_cache_path(name)))
        status = "\0".join(entry for entry in git("status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
                           if not (entry.startswith("?? ") and _is_cache_path(entry[3:])))
        return {"HEAD": git("rev-parse", "HEAD").strip(),
                "tracked diff": sha256_bytes(git("diff", "HEAD", "--binary").encode()),
                "status": sha256_bytes(status.encode()),
                "untracked files": untracked}

    def guard(before: dict | None):
        now = fingerprint()
        if before is None:
            return now
        if str(now["HEAD"]).startswith("unverifiable") or str(before["HEAD"]).startswith("unverifiable"):
            return "the worktree could not be fingerprinted (not a git checkout or git failed), so the review cannot be trusted"
        return ", ".join(k for k in now if now[k] != before[k]) or None
    return guard


# Untracked caches the reviewer guard ignores (#1182); tracked files are always fingerprinted. Bytecode counts only
# as `__pycache__/<module>.<tag>.pyc` (PEP 3147): a sourceless `evil.pyc` beside the code is importable and counts.
# The tool caches hold data no import path reaches (their names start with a dot).
_TOOL_CACHE_DIRS = frozenset({".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis"})


def _is_cache_path(name: str) -> bool:
    parts = name.split("/")
    if _TOOL_CACHE_DIRS.intersection(parts[:-1]):
        return True
    return len(parts) >= 2 and parts[-2] == "__pycache__" and parts[-1].endswith(".pyc")


def _file_digest(path: Path) -> str:
    try:
        return sha256_bytes(path.read_bytes())
    except OSError:
        return "unreadable"


def _reviewer_pane_terminal_without_reply(d: dict, output: Path) -> str | None:
    """Return an adapter-declared terminal Herdr status when its reply is absent."""
    if (output.is_file() and output.stat().st_size) or d.get("launcher") != "herdr":
        return None
    from office import adapters, dispatch as dispatch_mod
    adapter = adapters.load_all().get(d.get("adapter_id") or d.get("harness") or "")
    statuses = adapters.terminal_statuses_without_reply(adapter, "reviewer")
    if not statuses:
        return None
    sample = dispatch_mod._herdr_agent_sample(dispatch_mod.herdr_agent_name(d["id"]))
    status = sample.get("status") if isinstance(sample, dict) else None
    if isinstance(status, str) and status in statuses and sample.get("busy") is False \
            and sample.get("text_busy") is False:
        return status
    return None


def _launch_spec(ddir: Path) -> dict:
    """The dispatch's recorded launch evidence (launch.json); empty when it was never written."""
    try:
        spec = json.loads((ddir / "launch.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return spec if isinstance(spec, dict) else {}


def _skipped_primary(decision: dict, chosen: dict) -> tuple[str, str, str] | None:
    """(route, why, skip_class) when routing passed over the review's preferred primary route for `chosen`: the first
    preferred_seed entry matched a candidate that selection rejected (quota cooldown, trust, capability) and
    `chosen` is not that entry's route. skip_class is "quota-auth" for a quota or auth rejection, else "other"."""
    seed = ((decision.get("request") or {}).get("preferred_seed") or [])[:1]
    if not seed or routing.preferred_rank(chosen, seed) is not None:
        return None
    wanted = {routing.candidate_id(c) for c in (decision.get("request") or {}).get("candidates") or []
              if routing.preferred_rank(c, seed) is not None}
    for r in decision.get("rejected") or []:
        if r.get("candidate") in wanted:
            skip_class = "quota-auth" if routing.quota_auth_rejection(r) else "other"
            return r["candidate"], f"{r['candidate']} was rejected: {r.get('reason')}", skip_class
    return None


def review_route_notice(con, run: dict, gate: dict, role: str, before: str | None, after: str, reason: str, *,
                        dispatch_id: str | None = None, kind: str = "reviewer-fallback", actor: str = "office",
                        skip_class: str | None = None) -> None:
    """A user-visible notice that a plan or lane review left its primary or pinned route: old route, new route and
    why, in `office status` and `office inspect route`. `skip_class` (#921) says whether the route was avoided for
    quota or auth. Caller holds the tx."""
    scope = gate.get("task_id") or gate.get("scope") or gate.get("subject") or "plan"
    extra = {"notice": "review", "gate": gate["id"], **({"skip_class": skip_class} if skip_class else {})}
    state.record_route_change(con, run, scope, before, after, kind=kind, reason=reason, actor=actor, dispatch_id=dispatch_id,
                              stage=role, extra=extra)
    if kind == "reviewer-fallback":
        state.emit(con, run, "route.fallback", f"{scope} {role} fell back from {before or 'unrecorded'} to {after}: {reason}",
                   task_id=gate.get("task_id"), dispatch_id=dispatch_id,
                   payload={"before": before, "after": after, "reason": reason, "stage": role, "gate": gate["id"]})


def review_route_lines(con, run_id: str, *, skip_task: str | None = None, limit: int | None = None) -> list[str]:
    """The recorded review route notices, oldest first. `skip_task`: a task whose own route changes the caller
    already lists."""
    rows = con.execute("SELECT task_id, payload_json, created_at FROM events WHERE run_id=? AND kind='route.changed' "
                       "AND json_extract(payload_json,'$.notice')='review' ORDER BY seq", (run_id,)).fetchall()
    lines = []
    for r in rows:
        if skip_task and r["task_id"] == skip_task:
            continue
        c = json.loads(r["payload_json"])
        lines.append(f"review route change {r['created_at'][:16]} {c.get('stage')} {r['task_id']}: "
                     f"{c.get('before') or 'unrecorded'} -> {c['after']} [{c.get('kind')}] by {c.get('actor')}: {c.get('reason')}")
    return lines[-limit:] if limit else lines


REPLY_FILE_RULE = ("Office reads your review only from that file; text you print in the terminal is not read.")


_CODEX_CANARY_BUSY_LOAD = 0.85
_CODEX_CANARY_BUSY_WINDOW_FACTOR = 1.15


def _canary_cpu_load(load: float | None, cpu_count: int | None) -> float | None:
    if (isinstance(load, (int, float)) and not isinstance(load, bool) and math.isfinite(load) and load >= 0
            and isinstance(cpu_count, int) and not isinstance(cpu_count, bool) and cpu_count > 0):
        return load / cpu_count
    return None


def _canary_fixed_window(run: dict) -> float | None:
    raw = os.environ.get("OFFICE_REVIEW_CANARY_SECONDS")
    if raw is None:
        raw = (run.get("gates") or {}).get("review_canary_seconds")
    try:
        fixed = float(raw)
        return max(0.0, fixed) if math.isfinite(fixed) else None
    except (TypeError, ValueError):
        return None


def _busy_codex_canary(run: dict, dispatch: dict, per_cpu: float | None) -> bool:
    harness = dispatch.get("adapter_id") or dispatch.get("harness") or ""
    return (harness == "codex" and per_cpu is not None and per_cpu > _CODEX_CANARY_BUSY_LOAD
            and _canary_fixed_window(run) is None)


def _canary_host_load() -> float | None:
    try:
        load = portable.loadavg()
        return load[0] if load else None
    except (OSError, AttributeError, IndexError, TypeError):
        return None


def canary_window(run: dict, dispatch: dict, load: float | None, cpu_count: int | None) -> tuple[float, float | None, float]:
    """Compute base, sampled load per CPU, and first-ack window for one launch."""
    from office import config
    review = state.pinned_config(run).get("review") or {}
    settings = config.review_canary_settings(review.get("canary") if isinstance(review, dict) else None)
    harness = dispatch.get("adapter_id") or dispatch.get("harness") or ""
    base = float(settings["base_seconds_by_harness"].get(harness, settings["base_seconds"]))
    per_cpu = _canary_cpu_load(load, cpu_count)
    fixed = _canary_fixed_window(run)
    if fixed is not None:
        return base, per_cpu, fixed
    floor = _CODEX_CANARY_BUSY_WINDOW_FACTOR if _busy_codex_canary(run, dispatch, per_cpu) else 1.0
    return base, per_cpu, min(float(settings["max_seconds"]), base * max(floor, per_cpu or 0.0))


def review_canary_seconds(run: dict) -> float:
    """First-ack window with fixed environment or run override, otherwise the default computed window."""
    return canary_window(run, {}, None, None)[2]


def canary_brief(ddir: Path, brief: str) -> str:
    """`brief` with the startup canary right after its first line: a fresh per-dispatch nonce the reviewer writes to
    its ack file (or prints as its first output line) before anything else. The nonce and launch time are kept in the
    dispatch dir for `await_canary`."""
    nonce = uuid.uuid4().hex[:16]
    atomic_write_json(ddir / CANARY_RECORD, {"nonce": nonce, "launched_at": time.time()})
    check = (f"STARTUP CHECK: before anything else, write this nonce, alone, to {ddir / CANARY_ACK}: {nonce}\n"
             "If your tools cannot write files, print the nonce alone as the first line of your output instead. "
             "Office reads it to confirm you received this brief: a reviewer that does not acknowledge it soon after "
             "launch is treated as never started and replaced.\n")
    # After the brief's ROLE line, which names the role to the reviewer (and to whatever reads the first line).
    head, _, rest = brief.partition("\n")
    return f"{head}\n{check}{rest}"


def _canary_outputs(d: dict, ddir: Path) -> list[Path]:
    """Where a launch's own output lands, by launch form (never by harness): the harness's stdout log (headless, sync,
    hc and a pane-hosted supervisor), the supervisor's log and the harness's last-message file. An interactive pane
    agent and an external reviewer acknowledge through the ack file."""
    if d.get("launcher") == "external" or (d.get("launcher") == "herdr" and _launch_spec(ddir).get("supervisor") != "pane"):
        return []
    return [log_path(d, ddir), ddir / "supervisor.log", ddir / "last-message.txt"]


def _canary_acked(d: dict, ddir: Path, nonce: str) -> bool:
    """The reviewer acknowledged its brief: the ack file holds the nonce, or the nonce stands alone on a line of the
    launch's own output or its reply file (a log that echoes the brief holds it only mid-line). A reply with no nonce
    is no acknowledgement, however readable."""
    try:
        if nonce in (ddir / CANARY_ACK).read_text(encoding="utf-8", errors="replace"):
            return True
    except OSError:
        pass
    for path in [*_canary_outputs(d, ddir), ddir / "reply.txt"]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(_is_nonce_line(line, nonce) for line in text.splitlines()):
            return True
    return False


def _is_nonce_line(line: str, nonce: str) -> bool:
    """The one test of a nonce acknowledgement line, for the ack check and for stripping it from the reply: the nonce
    alone on its line, wrapped in nothing but punctuation and spaces (a log that echoes the brief holds it mid-line)."""
    return re.fullmatch(rf"\W*{re.escape(nonce)}\W*", line) is not None


# A launch form whose argv carries one of these grants the reviewer writes to its dispatch dir (claude's Edit allow on
# it, a codex or hermes run whose writable sandbox is the dispatch dir).
DISPATCH_DIR_WRITE_GRANTS = ("{write_allow}", "{sandbox_dir}", "{sandbox_dir_toml}")


def acks_early(d: dict, ddir: Path) -> bool:
    """Whether this launch can acknowledge its brief soon after launch, so the canary window holds it: its reviewer
    can write to its dispatch dir (an interactive pane agent with a write grant, an external reviewer, a headless form
    with one) or not. A launch profile may say so itself (`dispatch_dir_write: true|false`, on the profile for the
    headless form or under `interactive` for the pane form); otherwise it is read from the grants its argv carries.
    A read-only launch that buffers its output to the end (agy `--print` in plan mode) can show its nonce only when
    its output lands, so it is held to `canary_deadline_seconds`'s read-only bound instead. Keyed on the profile, never
    on the harness name."""
    if d.get("launcher") == "external":
        return True  # a person runs it, with the dispatch dir in hand
    from office import adapters
    spec = _launch_spec(ddir)
    adapter = adapters.load_all().get(d.get("adapter_id") or d.get("harness") or "") or {}
    prof = adapters.profile(adapter, spec.get("kind") or "reviewer") or {}
    pane_agent = d.get("launcher") == "herdr" and spec.get("supervisor") != "pane"
    form = (prof.get("interactive") or {}) if pane_agent else prof
    if isinstance(form.get("dispatch_dir_write"), bool):
        return form["dispatch_dir_write"]
    return any(grant in str(arg) for arg in form.get("argv") or [] for grant in DISPATCH_DIR_WRITE_GRANTS)


def unacked_at_end(run: dict, d: dict, ddir: Path) -> str | None:
    """Why an ended reviewer failed its canary, for every launch form: it left no nonce in its ack file, its output or
    its reply file, so no verdict it left is accepted. A dispatch with no nonce record (its brief carried no startup
    check) is never exempt: nothing proves it took its brief. None when it acknowledged or the canary is off."""
    if not canary_window(run, d, None, None)[2]:
        return None
    nonce = _launch_spec_file(ddir / CANARY_RECORD).get("nonce")
    if not nonce:
        return (f"{d.get('triple')}: canary: no startup-check record ({CANARY_RECORD}) for this reviewer, so nothing "
                "proves it took its brief")
    if _canary_acked(d, ddir, nonce):
        return None
    return (f"{d.get('triple')}: canary: reviewer never acknowledged its brief (its session ended with no nonce in "
            f"{CANARY_ACK}, its output or its reply) {_canary_sample_text(_canary_sample(ddir))}")


REVIEW_CANARY_READONLY_SECONDS = 3600


def canary_deadline_seconds(run: dict, d: dict, ddir: Path, *, window: float | None = None) -> float:
    """Use the computed first-ack window, or the read-only launch's hard timeout, never below that window.

    The window uses an environment or pinned fixed override, otherwise a harness base scaled by host load.
    """
    if window is None:
        try:
            load = portable.loadavg()
            load = load[0] if load else None
        except (OSError, AttributeError, IndexError, TypeError):
            load = None
        window = canary_window(run, d, load, os.cpu_count())[2]
    if not window or acks_early(d, ddir):
        return window
    from office import adapters
    adapter = adapters.load_all().get(d.get("adapter_id") or d.get("harness") or "") or {}
    prof = adapters.profile(adapter, _launch_spec(ddir).get("kind") or "reviewer") or {}
    minutes = prof.get("max_minutes")
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes > 0:
        return max(window, float(minutes) * 60)
    raw = os.environ.get("OFFICE_REVIEW_CANARY_READONLY_SECONDS") or \
        (run.get("gates") or {}).get("review_canary_readonly_seconds")
    try:
        return max(window, float(REVIEW_CANARY_READONLY_SECONDS if raw is None else raw))
    except (TypeError, ValueError):
        return max(window, float(REVIEW_CANARY_READONLY_SECONDS))


def _canary_start(d: dict, rec: dict) -> float | None:
    """When the canary window opens: the brief's launch, or for an external reviewer (a person starts it) the moment
    Office first recorded the launch as started. None while an external launch is not recorded yet."""
    if d.get("launcher") != "external":
        return float(rec.get("launched_at") or time.time())
    if not d.get("launched_at"):
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(d["launched_at"]).timestamp()
    except ValueError:
        return float(rec.get("launched_at") or time.time())


def _strip_canary(text: str, ddir: Path) -> str:
    """A reply without the nonce line a reviewer printed as its acknowledgement: that line is no part of the review."""
    nonce = _launch_spec_file(ddir / CANARY_RECORD).get("nonce")
    if not nonce or nonce not in text:
        return text
    return "\n".join(line for line in text.splitlines() if not _is_nonce_line(line, nonce))


def _canary_failure(ddir: Path) -> str | None:
    """Why this reviewer's startup canary failed, as `await_canary` recorded it, or None."""
    try:
        return (ddir / CANARY_FAILED).read_text(encoding="utf-8", errors="replace").strip() or None
    except OSError:
        return None


def _canary_sample(ddir: Path) -> dict:
    return _launch_spec_file(ddir / CANARY_RECORD).get("sample") or {}


def _canary_sample_text(sample: dict) -> str:
    if not sample:
        return "(canary sample unavailable)"
    return (f"(base={sample.get('base')}s, load_per_cpu={sample.get('load_per_cpu')}, "
            f"first_ack_window={sample.get('first_ack_window')}s, window={sample.get('window')}s)")


def await_canary(con, run: dict, dispatch_id: str, ddir: Path) -> str | None:
    """Wait, up to the canary window, for the reviewer to acknowledge its brief (`_canary_acked`). One path for every
    launch form (interactive pane, pane-hosted supervisor, headless, sync, hc, external) and every harness, each bound
    by `canary_deadline_seconds` (the computed or fixed window, or the read-only bound). Returns None when
    it acknowledged, when the canary is off, or when the session ended first (the settle reads what it left: a reply,
    a wall, or an empty reply, itself a failed launch). Else the window closed on a live session that never
    acknowledged: the dispatch is stopped, its pane closed, CANARY_FAILED left for the settle (which records the
    failure or defers the review without fallback for a busy host) and the reason returned."""
    from office import dispatch as dispatch_mod
    failed_file = ddir / CANARY_FAILED
    if (earlier := _canary_failure(ddir)):  # a supervise job that retries keeps the first verdict
        return earlier
    rec = _launch_spec_file(ddir / CANARY_RECORD)
    nonce = rec.get("nonce")
    d = state.get_dispatch(con, dispatch_id)
    cpu_count = os.cpu_count()
    base, load_per_cpu, first_ack_window = canary_window(run, d or {}, _canary_host_load(), cpu_count)
    window = canary_deadline_seconds(run, d, ddir, window=first_ack_window) if nonce and d else 0
    if not window:
        return None
    sample = {"base": base, "load_per_cpu": load_per_cpu, "first_ack_window": first_ack_window, "window": window}
    if not rec.get("sample"):
        atomic_write_json(ddir / CANARY_RECORD, {**rec, "sample": sample})
    else:
        sample = rec["sample"]
        window = sample["window"]
    poll = float(os.environ.get("OFFICE_REVIEW_CANARY_POLL") or 2)
    while True:
        if _canary_acked(d, ddir, nonce):
            return None
        d = state.get_dispatch(con, dispatch_id)
        if d.get("ended_at") or d["status"] in ("exited", "failed", "cancelled"):
            return None
        start = _canary_start(d, rec)
        left = (start + window - time.time()) if start is not None else poll
        if left <= 0:
            break
        time.sleep(max(0.05, min(poll, left)))
    reason = (f"{d.get('triple')}: canary: reviewer never acknowledged its brief (no nonce in {CANARY_ACK} or its "
              f"output within {window:g}s of {'its recorded start' if d.get('launcher') == 'external' else 'launch'})")
    reason += " " + _canary_sample_text(sample)
    timeout_load = _canary_cpu_load(_canary_host_load(), cpu_count)
    busy = _busy_codex_canary(run, d, timeout_load)
    if busy:
        sample = {**sample, "busy_at_timeout": True, "timeout_load_per_cpu": timeout_load}
        atomic_write_json(ddir / CANARY_RECORD, {**rec, "sample": sample})
        reason += f"; host still busy at timeout (load_per_cpu={timeout_load:.2f})"
    failed_file.write_text(reason, encoding="utf-8")
    tail = _persist_canary_tail(d, ddir)  # before the pane is stopped and reclaimed
    with contextlib.suppress(Exception):  # a failed stop still records the end below
        dispatch_mod.stop_dispatch(run, d)
    with db.transaction(con, run["id"]):
        dispatch_mod._end_failed_dispatch(con, run, dispatch_id, "canary")
    with contextlib.suppress(Exception):
        dispatch_mod.reclaim_pane(run, dispatch_id, explicit=True)
    with db.transaction(con, run["id"]):
        state.emit(con, run, "review.canary_failed", f"{d.get('task_id') or 'plan'} {d['role']} {dispatch_id}: {reason}; " +
                   ("checking provider evidence before attributing this timeout" if busy else
                    "the next reviewer route runs"), task_id=d.get("task_id"), dispatch_id=dispatch_id,
                   payload={"route": d.get("triple"), "gate": d.get("gate_id"), **sample, **_tail_payload(tail)})
    return reason


def _reply_text(d: dict, ddir: Path, output: Path) -> str:
    """The reviewer's reply: what `office review submit` stored (the reply file, with its submitted marker), else
    the reply file written directly, else (headless only, a pane-hosted supervisor counting as headless) the harness's last message or captured stdout log. Never
    pane text. Each fallback is recorded on the dispatch."""
    from office import review_submit
    if review_submit.submitted(output):
        return output.read_text(encoding="utf-8", errors="replace")
    source, text = "reply_file", ""
    if output.is_file() and output.stat().st_size:
        text = output.read_text(encoding="utf-8", errors="replace")
    # A pane-hosted supervisor runs the headless form, so its stdout log is the reply exactly as headless.
    elif d.get("launcher") in ("herdr", "external") and _launch_spec(ddir).get("supervisor") != "pane":
        return ""
    else:
        last_message = output.with_name("last-message.txt")
        if last_message.is_file() and last_message.stat().st_size:
            source, text = "last_message", last_message.read_text(encoding="utf-8", errors="replace")
        else:
            source, text = "stdout_log", _log_text(d, ddir)
    if text:
        review_submit.record_fallback(d, source)
    return text


def log_path(d: dict, ddir: Path) -> Path:
    """The harness's own output log for a dispatch."""
    return Path(d.get("log_path") or ddir / "output.log")


def _log_text(d: dict, ddir: Path, *, pane: bool = False) -> str:
    """The harness's own output log. With `pane`, a herdr pane agent's pane
    text is appended (saved once to pane-tail.txt): a quota or auth wall the
    harness prints but does not exit on shows only there (#384). Pane text
    also holds the agent's own work, so only a caller that knows the agent
    never replied asks for it; the reply and wall checks elsewhere read the
    log alone."""
    log = log_path(d, ddir)
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    if not pane:
        return text
    tail = ddir / "pane-tail.txt"
    if d.get("launcher") == "herdr" and d.get("pane_id") and not tail.is_file() and shutil.which("herdr"):
        from office import dispatch as dispatch_mod
        snap = dispatch_mod._pane_snapshot(dispatch_mod.herdr_agent_name(d["id"]), d["pane_id"])
        if snap:
            tail.write_text(snap, encoding="utf-8")
    if tail.is_file():
        text += "\n" + tail.read_text(encoding="utf-8", errors="replace")[-4000:]
    return text


def _reprompt_until_valid(con, run: dict, d: dict, ddir: Path, output: Path, parsed, *, plan_review: bool,
                          visual: bool, screenshots: list[str] | None = None) -> tuple[str, "review_parse.Parsed", str | None]:
    """Ask the same reviewer to rewrite its reply file until it parses, up to
    gates.review_reprompt_max. Returns (text, parsed, attention reason or None)."""
    from office import dispatch as dispatch_mod
    gates_cfg = run.get("gates") or {}
    limit = int(gates_cfg.get("review_reprompt_max", 3))
    wait_s = float(os.environ.get("OFFICE_REVIEW_REPROMPT_WAIT") or gates_cfg.get("review_reprompt_wait_seconds", 900))
    poll = float(os.environ.get("OFFICE_REVIEW_REPROMPT_POLL", "5"))
    name = dispatch_mod.herdr_agent_name(d["id"])
    errors = parsed.errors or ["no reply file"]
    text = ""
    sent = 0
    if d.get("launcher") in ("sync", *dispatch_mod.PROCESS_LAUNCHERS):
        log = Path(d.get("log_path") or ddir / "output.log")
        return text, parsed, (f"reviewer {d['id']} ({d.get('triple')}) left no valid reply file: "
                              f"{'; '.join(errors[:3])}; no re-prompt was possible because the session was headless "
                              f"({d['launcher']}). Inspect {log}, {output}, {output.with_name('last-message.txt')} "
                              f"and {ddir / 'reply.invalid-*.txt'}; rerun the review or waive the gate")
    for n in range(1, limit + 1):
        if d.get("launcher") != "herdr" or not d.get("pane_id") or not _agent_alive(name):
            break  # no live session or recorded pane to ask: the orchestrator decides (never a substitute)
        if output.is_file():
            output.replace(output.with_name(f"reply.invalid-{n}.txt"))
        prompt = (f"Office could not read your review ({'; '.join(errors[:4])}). Write your complete review again, "
                  f"in the format the brief requires (a VERDICT line first), to {output}. {REPLY_FILE_RULE}")
        # Left unsubmitted in the composer, it gets Enter, never a second copy. The pane's reported
        # identity must be this reviewer's before anything is typed into it.
        try:
            with dispatch_mod.fenced_pane(run, d) as pane:
                got = dispatch_mod.submit_prompt(name, prompt, pane=pane,
                                                 max_enter_tries=1 if d.get("harness") == "codex" else None)
        except dispatch_mod.PaneMismatch as exc:
            with db.transaction(con, run["id"]):
                state.emit(con, run, "review.reprompt", f"{d.get('task_id') or 'plan'} {d['role']} {d['id']}: re-prompt "
                           f"refused, {exc}", audience="runtime", task_id=d.get("task_id"), dispatch_id=d["id"])
            return text, parsed, (f"reviewer {d['id']} ({d.get('triple')}): {exc}; Office did not re-prompt it. Inspect the pane, "
                                  f"then re-run only the review on another reviewer route: {_review_only_hint(con, d)}")
        if got == "held":
            if output.is_file():
                got = "landed"
            else:
                sample = dispatch_mod._herdr_agent_sample(name)
                working = bool(sample and (sample.get("status") == "working" or sample.get("busy") is True))
                if working:
                    got = "landed"
                # A reply written while the agent was being sampled counts as landed.
                elif output.is_file():
                    got = "landed"
        sent += 1
        unsent = " (typed but unsubmitted)" if got == "held" else ""
        with db.transaction(con, run["id"]):
            state.emit(con, run, "review.reprompt", f"{d.get('task_id') or 'plan'} {d['role']} {d['id']}: re-prompted "
                       f"{n}/{limit}{unsent} ({'; '.join(errors[:2])})", audience="runtime", task_id=d.get("task_id"),
                       dispatch_id=d["id"])
        if got == "held":
            # No reply can come from a prompt the reviewer never received.
            return text, parsed, (f"reviewer {d['id']} ({d.get('triple')}): Office's re-prompt is typed but "
                                  f"unsubmitted in herdr agent {name}; submit it (herdr agent send-keys {name} "
                                  f"Enter) or re-run only the review: {_review_only_hint(con, d)}")
        text = _await_file(output, wait_s, poll)
        parsed = review_parse.parse(_last_block(text), plan_review=plan_review, visual=visual, contract=contract.of(run),
                                    screenshots=screenshots)
        if parsed.valid:
            return text, parsed, None
        errors = parsed.errors or ["no reply file"]
    if d.get("launcher") != "herdr":
        reason = (f"reviewer {d['id']} ({d.get('triple')}) left no valid reply file in headless "
                  f"{d.get('launcher') or 'process'} mode: {'; '.join(errors[:3])}; no live reviewer pane exists, "
                  f"so Office could not re-prompt it. Inspect {ddir / 'output.log'} and {output}; then use "
                  "`office resume` or the status-directed reroute/recovery instead of abandoning the run")
    elif not sent:
        # A herdr reviewer whose session had already ended: nothing was re-prompted.
        reason = (f"reviewer {d['id']} ({d.get('triple')}) left no valid reply file and its herdr session ended "
                  f"before Office could re-prompt it: {'; '.join(errors[:3])}. Inspect its dispatch dir {ddir} "
                  f"and {output}; then use `office resume` or the status-directed reroute/recovery instead of "
                  "abandoning the run")
    else:
        reason = (f"reviewer {d['id']} ({d.get('triple')}) left no valid reply file after re-prompting: "
                  f"{'; '.join(errors[:3])}; its pane is kept. Re-prompt it (office prompt {d['id']} -- \"<message>\") "
                  f"or re-run only the review: {_review_only_hint(con, d)}")
    return text, parsed, reason


def _note_headless_reviewer(con, run: dict, d: dict, profile_kind: str) -> None:
    """A reviewer whose profile has a Herdr pane form but ran headless took the CLI fallback (Herdr unusable,
    or no pane): say so where office status reads launch notices (#1027). Herdr runs it by default."""
    from office import adapters
    if (d or {}).get("launcher") not in ("process", "process-fallback"):
        return
    adapter = adapters.load_all().get(d.get("adapter_id") or d.get("harness") or "") or {}
    if not adapters.pane_capable(adapter, profile_kind):
        return
    why = "the Herdr pane could not start" if d["launcher"] == "process-fallback" else "Herdr was not usable"
    with db.transaction(con, run["id"]):
        state.emit(con, run, "launch", f"{d.get('task_id') or d['id']}: {d['role']} {d['id']} on {d.get('triple')} ran "
                   f"headless (CLI fallback): {why}", task_id=d.get("task_id"), dispatch_id=d["id"],
                   payload={"launcher": d["launcher"], "profile": profile_kind})


def _gate_review_target(con, gate_id: str | None) -> str | None:
    """The `office review` target that re-runs the review gate `gate_id` names: a task id, or `<scope>:visual|convergence`."""
    g = con.execute("SELECT kind, task_id, scope FROM gates WHERE id=?", (gate_id,)).fetchone() if gate_id else None
    if g and g["scope"]:
        return f"{g['scope']}:{'visual' if g['kind'] == 'visual' else 'convergence'}"
    if g and g["kind"] == "code_review" and g["task_id"]:
        return g["task_id"]
    return None


def _review_only_hint(con, d: dict) -> str:
    """The review-only command that re-runs this reviewer's review on another route."""
    target = _gate_review_target(con, d.get("gate_id"))
    return f"office review {target} --as <harness>/<model>[@effort]" if target else "office resume"


def cooled_pin_recovery(con, gate_id: str | None, candidate: str, until: str) -> str:
    """Why a pinned reviewer did not run, and when and how to re-run it: its route, its cooldown expiry and the
    exact `office review <target> --as <route>` that runs it once the cooldown has expired (#958)."""
    m = routing.CANDIDATE_ID_RE.fullmatch(candidate)  # `--as` takes harness/model@effort, not the candidate id
    route = (f"{m['harness']}/{m['model']}" + ("" if m["effort"] == "None" else f"@{m['effort']}")) if m else candidate
    target = _gate_review_target(con, gate_id) or "<task|lane>"
    return (f"the pinned reviewer {route} is in a cooldown until {until[:16]}Z; after that, re-run only its review: "
            f"office review {target} --as {route}")


def cooling_pin_recovery(con, run: dict, task: dict | None, gate_id: str) -> str | None:
    """The `next:` recovery for a blocked review whose pinned reviewer is still cooling, or None (#958)."""
    pinned = (task or {}).get("review_override")
    try:
        cooled = _cooling_pin(con, run, pinned, "code_reviewer") if pinned else None
    except (Refused, Usage):  # a pin that no longer declares a route must not break every status line
        return None
    if not cooled:
        return None
    target = _gate_review_target(con, gate_id) or "<task|lane>"
    text = cooled_pin_recovery(con, gate_id, *cooled) + f"; before then, office review {target} runs another eligible route if one qualifies"
    return text[:1].upper() + text[1:]


def _agent_alive(name: str) -> bool:
    try:
        return subprocess.run(["herdr", "agent", "get", name], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _await_file(output: Path, wait_s: float, poll: float) -> str:
    """Wait for the reviewer to write the reply file and stop growing."""
    deadline = time.time() + wait_s
    last = None
    while time.time() < deadline:
        size = output.stat().st_size if output.is_file() else 0
        if size and size == last:
            return output.read_text(encoding="utf-8", errors="replace")
        last = size or None
        time.sleep(poll)
    return output.read_text(encoding="utf-8", errors="replace") if output.is_file() else ""


def _producer_route(con, gate: dict) -> str | None:
    if not gate.get("revision_id"):
        return None
    row = con.execute("SELECT d.triple FROM revisions r JOIN dispatches d ON d.id=r.dispatch_id WHERE r.id=?",
                      (gate["revision_id"],)).fetchone()
    return row["triple"] if row else None


def resume_blocker(con, run: dict, parent: dict | None, profile_kind: str, cwd: Path | None = None) -> str | None:
    """Why reviewer dispatch `parent` cannot be resumed from what is recorded
    (its harness session id, its adapter's resume form, a herdr session), or
    None when it can. Liveness is checked only at launch (_reviewer_resume)."""
    from office import adapters, dispatch as dispatch_mod
    if parent is None:
        return "the reviewer dispatch is not recorded"
    harness = parent.get("adapter_id") or parent.get("harness") or ""
    adapter = adapters.load_all().get(harness)
    if not dispatch_mod.backfill_session(con, run, parent):
        return f"no stored harness session id ({harness or 'unknown harness'} reported none Office could verify)"
    if adapter is None:
        return f"no adapter {harness}"
    if not dispatch_mod.herdr_usable():
        return "a native resume needs a herdr session"
    session = state.get_dispatch(con, parent["id"])["session_id"]
    if adapters.resume_argv(adapter, profile_kind, session_id=session, model=parent.get("model") or "",
                            effort=parent.get("effort") or "", cwd=cwd or Path(".")) is None:
        return f"adapter {adapter.get('id')} declares no resume form"
    return None


def fallback_notice(parent_id: str, why: str, route: str | None) -> str:
    """What the orchestrator is told before a recheck runs without its reviewer."""
    return (f"Reviewer {parent_id} cannot be resumed: {why}. The recheck continues in a fresh session on its route "
            f"{route or 'chosen by routing'}; it is not the same reviewer session.")


def notify_fallback(con, run: dict, parent_id: str, why: str, route: str | None, *, gate_id: str | None = None) -> None:
    """Record the fallback once per reviewer, where the orchestrator reads it
    (status, wait, its next prompt), before the fresh reviewer starts (#406).
    Caller holds the tx."""
    if con.execute("SELECT 1 FROM events WHERE run_id=? AND kind='review.resume_fallback' AND payload_json LIKE ?",
                   (run["id"], f'%"parent": "{parent_id}"%')).fetchone():
        return  # said once per reviewer: at the RECHECK, at queueing, or at launch
    state.emit(con, run, "review.resume_fallback", fallback_notice(parent_id, why, route),
               payload={"parent": parent_id, "gate": gate_id, "why": why, "route": route})


def recheck_continuity(con, run: dict, parent_id: str | None, profile_kind: str = "reviewer") -> str:
    """How the next round of a RECHECK is reviewed, for the orchestrator's
    RECHECK line: the same reviewer when its session can be resumed, else the
    fallback notice, recorded once before that round is queued (#406). Caller
    holds the tx."""
    if not parent_id:
        return "a fresh reviewer reviews it (no reviewer dispatch is recorded)"
    parent = state.get_dispatch(con, parent_id)
    why = resume_blocker(con, run, parent, profile_kind)
    if why is None:
        return f"the same reviewer ({parent_id}) reviews it"
    notify_fallback(con, run, parent_id, why, (parent or {}).get("triple"))
    return fallback_notice(parent_id, why, (parent or {}).get("triple"))


def _reviewer_resume(con, run: dict, parent_id: str, profile_kind: str, cwd: Path,
                     gate_id: str | None = None) -> tuple[dict | None, str | None]:
    """(resume spec or None, the parent's route) for continuing reviewer `parent_id`.
    Without a resumable session the route alone is reused: a fresh session
    there, announced to the orchestrator before it launches."""
    from office import adapters, rerun
    parent = state.get_dispatch(con, parent_id)
    if parent is None:
        return None, None
    same_route = parent["triple"]
    why = resume_blocker(con, run, parent, profile_kind, cwd)
    argv = None
    if why is None:
        parent = state.get_dispatch(con, parent_id)
        adapter = adapters.load_all().get(parent.get("adapter_id") or parent.get("harness") or "")
        argv = adapters.resume_argv(adapter, profile_kind, session_id=parent["session_id"],
                                    model=parent.get("model") or "", effort=parent.get("effort") or "", cwd=cwd)
        if rerun.agent_alive(parent) is not False:
            why = "its agent may still be running"
    if why:
        with db.transaction(con, run["id"]):
            notify_fallback(con, run, parent_id, why, same_route, gate_id=gate_id)
        return None, same_route
    return {"parent": parent_id, "session_id": parent["session_id"], "argv": argv[0], "herdr_kind": argv[1]}, same_route


def _reviewer_dispatch(con, run: dict, gate: dict, role: str, decision: dict, *, epoch: int = 0) -> str:
    from office import dispatch as dispatch_mod
    cand = decision["candidate"]
    dispatch_id = "D" + uuid.uuid4().hex[:8]
    con.execute("INSERT INTO dispatches(id, run_id, role, holder_id, triple, invocation_model_id, selection_reason, started_at, "
                "task_id, kind, office_version, status, harness, model, effort, adapter_id, route_json, gate_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (dispatch_id, run["id"], role, dispatch_id, routing.candidate_id(cand), cand.get("invocation_model_id"),
                 (decision.get("selection_disclosure") or {}).get("reason"), now_iso(), gate.get("task_id"), "reviewer",
                 version.current(), "launching", cand["harness"], cand.get("invocation_model_id"), cand.get("effort"),
                 cand.get("adapter_id"),
                 dumps({**dispatch_mod._route_payload(decision), "review_attempt": {"epoch": epoch}}), gate["id"]))
    con.execute("UPDATE dispatches SET size_class=? WHERE id=?",
                (state.largest_size(gate_task_sizes(con, run, gate, role).values()), dispatch_id))
    if decision.get("override"):
        con.execute("UPDATE dispatches SET override_json=? WHERE id=?",
                    (dumps({"by": "user", "declared": True, "triple": routing.candidate_id(cand),
                            **(decision.get("launch") or {})}), dispatch_id))
    con.execute("INSERT INTO routing_decisions(id, run_id, role, request_hash, selected_triple, decision_hash, created_at) "
                "VALUES(?,?,?,?,?,?,?)", (uuid.uuid4().hex, run["id"], role, sha256_obj(role + gate["id"]),
                                          decision.get("selected"), decision.get("decision_hash"), now_iso()))
    con.execute("UPDATE dispatches SET lease_id=? WHERE id=?", (_reviewer_lease(con, run, role, dispatch_id), dispatch_id))
    return dispatch_id


def _reviewer_lease(con, run: dict, role: str, dispatch_id: str) -> str:
    """A fenced lease for one reviewer dispatch. It holds no scope (a reviewer is read-only, so it never blocks a task),
    so only a revoke or the settled end changes it: a revoked reviewer's late `office review submit` is refused.
    Caller holds the tx."""
    from datetime import datetime, timedelta, timezone
    from office import dispatch as dispatch_mod
    now = datetime.now(timezone.utc)
    lease_id = "L" + uuid.uuid4().hex[:8]
    fencing = (con.execute("SELECT COALESCE(MAX(fencing),0) FROM leases WHERE run_id=?", (run["id"],)).fetchone()[0] or 0) + 1
    con.execute("INSERT INTO leases(id, run_id, role, scope, holder_id, acquired_at, expires_at, task_id, fencing, dispatch_id, "
                "renewed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (lease_id, run["id"], role, "[]", dispatch_id, now.isoformat(),
                 (now + timedelta(seconds=dispatch_mod.LEASE_TTL_SECONDS)).isoformat(), None, fencing, dispatch_id,
                 now.isoformat()))
    return lease_id


def _record_reviewer_packet(con, run: dict, gate: dict, role: str, d: dict, ddir: Path, *, epoch: int) -> None:
    """The reviewer dispatch's packet (what it was asked to review, under which lease and contract), written beside its
    brief and bound to the dispatch row the way an executor's is."""
    plan = state.current_plan(con, run["id"])
    packet = state.packet_envelope(run, "reviewer-dispatch", {
        "role": role, "dispatch_id": d["id"], "gate_id": gate["id"], "gate_kind": gate.get("kind"),
        "task_id": gate.get("task_id"), "revision_id": gate.get("revision_id"), "scope": gate.get("scope"),
        "input_key": gate.get("input_key"), "lease_id": d.get("lease_id"), "fencing": _lease_fencing(con, d.get("lease_id")),
        "plan_version": plan["version"] if plan else 0, "requirements_version": run["requirements_version"],
        "route": (d.get("route") or {}).get("selection_disclosure"), "epoch": epoch,
        **state.size_record(run, gate_task_sizes(con, run, gate, role))})
    state.check_packet(run, packet)
    atomic_write_json(ddir / "packet.json", packet)
    with db.transaction(con, run["id"]):
        con.execute("UPDATE dispatches SET packet_hash=?, packet_path=? WHERE id=?",
                    (packet["packet_hash"], str(ddir / "packet.json"), d["id"]))


def _lease_fencing(con, lease_id: str | None) -> int | None:
    row = con.execute("SELECT fencing FROM leases WHERE id=?", (lease_id,)).fetchone() if lease_id else None
    return row[0] if row else None


def _last_block(text: str) -> str:
    """Reviewers sometimes narrate before answering; keep the reply from the
    last VERDICT line onward plus the finding lines around it."""
    lines = text.splitlines()
    # A verdict line leads its line (as the parser reads it), never a quote inside a finding:
    # `verdict == "UNAVAILABLE"` in a FINDING once cut the real VERDICT line off every rewrite (#894).
    idx = [i for i, l in enumerate(lines) if re.match(r"VERDICT\s*[:=]", review_parse._clean(l), re.I)]
    if not idx:
        return text
    start = idx[-1]
    while start > 0 and re.match(r"^(EVIDENCE_STATUS|OBSERVATION|FINDING|DEFECT|RESOLVED|CLEARED|RETRACT|NEXT|DECISION|WHY|AFFECTS)",
                                 review_parse._clean(lines[start - 1]), re.I):
        start -= 1
    return "\n".join(lines[start:])


PANE_WALL_LINES = 12


def _pane_quota_wall(d: dict, ddir: Path) -> str | None:
    """The id of an adapter quota failure signature (opencode's "Free usage limit reached")
    among the last lines of a Herdr pane agent that wrote no reply, or None. Only the
    adapter's own quota signatures, and only the pane's last lines, count: the agent's
    review text above them may well discuss quota code."""
    if d.get("launcher") != "herdr":
        return None
    from office import adapters
    adapter = adapters.load_all().get(d.get("adapter_id") or d.get("harness") or "") or {}
    sigs = [s for s in adapter.get("failure_signatures") or []
            if isinstance(s, dict) and s.get("pattern") and _quota_signature(s["pattern"])]
    if not sigs:
        return None
    lines = [line for line in _log_text(d, ddir, pane=True).splitlines() if line.strip()][-PANE_WALL_LINES:]
    tail = "\n".join(lines).lower()
    return next((s.get("id") or s["pattern"] for s in sigs if s["pattern"].lower() in tail), None)


def _quota_signature(text: str) -> bool:
    return bool(re.search(r"rate.?limit|quota|usage limit|session limit|weekly limit|429|too many requests|exhausted"
                          r"|resource_exhausted|credits? balance .{0,20}too low|out of (ai )?credits",
                          text[-2000:], re.I))


def _auth_signature(text: str) -> bool:
    """The harness is not signed in: every route on it will fail the same way."""
    return bool(re.search(r"not logged in|please run /login|authentication (failed|required)|unauthorized|\b401\b",
                          text[-2000:], re.I))


def job_review(con, run: dict, job: dict) -> dict:
    gate = dict(con.execute("SELECT * FROM gates WHERE id=?", (job["payload"]["gate_id"],)).fetchone())
    if gate["status"] not in ("queued", "running"):
        return {"skipped": gate["status"]}
    if job["payload"].get(SETTLE_KEY):
        # The reviewer was launched by an earlier run of this job, which left its checkout for it to read.
        checkout = paths.run_dir(run["id"]) / "checkouts" / f"review-{gate['id']}"
        try:
            outcome = settle_reviewer(con, run, gate, job)
        finally:
            remove_checkout(run, checkout)
        return _finish_review_job(con, run, gate, outcome)
    task = state.get_task(con, run["id"], gate["task_id"])
    rev = dict(con.execute("SELECT * FROM revisions WHERE id=?", (gate["revision_id"],)).fetchone())
    checkout = detached_checkout(run, rev["commit_sha"], f"review-{gate['id']}", purpose="review")
    outcome = None
    try:
        diff = paths.git(Path(run["repo_root"]), "diff", rev["base_commit"], rev["commit_sha"])
        diff = cap_diff(diff)
        checks = con.execute("SELECT summary, verdict FROM gates WHERE revision_id=? AND kind='checks' AND status='done'",
                             (rev["id"],)).fetchone()
        carried = [dict(r) for r in con.execute("SELECT code, severity, level, location, summary FROM findings WHERE run_id=? "
                                                "AND task_id=? AND gate_kind='code_review' AND state='open'",
                                                (run["id"], task["id"])).fetchall()]
        evidence = None
        if not task["scope"]:
            ev = briefs.evidence_path(run, rev["dispatch_id"], rev["id"])
            evidence = ev.read_text(encoding="utf-8", errors="replace") if ev.is_file() else None
        brief = briefs.code_review_brief(run, task, rev, diff, checks["summary"] if checks else "none declared",
                                         carried, str(checkout), evidence=evidence,
                                         verify_only=_verify_only(con, run, gate),
                                         used_codes=finding_codes(con, "run_id=? AND task_id=? AND gate_kind='code_review'",
                                                                  (run["id"], task["id"])))
        exclude = [job["payload"]["exclude_route"]] if job["payload"].get("exclude_route") else None
        outcome = run_reviewer(con, run, gate, "code_reviewer", brief, cwd=checkout, include_dirs=[checkout],
                               exclude=exclude, prefer_not=job["payload"].get("exclude_routes"), job=job)
    finally:
        if not review_launched(outcome):  # a launched reviewer reads the checkout until its supervise job settles it
            remove_checkout(run, checkout)
    return _finish_review_job(con, run, gate, outcome)


def _finish_review_job(con, run: dict, gate: dict, outcome: dict) -> dict:
    if review_launched(outcome):
        return {"supervise": outcome["supervise_queued"], "dispatch_id": outcome["dispatch_id"]}
    if outcome.get("fallback_queued"):
        return {"fallback": outcome["fallback_queued"]}  # the gate stays open for the queued re-run
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        ingest_task_gate(con, state.get_run(con, run["id"]), gate["id"], outcome)
    return {"verdict": outcome["verdict"]}


def detached_checkout(run: dict, commit: str, name: str, *, purpose: str, require_setup: bool = False) -> Path:
    """A detached worktree at `commit`. `purpose` is required: only "check" runs worktree.setup;
    review, deploy, rebase-trial, and other checkouts stay exactly at the commit."""
    path = paths.run_dir(run["id"]) / "checkouts" / name
    if path.exists():
        remove_checkout(run, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    paths.git(Path(run["repo_root"]), "worktree", "add", "--detach", str(path), commit)
    try:
        if purpose == "check":
            setup = worktree_setup.prepare(run, path, "check", paths.run_dir(run["id"]) / "setup" / f"{name}.log",
                                           created=True)
            if require_setup and setup is not None and setup["exit"] != 0:
                raise Refused("worktree-setup-failed", worktree_setup.failure_text(setup))
        plans = Path(run["repo_root"]) / ".office" / "plans"
        if plans.is_dir():
            dest = path / ".office" / "plans"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                try:
                    dest.symlink_to(plans, target_is_directory=True)
                except OSError:
                    shutil.copytree(plans, dest)
        return path
    except BaseException:
        if require_setup:
            remove_checkout(run, path)
        raise


def remove_checkout(run: dict, path: Path) -> None:
    subprocess.run(["git", "-C", run["repo_root"], "worktree", "remove", "--force", str(path)], capture_output=True)
    portable.rmtree(path, ignore_errors=True)


# ------------------------------------------------------------------ ingest

def _fingerprint(f: dict) -> str:
    words = re.findall(r"[a-z0-9_./]+", ((f.get("location") or "") + " " + (f.get("summary") or "")).lower())
    # Bare numbers (line numbers, counts) are noise: a finding that only moved is the same finding.
    return sha256_obj(sorted(set(w for w in words if len(w) > 2 and not w.isdigit()))[:40])


# A finding is identified by its scope, its code and its fingerprint: the code names it and the
# fingerprint says what it is. A reviewer who reuses a code for different content gets a fresh code, so
# a disposition (which is keyed by code) can never land on a finding it was not given for. `where` and
# `params` select one scope's rows of the findings table.

CARRIED_DISPOSITIONS = ("fixed", "dismissed", "follow-up")
_FRESH_EXEMPT_KINDS = ("checks",)  # the runtime names these (C1, C2, ...); the code is the check, not a reviewer's id


def _split_code(code: str) -> tuple[str, str]:
    prefix = code.rstrip("0123456789")
    return prefix, code[len(prefix):]


def _code_key(code: str) -> tuple[str, int, str]:
    """Natural order without int() on the digits: a reviewer chooses the code, and a huge digit run must not raise."""
    prefix, digits = _split_code(code)
    digits = digits.lstrip("0")
    return prefix, len(digits), digits


def finding_codes(con, where: str, params: tuple) -> list[str]:
    """Every code a scope has used, in any state: a reviewer must not reuse one for a different finding."""
    codes = {r[0] for r in con.execute(f"SELECT DISTINCT code FROM findings WHERE {where} AND code IS NOT NULL", params)}
    return sorted(codes, key=_code_key)


def _fresh_code(code: str, taken: set[str]) -> str:
    prefix = _split_code(code)[0]
    top = max((int(n) for p, n in map(_split_code, taken) if p == prefix and n and len(n) <= 15), default=1)
    n = top + 1
    while f"{prefix}{n}" in taken:
        n += 1
    return f"{prefix}{n}"


def stable_codes(con, run: dict, where: str, params: tuple, findings: list[dict], reserved=(),
                 foreign=()) -> list[dict]:
    """One review reply's findings under codes that still name what they named. A code the scope already
    holds for a finding with a different fingerprint is recorded under a fresh code; a code reused for the
    same finding keeps it. Findings recorded before fingerprints existed carry none and keep their code.
    `reserved` are codes the same reply uses elsewhere, which a fresh code must not take. `foreign` are codes
    another gate of the same scope already holds (#398: a visual F11 beside a convergence F11 left one of
    them unreachable by `office disposition L-T1:F11`): a finding new to this gate kind never takes one."""
    foreign = set(foreign)
    taken = set(finding_codes(con, where, params)) | {f["code"] for f in findings} | set(reserved) | foreign
    seen: dict[str, str] = {}
    renamed: dict[tuple[str, str], str] = {}  # (code, fingerprint) -> the fresh code this reply already gave it
    out = []
    for f in findings:
        fp = _fingerprint(f)
        known = seen.get(f["code"])
        if known is None:
            row = con.execute(f"SELECT fingerprint FROM findings WHERE {where} AND code=? AND fingerprint IS NOT NULL "
                              "ORDER BY rowid DESC LIMIT 1", (*params, f["code"])).fetchone()
            known = row[0] if row else None
        # A code another gate kind holds collides only when this gate kind never held it (a row recorded
        # before fingerprints existed keeps its code).
        collides = (known is not None and known != fp) or (
            f["code"] in foreign and f["code"] not in seen and con.execute(
                f"SELECT 1 FROM findings WHERE {where} AND code=? LIMIT 1", (*params, f["code"])).fetchone() is None)
        if collides and (f["code"], fp) in renamed:
            f = {**f, "code": renamed[(f["code"], fp)]}
        elif collides:
            fresh = renamed[(f["code"], fp)] = _fresh_code(f["code"], taken)
            taken.add(fresh)
            state.emit(con, run, "finding.recoded", f"{f['code']} was already used for a different finding in this scope; "
                       f"the new finding ({(f.get('location') or '').strip()} {f['summary'][:80]}) is recorded as {fresh}",
                       audience="runtime")
            f = {**f, "code": fresh}
        seen.setdefault(f["code"], fp)
        out.append(f)
    return out


def carry_disposition(con, where: str, params: tuple, finding_id: str, fp: str) -> None:
    """A re-raised finding with the fingerprint of one already dispositioned keeps that disposition."""
    row = con.execute(f"SELECT disposition, disposition_note, disposition_by, disposition_at FROM findings WHERE {where} "
                      f"AND fingerprint=? AND disposition IN ({','.join('?' * len(CARRIED_DISPOSITIONS))}) "
                      "ORDER BY rowid DESC LIMIT 1", (*params, fp, *CARRIED_DISPOSITIONS)).fetchone()
    if row:
        con.execute("UPDATE findings SET disposition=?, disposition_note=?, disposition_by=?, disposition_at=? WHERE id=?",
                    (*row, finding_id))


def current_ids(con, where: str, params: tuple, codes, states: tuple[str, ...]) -> list[str]:
    """Ids of the rows that are the current finding for each code (every row the newest gate wrote for it),
    narrowed to `states`. An older row that shares the code is a different generation of it and is never
    rewritten by a disposition, a resolution or a retraction."""
    codes = list(codes)
    if not codes:
        return []
    rows = con.execute(f"SELECT id, code, gate_id, state FROM findings WHERE {where} AND code IN ({','.join('?' * len(codes))}) "
                       "ORDER BY rowid", (*params, *codes)).fetchall()
    newest = {r["code"]: r["gate_id"] for r in rows}
    return [r["id"] for r in rows if r["gate_id"] == newest[r["code"]] and r["state"] in states]


def mark_current(con, where: str, params: tuple, codes, states: tuple[str, ...], new_state: str) -> None:
    ids = current_ids(con, where, params, codes, states)
    if ids:
        con.execute(f"UPDATE findings SET state=?, updated_at=? WHERE id IN ({','.join('?' * len(ids))})",
                    (new_state, now_iso(), *ids))


def preexisting_codes(outcome: dict) -> set[str]:
    return {p["code"] for p in outcome.get("preexisting") or []}


def _preexisting_summary(outcome: dict, old: list[dict]) -> str:
    base = (outcome.get("preexisting") or [{}])[0].get("base_commit") or ""
    return (f"{outcome.get('summary', '')}; {len(old)} failing check(s) also fail the same way on base {base[:7]} "
            f"({', '.join(f['code'] for f in old)}): pre-existing, not caused by this task")


def _task_review_outcome(outcome: dict) -> dict:
    """A convergence reviewer's result for a task-level code review (#1138 no-change revisions) in the v3.1 task-gate
    terms `ingest_task_gate` reads: APPROVED is PASS, RECHECK is CHANGES_REQUIRED, and a result with no verdict
    (the reviewer never answered, or its reply was invalid) is UNAVAILABLE."""
    status, verdict = outcome.get("status"), outcome.get("verdict")
    if verdict == "STALE":
        return outcome
    if status not in (None, contract.COMPLETED) or verdict not in ("APPROVED", "RECHECK", "PASS", "CHANGES_REQUIRED"):
        return {**outcome, "verdict": "REVOKED" if status == contract.REVOKED else "UNAVAILABLE"}
    parsed = outcome.get("parsed")
    mapped = {"APPROVED": "PASS", "RECHECK": "CHANGES_REQUIRED"}.get(verdict, verdict)
    if parsed is not None and parsed.verdict != mapped:
        parsed = dataclasses.replace(parsed, verdict=mapped)
    return {**outcome, "verdict": mapped, "parsed": parsed}


def checks_outcome(outcome: dict) -> dict:
    """A run_commands result in convergence-contract terms: all checks passed is
    APPROVED, a failing check is RECHECK (a blocking finding), and a check that
    could not run is UNAVAILABLE status with no verdict. STALE stays STALE. A
    failure that is pre-existing on the base commit is a nonblocking note, not a
    blocking finding."""
    v = outcome.get("verdict")
    if v == "STALE":
        return outcome
    if v == "UNAVAILABLE":
        return {**outcome, "status": contract.UNAVAILABLE, "verdict": None}
    parsed = outcome.get("parsed")
    old_codes = preexisting_codes(outcome)
    findings = [{**f, "severity": "high", "level": "high", "blocking": f["code"] not in old_codes,
                 "summary": ("pre-existing on base: " if f["code"] in old_codes else "") + f["summary"]}
                for f in (parsed.findings if parsed else [])]
    old = [f for f in findings if not f["blocking"]]
    verdict = "RECHECK" if len(old) < len(findings) else "APPROVED"
    summary = _preexisting_summary(outcome, old) if old else outcome.get("summary")
    return {**outcome, "status": contract.COMPLETED, "verdict": verdict, "summary": summary,
            "parsed": review_parse.Parsed(verdict=verdict, findings=findings, contract=contract.CONVERGENCE,
                                          next_action="make the failing check pass" if verdict == "RECHECK" else "proceed")}


def _note_preexisting(con, run: dict, task: dict, gate: dict, outcome: dict, old: list[dict]) -> None:
    """Record that failing checks of the current revision also fail on its base
    commit. The base output is already evidence on the gate. Caller holds tx."""
    if not old:
        return
    first = outcome["preexisting"][0]
    state.emit(con, run, "gate.preexisting",
               f"{task['id']} checks {', '.join(f['code'] for f in old)} fail the same way on base "
               f"{first['base_commit'][:7]}: pre-existing, not caused by this task", task_id=task["id"],
               payload={"gate": gate["id"], "revision": gate["revision_id"], "preexisting": outcome["preexisting"]})


TERMINAL_GATE = ("done", "stale")


def _already_decided(con, run: dict, gate: dict, outcome: dict) -> bool:
    """One gate round takes one terminal result: the first one recorded (#403).
    A later result for a decided gate (a duplicate or late attempt) changes no
    verdict, finding or task status; it is kept as audit evidence. This is not
    the stale-revision rule: a result for a superseded revision is recorded as
    stale on a gate that was still open. Caller holds the tx."""
    if gate["status"] not in TERMINAL_GATE:
        return False
    verdict = outcome.get("verdict") or outcome.get("status")
    task_id = gate.get("task_id")
    state.emit(con, run, "gate.duplicate_result",
               f"{task_id or gate['subject']} {gate['kind']} gate {gate['id']} already {gate['status']} "
               f"({gate['verdict'] or 'no verdict'}); a later {verdict or 'result'} was not applied",
               audience="runtime", task_id=task_id,
               payload={"gate": gate["id"], "recorded": {"status": gate["status"], "verdict": gate["verdict"],
                                                         "summary": gate.get("summary")},
                        "rejected": {"verdict": verdict, "summary": (outcome.get("summary") or "")[:500],
                                     "route": outcome.get("route")}})
    return True


def _ingest_checks_convergence(con, run: dict, gate: dict, task: dict, outcome: dict) -> None:
    """#337 task gate: deterministic checks only. Caller holds tx."""
    if _already_decided(con, run, gate, outcome):
        return
    outcome = checks_outcome(outcome)
    verdict, status = outcome.get("verdict"), outcome.get("status")
    if verdict == "STALE" or (verdict is None and status is None):
        con.execute("UPDATE gates SET status='stale', stale_reason=?, finished_at=? WHERE id=?",
                    (outcome.get("summary"), now_iso(), gate["id"]))
        return
    if task["current_revision_id"] != gate["revision_id"] or gate["status"] == "cancelled":
        con.execute("UPDATE gates SET status='stale', verdict=?, review_status=?, stale_reason=?, finished_at=? WHERE id=?",
                    (verdict, status, f"revision {gate['revision_id']} is no longer current", now_iso(), gate["id"]))
        return
    con.execute("UPDATE gates SET status='done', verdict=?, review_status=?, summary=?, finished_at=?, "
                "route=COALESCE(?, route), contract=? WHERE id=?",
                (verdict, status, outcome.get("summary"), now_iso(), outcome.get("route"), contract.CONVERGENCE, gate["id"]))
    if status == contract.UNAVAILABLE:
        state.emit(con, run, "gate.unavailable", f"{task['id']} checks UNAVAILABLE (not a verdict): "
                   f"{outcome.get('summary', '')[:400]}", task_id=task["id"])
        state.update_task(con, run["id"], task["id"], status="blocked",
                          pause_reason=f"checks gate unavailable: {cut_reason(outcome.get('summary'), 400)}")
        return
    parsed = outcome["parsed"]
    old = [f for f in parsed.findings if not f["blocking"]]
    _note_preexisting(con, run, task, gate, outcome, old)
    if verdict == "APPROVED":
        con.execute("UPDATE findings SET state='resolved', updated_at=? WHERE run_id=? AND task_id=? AND gate_kind='checks' "
                    "AND state IN ('open','minor')", (now_iso(), run["id"], task["id"]))
        for f in old:
            _upsert_finding(con, run, task, gate, f, outcome)
        state.emit(con, run, "gate.approved", f"{task['id']} checks APPROVED on {gate['revision_id']}", audience="runtime",
                   task_id=task["id"])
        start_waiting(con, run, task["id"], gate["revision_id"])
        evaluate_acceptance(con, run, task["id"])
        return
    for f in parsed.findings:
        _upsert_finding(con, run, task, gate, f, outcome)
    if int(gate["round"] or 1) >= contract.MAX_ROUNDS:
        # Deterministic checks are the producer's job, not a reviewer's: at the
        # cap the operator decides, nothing escalates on its own.
        from office import lane_repair
        first, scope = lane_repair.amend_step(con, run, task)
        if lane_repair.is_repair(task):  # an ordinary amendment of its members only blocks them (#1719)
            amend = f'amend its contract ({first}office amend {scope} --contract -- "<delta>")'
        else:
            amend = "amend the task"
        _pause(con, run, task, f"checks still failing after {contract.MAX_ROUNDS} rounds; the operator decides "
                               f"(office rerun {task['id']} --fresh, {amend}, or stop it)")
        return
    deliver_findings(con, run, task, gate)


def ingest_task_gate(con, run: dict, gate_id: str, outcome: dict) -> None:
    """Record one task-gate result and re-evaluate the task. Caller holds tx."""
    gate = dict(con.execute("SELECT * FROM gates WHERE id=?", (gate_id,)).fetchone())
    if contract.is_convergence(run) and gate["kind"] == "checks":
        _ingest_checks_convergence(con, run, gate, state.get_task(con, run["id"], gate["task_id"]), outcome)
        return
    if contract.is_convergence(run) and gate["kind"] == "code_review":
        outcome = _task_review_outcome(outcome)
    if _already_decided(con, run, gate, outcome):
        return
    task = state.get_task(con, run["id"], gate["task_id"])
    verdict = outcome["verdict"]
    parsed: review_parse.Parsed | None = outcome.get("parsed")
    current = task["current_revision_id"] == gate["revision_id"]
    if verdict == "STALE":
        con.execute("UPDATE gates SET status='stale', stale_reason=?, finished_at=? WHERE id=?",
                    (outcome.get("summary"), now_iso(), gate_id))
        return
    if not current or gate["status"] == "cancelled":
        # Stale result: audit only. Its open findings carry forward for the
        # next review of the current revision to confirm or retract.
        con.execute("UPDATE gates SET status='stale', verdict=?, stale_reason=?, finished_at=?, route=COALESCE(route, ?) "
                    "WHERE id=?", (verdict, f"revision {gate['revision_id']} is no longer current", now_iso(),
                                   outcome.get("route"), gate_id))
        if parsed:
            for f in _stable_task_findings(con, run, task, gate["kind"], parsed.findings):
                if f["severity"] == "material":
                    _upsert_finding(con, run, task, gate, f, outcome, carried=True)
        return
    if gate["kind"] == "checks" and verdict == "CHANGES_REQUIRED" and outcome.get("preexisting"):
        # Failures that also occur on the base commit are not this task's to fix:
        # with nothing else failing the checks gate passes and review still runs.
        old_codes = preexisting_codes(outcome)
        old = [f for f in parsed.findings if f["code"] in old_codes]
        new = [f for f in parsed.findings if f["code"] not in old_codes]
        _note_preexisting(con, run, task, gate, outcome, old)
        outcome = {**outcome, "summary": _preexisting_summary(outcome, old)}
        parsed = review_parse.Parsed(verdict="CHANGES_REQUIRED" if new else "PASS", findings=new)
        verdict = parsed.verdict
    evidence_status = outcome.get("evidence_status")
    con.execute("UPDATE gates SET status='done', verdict=?, evidence_status=COALESCE(?, evidence_status), summary=?, "
                "finished_at=?, route=COALESCE(?, route) WHERE id=?",
                (verdict, evidence_status, outcome.get("summary"), now_iso(), outcome.get("route"), gate_id))
    kind_label = {"checks": "checks", "code_review": "code", "visual": "ui"}.get(gate["kind"], gate["kind"])
    if gate["kind"] in ("code_review", "visual") and verdict in ("PASS", "CHANGES_REQUIRED"):
        from office import prs
        prs.queue(con, run, task["id"], "verdict", gate_id)
    if parsed:
        for code in parsed.resolved:
            _set_state(con, run, task, gate["kind"], code, "resolved")
        for r in parsed.retracted:
            _set_state(con, run, task, gate["kind"], r["code"], "retracted")
        parsed.findings[:] = _stable_task_findings(con, run, task, gate["kind"], parsed.findings)
        seen = set()
        for f in parsed.findings:
            seen.add(f["code"])
            _upsert_finding(con, run, task, gate, f, outcome)
        if verdict == "CHANGES_REQUIRED" and _verify_only(con, run, gate) and not _open_high(con, run, task, gate["kind"]):
            _defer_findings(con, run, task, gate)
            verdict = "PASS"
        if verdict == "PASS":
            # A PASS on the current revision resolves every earlier open
            # finding of this gate kind that it did not restate.
            con.execute("UPDATE findings SET state='resolved', updated_at=? WHERE run_id=? AND task_id=? AND gate_kind=? "
                        "AND state='open'", (now_iso(), run["id"], task["id"], gate["kind"]))
    if verdict == "PASS":
        state.emit(con, run, "gate.pass", f"{task['id']} {kind_label} PASS on {gate['revision_id']}", audience="runtime",
                   task_id=task["id"])
        if gate["kind"] == "checks":
            start_waiting(con, run, task["id"], gate["revision_id"])
    elif verdict == "ATTENTION":
        # The reviewer answered but never left a readable reply file. Its work
        # and pane are kept; the orchestrator decides (R11). Never UNAVAILABLE.
        state.emit(con, run, "gate.attention", f"{task['id']} {kind_label} needs attention: "
                   f"{outcome.get('summary', '')[:220]}", task_id=task["id"])
        state.update_task(con, run["id"], task["id"], status="blocked",
                          pause_reason=f"{kind_label} review needs attention: {outcome.get('summary', '')[:200]}")
        return
    elif verdict in ("UNAVAILABLE", "REVOKED"):
        state.emit(con, run, "gate.unavailable", f"{task['id']} {kind_label} {verdict}: {outcome.get('summary', '')[:400]}; "
                   "valid unrelated results are preserved", task_id=task["id"])
        if gate["kind"] == "checks":
            con.execute("UPDATE gates SET status='cancelled', stale_reason='checks unavailable' WHERE revision_id=? "
                        "AND status='waiting'", (gate["revision_id"],))
        state.update_task(con, run["id"], task["id"], status="blocked",
                          pause_reason=f"{kind_label} gate unavailable: {cut_reason(outcome.get('summary'), 400)}")
        return
    elif verdict == "BRIEF_DEFECT":
        state.update_task(con, run["id"], task["id"], status="paused", pause_reason=f"brief defect from {kind_label} review")
        state.emit(con, run, "gate.brief_defect", f"{task['id']} BRIEF_DEFECT from {kind_label} review: "
                   + (parsed.findings[0]["summary"][:140] if parsed and parsed.findings else ""), task_id=task["id"])
        return
    elif verdict == "CHANGES_REQUIRED":
        if gate["kind"] == "checks":
            con.execute("UPDATE gates SET status='cancelled', stale_reason='checks failed' WHERE revision_id=? AND status='waiting'",
                        (gate["revision_id"],))
        _converge(con, run, task, gate, outcome)
        return
    evaluate_acceptance(con, run, task["id"])


def _stable_task_findings(con, run: dict, task: dict, kind: str, findings: list[dict]) -> list[dict]:
    if kind in _FRESH_EXEMPT_KINDS:
        return findings
    return stable_codes(con, run, "run_id=? AND task_id=? AND gate_kind=?", (run["id"], task["id"], kind), findings)


def _upsert_finding(con, run, task, gate, f, outcome, carried: bool = False) -> None:
    fp = _fingerprint(f)
    existing = con.execute("SELECT id, state FROM findings WHERE run_id=? AND task_id=? AND gate_kind=? AND code=? "
                           "AND state IN ('open','minor')", (run["id"], task["id"], gate["kind"], f["code"])).fetchone()
    if "blocking" in f:
        # Convergence contract: blocking is the reviewer's call, not the severity's.
        new_state = "open" if f["blocking"] else "minor"
        f = {**f, "severity": "material" if f["blocking"] else "minor", "level": f.get("level") or f.get("severity")}
    else:
        new_state = "open" if f["severity"] == "material" else "minor"
    if existing:
        con.execute("UPDATE findings SET summary=?, location=?, action=?, fingerprint=?, gate_id=?, revision_id=?, "
                    "measurement_json=?, updated_at=?, state=?, level=? WHERE id=?",
                    (f["summary"], f.get("location"), f.get("action"), fp, gate["id"], gate["revision_id"],
                     dumps(f.get("measurement")) if f.get("measurement") else None, now_iso(), new_state,
                     f.get("level") or "high", existing["id"]))
        return
    fid = "F" + uuid.uuid4().hex[:10]
    reviewer = outcome.get("dispatch_id")
    producer = con.execute("SELECT dispatch_id FROM revisions WHERE id=?", (gate["revision_id"],)).fetchone()
    con.execute("INSERT INTO findings(id, dispatch_id, reviewer_dispatch_id, status, severity, summary, evidence_hash, created_at, "
                "run_id, task_id, gate_id, revision_id, gate_kind, code, fingerprint, location, category, action, "
                "measurement_json, state, origin_gate_id, updated_at, level) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (fid, producer["dispatch_id"] if producer else None, reviewer,
                 "accepted-material" if f["severity"] == "material" else "minor", f["severity"], f["summary"],
                 sha256_obj(f), now_iso(), run["id"], task["id"], gate["id"], gate["revision_id"], gate["kind"], f["code"], fp,
                 f.get("location"), "carried" if carried else gate["kind"], f.get("action"),
                 dumps(f.get("measurement")) if f.get("measurement") else None, new_state, gate["id"], now_iso(),
                 f.get("level") or "high"))


def _set_state(con, run, task, kind, code, new_state):
    con.execute("UPDATE findings SET state=?, updated_at=? WHERE run_id=? AND task_id=? AND gate_kind=? AND code=? AND state='open'",
                (new_state, now_iso(), run["id"], task["id"], kind, code))


def _max_rounds(run: dict, kind: str) -> int:
    g = run.get("gates") or {}
    return int({"code_review": g.get("code_review_max_rounds"), "visual": g.get("visual_review_max_rounds"),
                "checks": g.get("code_review_max_rounds")}.get(kind) or 2)


def _open_high(con, run: dict, task: dict, kind: str) -> bool:
    """Is an open blocking finding graded high? A finding recorded before
    levels existed has none and counts as high."""
    return con.execute("SELECT 1 FROM findings WHERE run_id=? AND task_id=? AND gate_kind=? AND state='open' "
                       "AND COALESCE(level, 'high')='high' LIMIT 1", (run["id"], task["id"], kind)).fetchone() is not None


def _final_fix_used(con, run: dict, task_id: str) -> bool:
    return con.execute("SELECT 1 FROM events WHERE run_id=? AND task_id=? AND kind='gate.final_fix_round' LIMIT 1",
                       (run["id"], task_id)).fetchone() is not None


def _verify_only(con, run: dict, gate: dict) -> bool:
    """A code review after the final fix round, or past the round budget, is
    verify-only: only a high finding blocks. Visual review keeps its own
    material|minor format and its escalation path."""
    if gate["kind"] != "code_review":
        return False
    return int(gate["round"] or 0) > _max_rounds(run, "code_review") or _final_fix_used(con, run, gate["task_id"])


def _defer_findings(con, run: dict, task: dict, gate: dict) -> None:
    """Verify-only review with no high finding: the open medium findings become
    follow-ups and the gate passes. The reviewer's own verdict stays in the summary."""
    rows = con.execute("SELECT code, level, location, summary FROM findings WHERE run_id=? AND task_id=? AND gate_kind=? "
                       "AND state='open'", (run["id"], task["id"], gate["kind"])).fetchall()
    con.execute("UPDATE findings SET state='deferred', updated_at=? WHERE run_id=? AND task_id=? AND gate_kind=? "
                "AND state='open'", (now_iso(), run["id"], task["id"], gate["kind"]))
    text = "; ".join(f"{r['code']} [{r['level'] or 'medium'}] {r['location'] or ''} {r['summary'][:100]}" for r in rows)
    con.execute("UPDATE gates SET verdict='PASS', summary=? WHERE id=?",
                (f"verify-only: CHANGES_REQUIRED with no high finding; {len(rows)} deferred as follow-ups", gate["id"]))
    state.emit(con, run, "gate.followups", f"{task['id']} {gate['kind']} passed its verify-only round; follow-ups to file: "
               f"{text or 'none'}", task_id=task["id"], payload={"findings": [dict(r) for r in rows]})


def _converge(con, run: dict, task: dict, gate: dict, outcome: dict) -> None:
    """Bounded convergence: fix round, or no-progress / budget -> one
    escalation -> pause with work preserved. With no high finding open, the
    budget buys one final fix round and a verify-only review instead."""
    maximum = _max_rounds(run, gate["kind"])
    repeats = int((state.pinned_config(run).get("verification") or {}).get("no_progress_repeats", 2))
    no_progress = _no_progress(con, run, task, gate, repeats)
    budget_spent = gate["round"] >= int(maximum)
    if (no_progress or budget_spent) and gate["kind"] == "code_review" \
            and not _open_high(con, run, task, gate["kind"]) and not _final_fix_used(con, run, task["id"]):
        why = "no progress on a repeated finding" if no_progress else "round budget spent"
        state.emit(con, run, "gate.final_fix_round", f"{task['id']} {gate['kind']}: {why} and every open "
                   "finding is medium or low; one final fix round, then a verify-only review where only a high "
                   "finding blocks", task_id=task["id"])
        deliver_findings(con, run, task, gate)
        return
    if gate["escalated"]:
        _pause(con, run, task, f"{gate['kind']} still CHANGES_REQUIRED after escalation")
        return
    if no_progress or budget_spent:
        why = "no progress on a repeated finding" if no_progress else f"round budget {maximum} spent"
        if not task["escalations_used"] and gate["kind"] != "checks":
            state.update_task(con, run["id"], task["id"], escalations_used=1)
            gid = _new_gate(con, run, task, gate["revision_id"], gate["kind"], gate["input_key"] + ":escalation", "queued",
                            escalated=1, round_no=gate["round"])
            kind = "review" if gate["kind"] == "code_review" else "visual_review"
            payload = {"gate_id": gid, "task_id": task["id"], "exclude_route": outcome.get("route"), "escalation": True}
            if gate["kind"] == "visual":
                payload["capture_gate_id"] = gate["id"]
            state.enqueue(con, run, kind, payload, dedup_key=f"escalate:{gid}", max_attempts=2)
            state.emit(con, run, "gate.escalated", f"{task['id']} {gate['kind']}: {why}; escalation 1/1 queued",
                       task_id=task["id"])
            return
        _pause(con, run, task, f"{gate['kind']}: {why}; escalation {'exhausted' if task['escalations_used'] else 'not applicable'}")
        return
    deliver_findings(con, run, task, gate)


def _no_progress(con, run, task, gate, repeats: int) -> bool:
    fps_now = {r["fingerprint"] for r in con.execute(
        "SELECT fingerprint FROM findings WHERE gate_id=? AND state='open'", (gate["id"],)).fetchall()}
    if not fps_now:
        return False
    history = con.execute("SELECT id FROM gates WHERE run_id=? AND task_id=? AND kind=? AND verdict='CHANGES_REQUIRED' "
                          "AND status IN ('done','stale') AND id!=? ORDER BY created_at DESC LIMIT ?",
                          (run["id"], task["id"], gate["kind"], gate["id"], repeats - 1)).fetchall()
    if len(history) < repeats - 1:
        return False
    for h in history:
        prior = {r["fingerprint"] for r in con.execute("SELECT fingerprint FROM findings WHERE origin_gate_id=? OR gate_id=?",
                                                       (h["id"], h["id"])).fetchall()}
        if fps_now != prior:  # two substantive RECHECKs must be identical, not merely overlapping
            return False
    return True


def _pause(con, run, task, reason: str) -> None:
    preserved = task["current_revision_id"]
    passing = [r["kind"] for r in con.execute("SELECT kind FROM gates WHERE revision_id=? AND verdict IN ('PASS','APPROVED') AND status='done'",
                                              (preserved,)).fetchall()]
    state.update_task(con, run["id"], task["id"], status="paused", pause_reason=reason)
    state.emit(con, run, "task.paused", f"PAUSED {task['id']}: {reason}; preserved {preserved}"
               + (f", passing {', '.join(passing)}" if passing else ""), task_id=task["id"],
               payload={"reason": reason, "preserved_revision": preserved, "passing": passing})


def worker_live(con, dispatch_id: str | None) -> bool:
    d = state.get_dispatch(con, dispatch_id) if dispatch_id else None
    if not d or d["status"] not in ("running", "launching"):
        return False
    if d.get("launcher") in ("herdr", "external"):
        return True
    if d.get("pid"):
        return pid_alive(d["pid"])
    if d.get("launcher") == "hc":
        # The terminal is open but its supervisor has not recorded its pid yet (it does within seconds).
        from datetime import datetime, timezone
        from office.util import parse_iso
        launched = d.get("launched_at")
        return bool(launched) and (datetime.now(timezone.utc) - parse_iso(launched)).total_seconds() < 120
    # Still launching (worktree setup, a Herdr start, a headless fallback): no pid
    # yet, but its launch job is about to start an agent in the task worktree. A
    # second session started now would run beside it.
    return d["status"] == "launching" and _launch_pending(con, d)


def live_task_session(con, run_id: str, task_id: str, exclude: str | None = None) -> str | None:
    """Any live or launching session of the task, current or not (one session per
    worktree): its dispatch id, or None. `exclude` is a session the caller is replacing
    and ends itself (a route restart). An external session whose lease was revoked is
    not counted: Office cannot stop it, the fence already rejects its submits, and the
    person who started it stops it."""
    for r in con.execute("SELECT d.id, d.launcher, l.revoked_at FROM dispatches d LEFT JOIN leases l ON l.id=d.lease_id "
                         "WHERE d.run_id=? AND d.task_id=? AND d.ended_at IS NULL AND d.status IN ('launching','running') "
                         "ORDER BY d.started_at DESC NULLS LAST", (run_id, task_id)):
        if r[0] == exclude or (r[1] == "external" and r[2]):
            continue
        if worker_live(con, r[0]):
            return r[0]
    return None


def _launch_pending(con, d: dict) -> bool:
    job = con.execute("SELECT * FROM outbox WHERE run_id=? AND kind='launch_agent' AND dedup_key=?",
                      (d["run_id"], f"launch:{d['id']}")).fetchone()
    if job is None:
        return False
    return job["status"] == "queued" or (job["status"] == "claimed" and jobs.claim_live(job))


def deliver_findings(con, run: dict, task: dict, gate: dict) -> None:
    """Route actionable findings: a live worker gets them on its next command;
    otherwise they wait for the orchestrator to run office rerun (R8)."""
    rows = con.execute("SELECT code, severity, location, summary FROM findings WHERE run_id=? AND task_id=? AND state='open' "
                       "ORDER BY created_at NULLS FIRST", (run["id"], task["id"])).fetchall()
    text = "; ".join(f"{r['code']} {r['location'] or ''} {r['summary'][:100]}" for r in rows[:6])
    state.update_task(con, run["id"], task["id"], status="changes_required")
    if contract.is_convergence(run):
        state.emit(con, run, "gate.recheck", f"RECHECK {gate['revision_id']}: {text}",
                   audience=f"task:{task['id']}", task_id=task["id"])
    else:
        state.emit(con, run, "gate.changes_required", f"CHANGES_REQUIRED {gate['revision_id']}: {text}",
                   audience=f"task:{task['id']}", task_id=task["id"])
    if worker_live(con, task["current_dispatch_id"]):
        state.enqueue(con, run, "notify_worker", {"dispatch_id": task["current_dispatch_id"], "task_id": task["id"],
                                                  "text": f"Findings on {gate['revision_id']}: run office status, fix, then office submit."},
                      dedup_key=f"notify:{gate['id']}", max_attempts=1)
        return
    # No live worker: the findings wait for the orchestrator, who chooses to
    # resume the earlier session or start a fresh one (R8). Nothing launches here.
    state.emit(con, run, "task.findings_queued", f"{task['id']} findings on {gate['revision_id']} are waiting for you: "
               f"office rerun {task['id']} --resume | --fresh", task_id=task["id"])


# ------------------------------------------------------------------ acceptance

def required_gates(con, run: dict, task: dict, rev_id: str) -> list[dict]:
    rows = con.execute("SELECT * FROM gates WHERE run_id=? AND task_id=? AND revision_id=? AND status!='cancelled' "
                       "ORDER BY created_at NULLS FIRST", (run["id"], task["id"], rev_id)).fetchall()
    latest: dict[str, dict] = {}
    for r in rows:
        r = dict(r)
        latest[r["kind"]] = r
    return list(latest.values())


_CANCELLED_BY_CHECKS = ("run_id=? AND task_id=? AND revision_id=? AND kind IN ('code_review','visual') "
                        "AND status='cancelled' AND stale_reason IN ('checks failed','checks unavailable')")


def _requeue_reviews_cancelled_by_checks(con, run: dict, task_id: str, rev_id: str) -> bool:
    """A failed or unavailable checks gate cancels the waiting reviews of its
    revision. Waiving checks lifts that reason, so those reviews run now: a
    waiver of checks never accepts a task with no independent review. Caller
    holds the tx."""
    cur = con.execute(f"UPDATE gates SET status='waiting', stale_reason=NULL WHERE {_CANCELLED_BY_CHECKS}",
                      (run["id"], task_id, rev_id))
    if cur.rowcount == 0:
        return False
    start_waiting(con, run, task_id, rev_id)
    state.emit(con, run, "gate.rerun", f"{task_id} review queued on {rev_id}: checks were waived, review is still required",
               task_id=task_id)
    return True


def _acceptance_outlook(con, run: dict, task_id: str) -> tuple | None:
    """What evaluating the task's acceptance would write now, or None. Reads only, so a caller can ask before it takes
    the write lock (#1699): ("requeue",), ("restack", why), ("removal", commit) or ("accept", revision, basis,
    waived kinds)."""
    from office import plans
    task = state.get_task(con, run["id"], task_id)
    rev_id = task["current_revision_id"]
    if not rev_id or task["status"] in ("accepted", "cancelled", "paused", "blocked"):
        return None
    rev = con.execute("SELECT * FROM revisions WHERE id=?", (rev_id,)).fetchone()
    if rev is None or rev["status"] != "current":
        return None
    from office import authority
    convergence = contract.is_convergence(run)
    waived = authority.waived(con, run["id"], task_id) if not convergence else set()
    if "checks" in waived and con.execute(f"SELECT 1 FROM gates WHERE {_CANCELLED_BY_CHECKS} LIMIT 1",
                                          (run["id"], task_id, rev_id)).fetchone():
        return ("requeue",)
    if acknowledged_no_change(con, rev_id):
        # #1138: nothing changed, so checks prove nothing about the accept criteria. Only an independent code
        # review PASS on this revision accepts it, whatever the contract, waiver or gate policy says.
        review = next((g for g in required_gates(con, run, task, rev_id) if g["kind"] == "code_review"), None)
        if review is None or review["status"] != "done" or review["verdict"] != "PASS":
            return None
    gates_now = [g for g in required_gates(con, run, task, rev_id) if g["kind"] not in waived]
    basis = "all required gates PASS"
    if convergence:
        # #337: the task gate is its checks; independent review happens per lane.
        basis = "checks APPROVED; lane convergence pending" if gates_now else "no checks declared; lane convergence pending"
        for g in gates_now:
            if g["kind"] == "checks" and (g["status"] != "done" or g["verdict"] != "APPROVED"):
                return None
        gates_now = []
    elif not gates_now and not waived:
        # A revision with no gate is accepted only when policy explicitly
        # requires none: the plan declared `checks: none`, the gear funds no
        # independent review, and nothing user-visible is in the acceptance.
        from office import visual
        explicit_none = task["checks"] == [] and not (run.get("gates") or {}).get("code_review")
        if not explicit_none or visual.applicability(con, run, task, [])["status"] != "not_applicable":
            return None
        basis = "no gate required by policy (checks: none; gear funds no review)"
    for g in gates_now:
        if g["status"] != "done" or g["verdict"] != "PASS":
            return None
        if g["kind"] == "visual" and g.get("evidence_status") not in ("COMPARABLE", "NOT_APPLICABLE"):
            return None
    if (rev["applied_version"] or 0) < task["contract_version"]:
        return None
    if con.execute("SELECT 1 FROM deliveries WHERE run_id=? AND task_id=? AND status IN ('queued','delivered')",
                   (run["id"], task_id)).fetchone():
        return None
    for dfct in plans.open_defects(con, run["id"]) if not convergence else plans.blocking_findings(con, run):
        ids = plans._task_ids_in(dfct.get("location") or "")
        if not ids or task_id in ids:
            return None
    for dep in task["depends"]:
        dt = state.get_task(con, run["id"], dep)
        if not dt or dt["status"] != "accepted":
            return None
    stale = stale_dependency(con, run, task)
    if stale:
        # Built on a dependency revision that was superseded before acceptance:
        # say so once per revision, or the task sits at `submitted` unexplained.
        said = con.execute("SELECT 1 FROM events WHERE run_id=? AND kind='task.restack_needed' AND task_id=? "
                           "AND summary LIKE ?", (run["id"], task_id, f"{task_id} {rev_id} %")).fetchone()
        return None if said else ("restack", f"{task_id} {rev_id} {stale}")
    from office import rebase_carry
    removal = rebase_carry.removal_verdict(con, run, rev["commit_sha"])
    if removal != "clean":  # a commit holding a removed task's work is never accepted (#1719)
        return ("removal", rev["commit_sha"]) if removal == "unchecked" else None
    return "accept", rev, basis, waived


def evaluate_acceptance(con, run: dict, task_id: str) -> bool:
    """The one acceptance evaluator. Caller holds the tx."""
    from office import dispatch as dispatch_mod
    outlook = _acceptance_outlook(con, run, task_id)
    if outlook is None:
        return False
    if outlook[0] == "restack":
        state.emit(con, run, "task.restack_needed", outlook[1], task_id=task_id)
        return False
    if outlook[0] == "removal":
        from office import rebase_carry
        rebase_carry.queue_removal_check(con, run, outlook[1])
        return False
    if outlook[0] == "requeue":
        _requeue_reviews_cancelled_by_checks(con, run, task_id, state.get_task(con, run["id"], task_id)["current_revision_id"])
        return False
    _, rev, basis, waived = outlook
    rev_id = rev["id"]
    state.update_task(con, run["id"], task_id, status="accepted", accepted_revision_id=rev_id,
                      accepted_producer_dispatch_id=rev["dispatch_id"], pause_reason=None)
    con.execute("UPDATE leases SET released_at=? WHERE run_id=? AND task_id=? AND released_at IS NULL AND revoked_at IS NULL",
                (now_iso(), run["id"], task_id))
    con.execute("UPDATE dispatches SET outcome='pending' WHERE id=? AND outcome IS NULL", (rev["dispatch_id"],))
    state.emit(con, run, "task.accepted", f"{task_id} accepted on {rev_id}"
               + (f" ({basis})" if basis != "all required gates PASS" else "")
               + (f" with user waiver of {', '.join(sorted(waived))}" if waived else ""), task_id=task_id,
               payload={"basis": basis, "waived": sorted(waived)})
    from office import prs
    prs.queue(con, run, task_id, "accepted", rev_id)
    reopen_stale_dependents(con, run, task_id, rev)
    dispatch_mod.start_stacked(con, run, task_id)
    for other in state.tasks(con, run["id"]):
        if task_id in other["depends"] and other["status"] == "submitted":
            evaluate_acceptance(con, run, other["id"])
    if contract.is_convergence(run):
        from office import convergence as convergence_mod
        convergence_mod.on_task_accepted(con, state.get_run(con, run["id"]), task_id)
        return True
    from office import integration
    integration.maybe_queue(con, run)
    return True


def reopen_stale_dependents(con, run: dict, task_id: str, rev) -> None:
    """`task_id` was just accepted on `rev`. Every transitive dependent that is
    accepted on a revision without it was built on the superseded one and can
    no longer land: reopen it to changes_required, naming the restack. Its
    accepted revision stays recorded (#294), and `office rerun <T> --resume`
    merges the new revision into its worktree. Caller holds the tx."""
    tasks = state.tasks(con, run["id"])
    downstream = {task_id}
    grew = True
    while grew:
        grew = False
        for t in tasks:
            if t["id"] not in downstream and downstream.intersection(t["depends"]):
                downstream.add(t["id"])
                grew = True
    reason = f"restack: {task_id} re-accepted on {rev['id']}"
    reopened = []
    from office import lane_repair
    for t in tasks:
        if t["id"] == task_id or t["id"] not in downstream or not t.get("accepted_revision_id"):
            continue
        # A lane repair whose amended checks run on its accepted commit is still that accepted work (#1784).
        rechecking = (t["status"] == "submitted" and t["current_revision_id"] == t["accepted_revision_id"]
                      and lane_repair.is_repair(t))
        if t["status"] != "accepted" and not rechecking:
            continue
        built = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (t["accepted_revision_id"],)).fetchone()
        if built is None or _is_ancestor(run, rev["commit_sha"], built["commit_sha"]):
            if built and lane_repair.is_repair(t) and unjudged_repair_checks(con, run, t):
                from office import plans  # the member came back with no new commit, so no restack runs its new checks
                plans.rerun_repair_checks(con, run, t["id"], f"p{run['plan_version']}")
            continue
        state.update_task(con, run["id"], t["id"], status="changes_required", pause_reason=reason)
        reopened.append(t)
    from office import rerun
    # After every reopen, so a dependent sees that its own dependency is no longer accepted (#1718).
    for t in reopened:
        held = rerun.restack_hold(con, run, t["id"])
        state.emit(con, run, "task.restack_needed", f"{t['id']} {t['accepted_revision_id']} {reason}; reopened: "
                   + (held or f"office rerun {t['id']} --resume merges it into the worktree first"), task_id=t["id"])
    if contract.is_convergence(run):
        from office import clean_restack
        # After reopening all descendants, only ready leaves of the dependency
        # frontier can compose. Re-acceptance of those tasks wakes the next level.
        for t in tasks:
            if t["id"] != task_id and t["id"] in downstream:
                clean_restack.queue(con, run, t["id"])


def _settled_submissions(con, run: dict) -> list[str]:
    return [t["id"] for t in con.execute(
        "SELECT t.id FROM tasks t WHERE t.run_id=? AND t.status='submitted' AND t.current_revision_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM gates g WHERE g.revision_id=t.current_revision_id "
        "AND g.status IN ('queued','running','waiting'))", (run["id"],)).fetchall()]


def acceptance_due(con, run: dict) -> bool:
    """Whether `reevaluate_submitted` would write anything. Reads only."""
    return any(_acceptance_outlook(con, run, tid) for tid in _settled_submissions(con, run))


def reevaluate_submitted(con, run: dict) -> list[str]:
    """Re-run acceptance for every submitted task whose current revision has no
    gate still pending. Acceptance is otherwise evaluated only when a gate ends,
    so a revision whose gates all ended while a plan review, blocking finding or
    pause held it would sit at `submitted` forever once that hold lifts.
    Returns the tasks accepted. Caller holds the tx."""
    return [tid for tid in _settled_submissions(con, run) if evaluate_acceptance(con, run, tid)]


def _superseded_dependencies(con, run: dict, task: dict):
    """(dep, dep task, task revision, dep revision) for each accepted direct dependency whose accepted revision the
    task's current revision does not contain. Reads only: it builds no recovery hint."""
    rev = con.execute("SELECT commit_sha, base_commit FROM revisions WHERE id=?",
                      (task.get("current_revision_id"),)).fetchone()
    if rev is None:
        return
    for dep in task["depends"]:
        dt = state.get_task(con, run["id"], dep)
        if not dt or dt["status"] != "accepted" or not dt.get("accepted_revision_id"):
            continue
        dep_rev = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (dt["accepted_revision_id"],)).fetchone()
        if dep_rev is None or _is_ancestor(run, dep_rev["commit_sha"], rev["commit_sha"]):
            continue
        yield dep, dt, rev, dep_rev


def has_superseded_dependency(con, run: dict, task: dict) -> bool:
    return next(_superseded_dependencies(con, run, task), None) is not None


def stale_dependency(con, run: dict, task: dict) -> str | None:
    """Why the task's current revision cannot be accepted although its
    dependencies are: it does not contain a dependency's accepted revision
    (it was built on, or stacked onto, a revision that review superseded)."""
    for dep, dt, rev, dep_rev in _superseded_dependencies(con, run, task):
        base = rev["base_commit"]
        if base and _is_ancestor(run, base, rev["commit_sha"]):
            built = con.execute("SELECT id FROM revisions WHERE run_id=? AND task_id=? AND commit_sha=?",
                                (run["id"], dep, base)).fetchone()
            on = f"built on {dep} {built['id']}" if built else f"built on {dep} {base[:7]}"
        else:
            # A recorded base is metadata, never proof of containment. Name the
            # graph's common bases if that metadata is stale; criss-cross history
            # can have more than one and none may be invented as the sole base.
            common = paths.git(Path(run["repo_root"]), "merge-base", "--all", rev["commit_sha"],
                               dep_rev["commit_sha"], check=False).splitlines()
            on = ("history shares base " + (", ".join(c[:7] for c in common) or "unknown")
                  + f" with {dep}; recorded base {(base or 'unknown')[:7]} is not an ancestor")
        from office import rerun
        return (f"{on}, but {dep} was accepted on {dt['accepted_revision_id']} ({dep_rev['commit_sha'][:7]}); "
                f"recorded task base {(base or 'unknown')[:7]}; restack: {rerun.recovery_hint(con, run, task['id'])}; "
                "the rerun merges accepted dependencies first")
    return None


def _is_ancestor(run: dict, ancestor: str, descendant: str) -> bool:
    return paths.is_ancestor(run["repo_root"], ancestor, descendant)


def derive_status(con, run: dict, task: dict) -> str:
    if task.get("accepted_revision_id") and task["accepted_revision_id"] == task.get("current_revision_id"):
        return "accepted"
    if task.get("current_revision_id"):
        pending = con.execute("SELECT 1 FROM gates WHERE revision_id=? AND status IN ('queued','running','waiting')",
                              (task["current_revision_id"],)).fetchone()
        if pending:
            return "submitted"
    if worker_live(con, task.get("current_dispatch_id")):
        return "running"
    return "planned" if not task.get("current_dispatch_id") else "changes_required"


# ------------------------------------------------------------------ closeout

def owning_jobs(con, run: dict, gate) -> list[dict]:
    """The queued or claimed jobs that can still finish `gate`. A task or plan
    gate's job names it in its payload. An integration gate is created by the
    integrate job while it runs, so its owner is an integrate job claimed no
    later than the gate was created. Unrelated jobs in the run never count."""
    if gate["subject"] == "integration":
        rows = con.execute("SELECT * FROM outbox WHERE run_id=? AND kind='integrate' "
                           "AND status='claimed' AND (claimed_at IS NULL OR claimed_at<=?)",
                           (run["id"], gate["created_at"])).fetchall()
        # The review's own jobs name the gate: the supervise job of a launched reviewer and a queued re-run.
        rows += con.execute("SELECT * FROM outbox WHERE run_id=? AND kind IN ('review_supervise','review_fallback',"
                            "'integration_review') AND status IN ('queued','claimed') AND payload_json LIKE ?",
                            (run["id"], f'%"{gate["id"]}"%')).fetchall()
    elif gate["kind"] == "self_review_subagent":
        # A self-review subagent gate is created and run inline by its lane's convergence review job, whose
        # payload names the lane gate, not this one: that job is its owner (#961). Only a lane holding its task.
        from office import convergence
        lanes = {s["id"] for s in convergence.all_scopes(con, run) if gate["task_id"] in s["tasks"]}
        rows = [r for r in con.execute("SELECT * FROM outbox WHERE run_id=? AND kind='convergence_review' "
                                       "AND status IN ('queued','claimed')", (run["id"],)).fetchall()
                if (json.loads(r["payload_json"] or "{}") or {}).get("scope") in lanes]
        # The supervise job of its launched reviewer and a queued re-run name the gate.
        rows += con.execute("SELECT * FROM outbox WHERE run_id=? AND kind IN ('review_supervise','review_fallback') "
                            "AND status IN ('queued','claimed') AND payload_json LIKE ?",
                            (run["id"], f'%"{gate["id"]}"%')).fetchall()
    else:
        rows = con.execute("SELECT * FROM outbox WHERE run_id=? AND status IN ('queued','claimed') "
                           "AND payload_json LIKE ?", (run["id"], f'%"{gate["id"]}"%')).fetchall()
    return [dict(r) for r in rows]


def owner_state(con, run: dict, gate) -> tuple[str, str]:
    """Who can still finish an open gate, by the same ownership truth reclaim
    uses (#404): ("queued" | "alive" | "unknown" | "dead" | "reviewer" | "none", detail).
    A claimed job whose owner cannot be proven dead still owns the gate."""
    from office.util import ALIVE, DEAD
    if con.execute("SELECT 1 FROM dispatches WHERE gate_id=? AND ended_at IS NULL", (gate["id"],)).fetchone():
        return "reviewer", "a reviewer is running"
    found = None
    for job in owning_jobs(con, run, gate):
        if job["status"] == "queued":
            return "queued", f"job {job['id']} is queued"
        liveness, why = jobs.claim_state(job)
        if liveness == ALIVE:
            return "alive", f"job {job['id']} is running ({why})"
        if liveness != DEAD:
            found = ("unknown", f"job {job['id']} owner liveness unknown: {why}; it is not reclaimed")
        elif found is None:
            found = ("dead", f"job {job['id']}'s worker is gone ({why}); the next office command retries or fails it")
    return found or ("none", "no job is queued or running")


def orphaned_gates(con, run: dict) -> list[tuple[dict, dict]]:
    """Open task and lane gates whose job already failed, with no other owner: left by a
    runtime that failed a dead worker's job without settling its gate (#404). A lane gate also counts when
    its job finished without settling it: nothing else ever runs that review, so it would stay queued with no
    next step (#1022). [(gate, ended job)]"""
    out = []
    for g in con.execute("SELECT * FROM gates WHERE run_id=? AND subject IN ('task','lane') AND status IN ('queued','running')",
                         (run["id"],)).fetchall():
        g = dict(g)
        if owner_state(con, run, g)[0] != "none":
            continue
        ended = "('failed','done')" if g["subject"] == "lane" else "('failed')"
        row = con.execute(f"SELECT id FROM outbox WHERE run_id=? AND status IN {ended} AND payload_json LIKE ? "
                          "ORDER BY finished_at DESC NULLS LAST LIMIT 1", (run["id"], f'%"{g["id"]}"%')).fetchone()
        if row is not None:
            out.append((g, state.get_job(con, row["id"])))
    return out


def superseded_integration_gate(con, run: dict, gate) -> bool:
    """A check or review of a composed revision that integration has since
    replaced. Its verdict can no longer matter, so it never blocks close."""
    if gate["subject"] != "integration":
        return False
    commit = ((state.get_run(con, run["id"]).get("landing") or {}).get("integration") or {}).get("commit")
    return bool(commit) and gate["input_key"] != f"integration:{commit}"


def close_blockers(con, run: dict) -> list[str]:
    from office import plans
    out = []
    for t in state.tasks(con, run["id"]):
        if t["status"] not in ("accepted", "cancelled"):
            out.append(f"{t['id']} is {t['status']}")
    # A task a later plan removed never gets another session, so nobody is left to apply its amendment (#1709).
    pending = con.execute("SELECT amendment_id, task_id FROM deliveries WHERE run_id=? AND status IN ('queued','delivered') "
                          "AND task_id NOT IN (SELECT id FROM tasks WHERE run_id=? AND status='cancelled') "
                          "ORDER BY amendment_id, task_id", (run["id"], run["id"])).fetchall()
    if pending:
        named = ", ".join(f"{r['amendment_id']} ({r['task_id']})" for r in pending[:4])
        out.append(f"{UNAPPLIED_PREFIX} not applied: {named}" + (f" and {len(pending) - 4} more" if len(pending) > 4 else ""))
    open_gates = [g for g in
                  con.execute("SELECT * FROM gates WHERE run_id=? AND status IN ('queued','running','waiting') ORDER BY created_at, id",
                              (run["id"],)) if not superseded_integration_gate(con, run, g)]
    if open_gates:
        out.append("reviews are still running")
        out.append("open gates: " + ", ".join(f"{g['id']} ({g['kind']})" for g in open_gates[:4])
                   + (f" and {len(open_gates) - 4} more" if len(open_gates) > 4 else ""))
    if contract.is_convergence(run):
        from office import convergence
        out.extend(convergence.close_blockers(con, run))
    elif plans.open_defects(con, run["id"]):
        out.append("a plan defect is open")
    rs = plans.review_state(con, run)
    if rs["required"] and rs["pending"]:
        out.append("a plan re-review is pending")
    from office import integration
    integ = integration.status(con, run)
    if integ["required"] and integ["status"] != "accepted":
        out.append(f"{INTEGRATION_PREFIX}{integ['status']}")
    return out


# The close blockers a hand-composed handoff settles (#729): the user composed the integration from the accepted
# revisions themselves and hands that PR over, so Office's own integration and pending deltas no longer apply.
UNAPPLIED_PREFIX = "amendment delivered but"
INTEGRATION_PREFIX = "integration "


_PR_REF = re.compile(r"/pull/\d+/?$|/merge_requests/\d+/?$|^#\d+$")


def is_pr_ref(ref: str | None) -> bool:
    """A pull or merge request: the only handoff that can stand in for a hand-composed integration (#729)."""
    return bool(ref and _PR_REF.search(ref.strip()))


# Integration states a hand composition replaces. `waiting` (tasks not accepted) and `converging` (lane reviews
# open) are not: the work itself is unfinished, and their own blockers say so.
HAND_COMPOSABLE = ("blocked", "conflict", "pending", "stale")


def composed_by_hand_blockers(blockers: list[str]) -> tuple[list[str], list[str]]:
    """(blockers a `--handoff` close still has, blockers the hand-composed handoff settles)."""
    exact = {INTEGRATION_PREFIX + s for s in HAND_COMPOSABLE}
    settled = [b for b in blockers if b in exact or b.startswith(UNAPPLIED_PREFIX + " not applied: ")]
    return [b for b in blockers if b not in settled], settled


def landing_state(con, run: dict, handoff: str | None) -> dict:
    from office import integration
    commit = integration.final_commit(con, run)
    if not commit:
        return {"status": "none", "detail": "no accepted work"}
    recorded = state.get_run(con, run["id"]).get("landing") or {}
    repo = Path(run["repo_root"])
    # A landing record covers the integration it names. When the integration
    # moved afterwards, the record says nothing about the current one. Records
    # from an older Office name no integration and keep their old meaning.
    def tree(c: str) -> str:
        return paths.git(repo, "rev-parse", f"{c}^{{tree}}", check=False)

    merged = recorded.get("merged")
    if merged:
        landed = merged.get("integration_commit")
        if landed and tree(landed) != tree(commit):
            return {"status": "pending", "detail": f"the landing at {merged['commit'][:12]} is for integration "
                    f"{landed[:12]}, but the accepted integration is now {commit[:12]}: office land", "commit": commit}
        return {"status": "landed", "detail": f"task PRs merged at {merged['commit'][:12]}", "commit": merged["commit"]}
    if recorded.get("delivered"):
        previewed = ((recorded.get("deployed") or {}).get("preview") or {}).get("tree")
        if previewed and previewed != tree(commit):
            return {"status": "pending", "detail": f"the preview deploy was of another tree ({previewed[:12]}) than the "
                    f"accepted integration {commit[:12]}: office land --preview", "commit": commit}
        return {"status": "landed", "detail": recorded["delivered"], "commit": commit}
    for target in ("origin/main", "main", "origin/master", "master"):
        proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", target], capture_output=True, text=True, encoding="utf-8")
        if proc.returncode != 0:
            continue
        if _is_ancestor(run, commit, proc.stdout.strip()):
            return {"status": "landed", "detail": f"{commit[:12]} is in {target}", "commit": commit, "target": target}
        return {"status": "pending", "detail": f"{commit[:12]} is not in {target}; open a PR or pass --handoff <ref>",
                "commit": commit, "target": target}
    return {"status": "pending", "detail": "no default branch found; pass --handoff <ref>", "commit": commit}
