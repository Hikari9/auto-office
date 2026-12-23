"""Route learning (#300): outcomes, attribution, comparable evidence, learned eligibility.

The learner reads runs.db and nothing else. It derives one outcome per ended
executor/worker dispatch, attributes a failure before it counts against a route,
and pools the outcomes into per-route evidence for the adaptive scorer
(`office.adaptive`). It is a contextual Beta-Bernoulli recommender: each route
keeps a success posterior whose prior is the benchmark, and comparable local
outcomes take over as their effective sample grows.

What the learner may not change lives here as code constants, not config:
the success definition (`derive_outcomes`), the attribution classes and their
learning weights (`ATTRIBUTION_WEIGHT`), and the maturity and replay rules that
gate an automatic eligibility change (`eligibility_transitions`). A change to
any of them is a code change that goes through review.

Discovery trials (#494) are ordinary executor dispatches to the learner. What a
trial adds is attribution: `trial_attempts` reads the immutable
`route_discovery_events` by `attempt_id` (never the mutable probe cache), so a
launch failure, a probe or quota block, or an unsupported effort is not charged
to the model, and a later probe of the same key cannot change how an earlier
trial is read. Nothing here writes `adapter_trust_acts` or lifts quarantine:
an accepted trial is quality evidence, not trust.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from datetime import datetime, timezone

from office import db, scoring, storage_rules, task_descriptors

LEARNER_VERSION = "route-learner-2-task"

ADAPTIVE_ROLES = ("executor", "worker")

# A trial that ended before any work belongs to the invocation or the environment,
# never to the model, whatever reason class its events record.
TRIAL_LAUNCH_STATES = ("launch-failed", "fell-back")
# Trial states that need no gate result: the trial already ended.
_TRIAL_ENDED = {"accepted", "rejected", *TRIAL_LAUNCH_STATES, "abandoned"}
UNSUPPORTED_EFFORT = "unsupported-model-effort"

# Learning authority per attribution class. A plan, environment, or reviewer
# defect is not the route's failure; mixed and unknown teach at reduced weight.
ATTRIBUTION_WEIGHT = {"route": 1.0, "mixed": 0.5, "unknown": 0.25, "plan": 0.0, "environment": 0.0, "reviewer": 0.0}

_ROUTE_FINDING_CATEGORIES = {"code_review", "checks", "visual", "carried", "convergence"}
_PLAN_FINDING_CATEGORIES = {"plan", "requirement-contradiction", "false-contract-assumption",
                            "double-scope-ownership", "unsafe-or-unauthorized-action", "brief"}
_MATERIAL = {"material", "major", "high", "critical"}
# outcome_labels.primary_attribution (protocol/telemetry-learning.md classes) -> learner class.
_LABEL_ATTRIBUTION = {"model": "route", "harness": "route", "adapter": "route", "planner": "plan", "brief": "plan",
                      "repository": "plan", "environment": "environment", "environment/network": "environment",
                      "quota": "environment", "quota/account": "environment", "verification": "reviewer",
                      "unknown": "unknown"}

# Eligibility maturity bar. A transition needs all of: this much attributed
# evidence, outcomes from this many runs, a posterior bound past the threshold,
# and a held-out replay that agrees.
MIN_EFFECTIVE_SAMPLES = 10.0
MIN_RUNS = 3
PROMOTE_LOWER_BOUND = 0.60
DEMOTE_UPPER_BOUND = 0.30
# The benchmark prior counts for less here than in ranking: eligibility is a
# claim about this route's own record.
ELIGIBILITY_PRIOR_STRENGTH = 4.0
HOLDOUT_FRACTION = 0.2
MIN_HOLDOUT = 2

# Evidence pooling defaults (calibration values; config may override them).
DEFAULTS = {
    "prior_strength": 8.0,            # pseudo-observations the benchmark prior is worth
    "other_playbook_weight": 0.5,     # outcome from another task shape
    "size_mismatch_weight": 0.75,     # outcome from another size class (both known)
    "fix_kind_weight": 0.75,          # fresh vs fix dispatch mismatch
    "stale_harness_major_weight": 0.25,
    "half_life_days": 120.0,
    "descriptor_domain_mismatch_weight": 0.60,
    "descriptor_modality_mismatch_weight": 0.75,
    "descriptor_unknown_weight": 0.75,
}


def _ts(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cols(con, table: str) -> set[str]:
    return db.column_names(con, table)


def route_key(harness, model, effort) -> str:
    """Evidence identity: harness x invocation model x effort. The harness major is
    kept beside it so a major change reads as stale evidence, not a new route."""
    return f"{harness}/{model}@{effort}"


def candidate_key(c: dict) -> str:
    return route_key(c.get("harness"), c.get("invocation_model_id") or c.get("model_id"), c.get("effort"))


def _split_triple(triple: str) -> tuple[str | None, str | None, str | None, str | None]:
    """harness@version/model@effort -> (harness, major, model, effort)."""
    try:
        head, rest = triple.split("/", 1)
        harness, _, version = head.partition("@")
        model, _, effort = rest.rpartition("@")
        return harness, scoring.harness_major(version), model, effort
    except ValueError:
        return None, None, None, None


# ------------------------------------------------------------------ discovery trials (#494)

def _table(con, name: str) -> bool:
    return name in db.table_names(con)


def _dicts(cursor) -> list[dict]:
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def fingerprint_route(event: dict) -> str | None:
    """The exact route an event's recorded fingerprint names: harness x invocation model x effort."""
    try:
        fp = json.loads(event.get("fingerprint_json") or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(fp, dict) or not fp.get("harness") or not fp.get("invocation_model_id"):
        return None
    return route_key(fp["harness"], fp["invocation_model_id"], fp.get("effort"))


def trial_attempts(con: sqlite3.Connection, run_id: str | None = None) -> dict[str, dict]:
    """attempt_id -> one discovery trial, read from the append-only `route_discovery_events`.

    A trial is an attempt that has a `trial-*` event. Everything the learner knows
    about it (its dispatch, route, fallback, probe outcome, launch failure and
    whether it already ended) comes from the events under that attempt id, with
    the `route_trials` row joined only for its id and status. The probe cache is
    never read: it is mutable, and a later probe of the same key must not change
    how an earlier trial is attributed."""
    if not _table(con, "route_discovery_events"):
        return {}
    where, args = "", ()
    if run_id is not None:
        where, args = " AND run_id=?", (run_id,)
    events = _dicts(con.execute(
        "SELECT * FROM route_discovery_events WHERE attempt_id IN (SELECT attempt_id FROM route_discovery_events "
        f"WHERE kind LIKE 'trial-%'{where}) ORDER BY seq", args))
    attempts: dict[str, dict] = {}
    for e in events:
        attempts.setdefault(e["attempt_id"], {"attempt_id": e["attempt_id"], "events": []})["events"].append(e)
    by_dispatch, by_id = {}, {}
    if _table(con, "route_trials"):
        for r in _dicts(con.execute("SELECT id, dispatch_id, status, outcome, fallback_route FROM route_trials")):
            if r["dispatch_id"]:
                by_dispatch[r["dispatch_id"]] = r
            by_id[r["id"]] = r
    for a in attempts.values():
        evs = a["events"]
        trial = [e for e in evs if e["kind"].startswith("trial-")]
        probes = [e for e in evs if e["kind"] in ("probe-result", "probe-cache-hit")]
        first, last = trial[0], trial[-1]
        dispatch_id = next((e["dispatch_id"] for e in trial if e["dispatch_id"]), None)
        row = by_dispatch.get(dispatch_id) or by_id.get(a["attempt_id"])
        failed = next((e for e in reversed(trial) if e["kind"] == "trial-launch-failed"), None)
        probe = probes[-1] if probes else None
        reason_class = (failed or {}).get("reason_class") or (
            probe.get("reason_class") if probe and probe.get("outcome") == "fail" else None)
        a.update(
            last=last, run_id=first["run_id"], task_id=first["task_id"], role=first["role"], dispatch_id=dispatch_id,
            route=first["candidate_route"], learner_route=fingerprint_route(first), probe_key=first["probe_key"],
            primary_route=first["primary_route"], fallback_route=first["fallback_route"] or (row or {}).get("fallback_route"),
            policy_digest=first["policy_digest"], state=last["kind"][len("trial-"):],
            terminal=any(e["kind"] in ("trial-accepted", "trial-rejected") for e in trial),
            reason_class=reason_class, trial_row=row,
            probe={"outcome": probe["outcome"], "reason_class": probe["reason_class"],
                   "freshness": probe["probe_freshness"], "source_attempt_id": probe["source_attempt_id"]} if probe else None)
    return attempts


def trial_by_dispatch(con: sqlite3.Connection, run_id: str | None = None) -> dict[str, dict]:
    return {a["dispatch_id"]: a for a in trial_attempts(con, run_id).values() if a["dispatch_id"]}


def launch_failure_attribution(trial: dict) -> tuple[str, float, str]:
    """(class, confidence, provenance) for a trial that ended before any work.

    The model never ran its task, so none of these is a model failure: a launch
    failure, a probe transient, an auth or quota block, a missing permission or
    isolation, an unsupported model/effort and a conformance failure of the
    invocation are all the invocation's or the environment's."""
    reason = trial.get("reason_class")
    return "environment", 0.9, "trial ended before any work" + (f" ({reason})" if reason else "")


def unsupported_routes(con: sqlite3.Connection) -> dict[str, dict]:
    """Exact routes a recorded attempt confirmed unsupported, route key -> evidence.

    Read from the events, one key per harness x model x effort: an unsupported
    `high` says nothing about `medium`, and the key carries the effort. A later
    pass or accepted trial of the same route (a harness upgrade, say) lifts the mark."""
    if not _table(con, "route_discovery_events"):
        return {}
    out: dict[str, dict] = {}
    for e in _dicts(con.execute(
            "SELECT * FROM route_discovery_events WHERE (reason_class=? AND (kind='trial-launch-failed' OR "
            "(kind='probe-result' AND outcome='fail'))) OR kind='trial-accepted' OR "
            "(kind IN ('probe-result','probe-cache-hit') AND outcome IN ('pass','cache-hit:pass')) ORDER BY seq",
            (UNSUPPORTED_EFFORT,))):
        route = fingerprint_route(e)
        if not route:
            continue
        if e["reason_class"] == UNSUPPORTED_EFFORT:
            out[route] = {"attempt_id": e["attempt_id"], "event_id": e["id"], "kind": e["kind"], "at": e["created_at"],
                          "probe_key": e["probe_key"]}
        else:
            out.pop(route, None)
    return out


def record_trial_outcomes(con: sqlite3.Connection, outcomes: list[dict] | None = None) -> list[dict]:
    """Append `trial-accepted` / `trial-rejected` for each trial whose gate result is now recorded.

    `gates.py` does not know about trials, so the learner records a trial's
    terminal outcome the first time it observes the result: the trial dispatch's
    work was accepted, or it was settled without being accepted. The terminal
    event and the `route_trials` status are written in one savepoint inside the
    caller's transaction. The unique terminal index makes a second observation a
    no-op, never a second event, and no existing event is updated or deleted.
    A trial that ended before any work (launch failure, fallback, abandonment)
    has no gate result and is left as its own events recorded it."""
    from office import route_policy
    trials = trial_by_dispatch(con)
    if not trials:
        return []
    by_dispatch = {o["dispatch_id"]: o for o in (derive_outcomes(con) if outcomes is None else outcomes)}
    written = []
    for dispatch_id, trial in trials.items():
        outcome = by_dispatch.get(dispatch_id)
        row = trial["trial_row"] or {}
        if (trial["terminal"] or trial["state"] in _TRIAL_ENDED or row.get("status") in _TRIAL_ENDED
                or outcome is None or not outcome["work"]):
            continue
        if not con.in_transaction:
            raise ValueError("record_trial_outcomes requires the caller's db.transaction")
        kind = "trial-accepted" if outcome["success"] else "trial-rejected"
        last = trial["last"]
        con.execute("SAVEPOINT trial_terminal")
        try:
            event_id = route_policy.record_event(
                con, kind=kind, attempt_id=trial["attempt_id"], origin="job", policy_digest=trial["policy_digest"],
                probe_key=trial["probe_key"], reason=f"trial gate result observed: {outcome['attribution_provenance']}",
                run_id=trial["run_id"], plan_version=last["plan_version"], task_id=trial["task_id"],
                dispatch_id=dispatch_id, role=trial["role"], fingerprint_json=last["fingerprint_json"],
                candidate_route=trial["route"], primary_route=trial["primary_route"],
                fallback_route=trial["fallback_route"], probe_freshness=last["probe_freshness"],
                allocation_json=last["allocation_json"], outcome="accepted" if outcome["success"] else "rejected",
                detail=f"{outcome['attribution']} attribution, learn weight {outcome['learn_weight']}")
            if row:
                con.execute("UPDATE route_trials SET status=?, outcome=?, updated_at=? WHERE id=?",
                            ("accepted" if outcome["success"] else "rejected", kind[len("trial-"):],
                             datetime.now(timezone.utc).isoformat(), row["id"]))
        except (sqlite3.IntegrityError, ValueError) as exc:
            con.execute("ROLLBACK TO trial_terminal")
            con.execute("RELEASE trial_terminal")
            if isinstance(exc, ValueError):
                continue  # a malformed recorded event: this trial cannot be recorded, the others still are
            if con.execute("SELECT 1 FROM route_discovery_events WHERE attempt_id=? AND kind IN "
                           "('trial-accepted','trial-rejected')", (trial["attempt_id"],)).fetchone():
                continue  # observed already: a second observation is a no-op
            raise
        con.execute("RELEASE trial_terminal")
        written.append({"event_id": event_id, "kind": kind, "attempt_id": trial["attempt_id"], "dispatch_id": dispatch_id})
    return written


def attempt_history(con: sqlite3.Connection, *, run_id: str | None = None, task_id: str | None = None,
                    role: str | None = None, include_unbound: bool = False, limit: int = 20) -> list[dict]:
    """Per-attempt audit history, newest attempt last: every event under each attempt id.

    `run_id`/`task_id`/`role` scope it to one run's attempts. `include_unbound` adds attempts
    that name no run, task or role (a manual probe). Read-only."""
    if not _table(con, "route_discovery_events"):
        return []
    clauses, args = [], []
    if run_id is not None:
        clauses.append("(run_id=?" + (" OR run_id IS NULL" if include_unbound else "") + ")")
        args.append(run_id)
    for column, value in (("task_id", task_id), ("role", role)):
        if value is not None:
            clauses.append(f"({column}=?" + (f" OR {column} IS NULL" if include_unbound else "") + ")")
            args.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    # This run's own attempts come before unbound ones, so a pile of manual probes cannot push them out.
    ids = [r[0] for r in sorted(con.execute(
        f"SELECT attempt_id, MIN(seq) FROM route_discovery_events{where} GROUP BY attempt_id "
        "ORDER BY MAX(CASE WHEN run_id IS NULL THEN 1 ELSE 0 END), MIN(seq) DESC LIMIT ?", (*args, limit)).fetchall(), key=lambda r: r[1])]
    attempts = []
    for attempt_id in ids:
        events = _dicts(con.execute("SELECT * FROM route_discovery_events WHERE attempt_id=? ORDER BY seq", (attempt_id,)))
        first = events[0]
        attempts.append({
            "attempt_id": attempt_id, "run_id": first["run_id"], "plan_version": first["plan_version"],
            "task_id": first["task_id"], "origin": first["origin"], "policy_digest": first["policy_digest"],
            "probe_key": first["probe_key"], "route": first["candidate_route"], "reason": first["reason"],
            "dispatches": sorted({e["dispatch_id"] for e in events if e["dispatch_id"]}),
            "events": [{k: e[k] for k in ("id", "kind", "origin", "dispatch_id", "probe_freshness", "outcome",
                                          "reason_class", "source_attempt_id", "created_at")}
                       for e in events]})
    return attempts


def live_trial(con: sqlite3.Connection, dispatch_id: str | None) -> dict | None:
    """The trial a dispatch is running, while it is still in flight: {route, fallback, status}."""
    if not dispatch_id or not _table(con, "route_trials"):
        return None
    row = con.execute("SELECT route, fallback_route, status FROM route_trials WHERE dispatch_id=? "
                      "AND status IN ('reserved','launched','submitted')", (dispatch_id,)).fetchone()
    return {"route": row[0], "fallback": row[1], "status": row[2]} if row else None


# ------------------------------------------------------------------ outcomes

def derive_outcomes(con: sqlite3.Connection) -> list[dict]:
    """One outcome per ended executor/worker dispatch whose result is known.

    success: a revision this dispatch produced became the task's accepted revision.
    failure: it did not, and the task has since moved on (accepted through another
    dispatch, cancelled, relaunched) or the run ended. A dispatch whose task is
    still in flight is undetermined and yields nothing.

    A discovery trial dispatch (#494) is read the same way, with one addition: a
    trial that ended before any work is attributed from its recorded events to the
    invocation or environment, at zero learning weight, whatever the dispatch's
    own exit looked like. `trial` names the attempt on an outcome that was one.
    """
    dcols = _cols(con, "dispatches")
    if "task_id" not in dcols:
        return []
    opt = lambda c: c if c in dcols else f"NULL AS {c}"  # noqa: E731 - older schemas
    rows = con.execute(
        "SELECT d.id, d.run_id, d.role, d.task_id, d.triple, d.harness, d.model, d.effort, d.started_at, d.ended_at, "
        f"{opt('terminal_classification')}, {opt('exit_code')}, d.outcome, d.attribution, {opt('stall_kind')}, "
        f"d.money_actual, {opt('descriptor_json')}, {opt('size_class')} FROM dispatches d "
        "WHERE d.role IN ('executor','worker') AND d.ended_at IS NOT NULL "
        "ORDER BY d.ended_at NULLS FIRST, d.id").fetchall()
    if not rows:
        return []
    have_runs = _cols(con, "runs")
    runs = {}
    if {"playbook", "phase"} <= have_runs:
        for r in con.execute("SELECT id, playbook, phase, risk_json FROM runs").fetchall():
            try:
                size = (json.loads(r[3] or "{}") or {}).get("size_class")
            except ValueError:
                size = None
            runs[r[0]] = {"playbook": r[1], "phase": r[2], "size_class": size}
    tasks = {}
    if "accepted_revision_id" in _cols(con, "tasks"):
        for t in con.execute("SELECT run_id, id, status, accepted_revision_id FROM tasks").fetchall():
            tasks[(t[0], t[1])] = {"status": t[2], "accepted": t[3]}
    revs: dict[str, list[str]] = {}
    if "dispatch_id" in _cols(con, "revisions"):
        for r in con.execute("SELECT id, dispatch_id FROM revisions WHERE dispatch_id IS NOT NULL").fetchall():
            revs.setdefault(r[1], []).append(r[0])
    gates: dict[str, list[tuple[str, str]]] = {}
    if "revision_id" in _cols(con, "gates"):
        # A convergence-contract gate that could not run has a runtime status and no verdict.
        status = "COALESCE(verdict, review_status)" if "review_status" in _cols(con, "gates") else "verdict"
        for g in con.execute(f"SELECT revision_id, kind, {status} FROM gates WHERE revision_id IS NOT NULL").fetchall():
            gates.setdefault(g[0], []).append((g[1], g[2]))
    fcols = _cols(con, "findings")
    findings: dict[str, list[tuple]] = {}
    if {"revision_id", "category", "state"} <= fcols:
        convergence = {"contract", "blocking", "root_cause"} <= fcols
        extra = ", contract, blocking, root_cause" if convergence else ""
        for f in con.execute(f"SELECT revision_id, dispatch_id, category, severity, state{extra} FROM findings").fetchall():
            if convergence and f[5] == "convergence-v1":
                # #337: blocking, not severity, says a finding held progression;
                # a lane finding belongs to its owner's producing dispatch; a
                # plan-class root cause is the plan's, not the route's.
                category = f[7] if f[7] in _PLAN_FINDING_CATEGORIES else f[2]
                severity = "material" if f[6] else "minor"
                key = f[1] or f[0]
                if key:
                    findings.setdefault(key, []).append((category, severity, f[4]))
                continue
            key = f[0] or f[1]
            if key:
                findings.setdefault(key, []).append((f[2], f[3], f[4]))
    labels = {r[0]: r[1] for r in con.execute(
        "SELECT dispatch_id, primary_attribution FROM outcome_labels WHERE primary_attribution IS NOT NULL").fetchall()}
    starts: dict[tuple, list[str]] = {}
    for r in rows:
        starts.setdefault((r[1], r[3]), []).append(r[8] or "")
    trials = trial_by_dispatch(con)

    out = []
    for (did, run_id, role, task_id, triple, harness, model, effort, started, ended, term, exit_code, outcome,
         attribution, stall, money, descriptor_raw, dispatched_size) in rows:
        t_h, t_major, t_model, t_effort = _split_triple(triple or "")
        harness, model, effort = harness or t_h, model or t_model, effort or t_effort
        if not harness or not model:
            continue
        run = runs.get(run_id, {})
        task = tasks.get((run_id, task_id), {})
        my_revs = revs.get(did, [])
        success = bool(task.get("accepted") and task["accepted"] in my_revs)
        later = any(s > (started or "") for s in starts.get((run_id, task_id), []))
        settled = success or later or task.get("status") in ("accepted", "cancelled") \
            or run.get("phase") in ("closed", "abandoned")
        if not settled:
            continue
        rounds = sum(1 for rid in my_revs for kind, verdict in gates.get(rid, [])
                     if kind == "code_review" and verdict == "CHANGES_REQUIRED")
        checks_failed = sum(1 for rid in my_revs for kind, verdict in gates.get(rid, [])
                            if kind == "checks" and verdict in ("CHANGES_REQUIRED", "RECHECK"))
        trial = trials.get(did)
        if success:
            attr, conf, prov = "route", 1.0, "accepted revision"
        elif trial and not my_revs and (trial["state"] in (*TRIAL_LAUNCH_STATES, "abandoned") or trial["reason_class"]):
            attr, conf, prov = launch_failure_attribution(trial)
        else:
            attr, conf, prov = attribute_failure(
                label=labels.get(did), task_status=task.get("status"), run_phase=run.get("phase"),
                term=term, outcome=outcome, attribution=attribution, stall=stall, exit_code=exit_code,
                has_revision=bool(my_revs), rounds=rounds, checks_failed=checks_failed,
                gate_verdicts=[v for rid in my_revs for _, v in gates.get(rid, [])],
                findings=[f for key in [*my_revs, did] for f in findings.get(key, [])])
        s, e = _ts(started), _ts(ended)
        wall = (e - s).total_seconds() if s and e and e >= s else None
        weight = 1.0 if success else ATTRIBUTION_WEIGHT[attr] * (0.5 + 0.5 * conf)
        try:
            descriptor = json.loads(descriptor_raw or "{}")
            descriptor = descriptor if isinstance(descriptor, dict) else {}
        except (TypeError, ValueError):
            descriptor = {}
        out.append({
            "dispatch_id": did, "run_id": run_id, "task_id": task_id, "role": role,
            "descriptor": descriptor,
            "route": route_key(harness, model, effort), "harness_major": t_major,
            "playbook": run.get("playbook"),
            "size_class": task_descriptors.recorded_size(dispatched_size) or descriptor.get("task_size") or run.get("size_class"),
            "kind": "fix" if len(starts.get((run_id, task_id), [])) > 1 and
                    min(starts[(run_id, task_id)]) < (started or "") else "fresh",
            "success": success, "attribution": attr, "attribution_confidence": round(conf, 2),
            "attribution_provenance": prov, "learn_weight": round(weight, 4),
            "review_rounds": rounds, "wall_seconds": wall,
            "money_actual": float(money) if isinstance(money, (int, float)) else None,
            "ended_at": ended, "work": bool(my_revs),
            "trial": {"attempt_id": trial["attempt_id"], "state": trial["state"], "reason_class": trial["reason_class"],
                      "fallback_route": trial["fallback_route"], "probe_key": trial["probe_key"]} if trial else None,
        })
    return out


def attribute_failure(*, label, task_status, run_phase, term, outcome, attribution, stall, exit_code,
                      has_revision, rounds, checks_failed, gate_verdicts, findings) -> tuple[str, float, str]:
    """(class, confidence, provenance) for a dispatch that did not land.

    Only route-attributed evidence teaches at full weight. Recorded labels win
    over heuristics; the heuristics read findings, gate verdicts and the
    dispatch's own terminal record."""
    if label and label in _LABEL_ATTRIBUTION:
        return _LABEL_ATTRIBUTION[label], 0.9, f"outcome label: {label}"
    if task_status == "cancelled":
        return "plan", 0.8, "task cancelled by a plan change"
    if outcome == "environment_failure" or stall:
        return "environment", 0.8, f"dispatch recorded {stall or outcome}"
    if not has_revision:
        if term in ("signal", "lost"):
            return "environment", 0.6, f"session {term} before any submission"
        if run_phase == "abandoned":
            return "unknown", 0.5, "run abandoned before any submission"
        if exit_code not in (None, 0) or term == "nonzero":
            return "mixed", 0.5, "harness exited nonzero before any submission"
        return "mixed", 0.4, "ended without submitting"
    material = [(cat, sev) for cat, sev, st in findings if st != "retracted" and (sev or "") in _MATERIAL]
    route_hit = any(cat in _ROUTE_FINDING_CATEGORIES for cat, _ in material)
    plan_hit = any(cat in _PLAN_FINDING_CATEGORIES for cat, _ in material)
    if route_hit and plan_hit:
        return "mixed", 0.6, "material code and plan findings"
    if plan_hit:
        return "plan", 0.7, "material plan/brief findings only"
    if route_hit:
        return "route", 0.8, "material code-review findings"
    if rounds or checks_failed:
        return "route", 0.6, f"{rounds} review and {checks_failed} check rejection(s)"
    if gate_verdicts and all(v == "UNAVAILABLE" for v in gate_verdicts):
        return "reviewer", 0.6, "review unavailable"
    if run_phase == "abandoned":
        return "unknown", 0.5, "run abandoned"
    return "unknown", 0.3, "no attributable evidence"


def episodes(outcomes: list[dict]) -> list[dict]:
    """Group dispatch outcomes into task-route episodes: the learning unit.

    A task that needs a fix round on the same route is one episode with two
    attempts, not a failure plus a success. The episode succeeds when one of its
    dispatches landed. A failed episode takes the most authoritative failure
    attribution among its dispatches (route > mixed > unknown > others)."""
    order = {"route": 5, "mixed": 4, "unknown": 3, "reviewer": 2, "environment": 1, "plan": 0}
    groups: dict[tuple, list[dict]] = {}
    for o in outcomes:
        groups.setdefault((o["run_id"], o["task_id"], o["route"]), []).append(o)
    out = []
    for (run_id, task_id, route), rows in groups.items():
        rows.sort(key=lambda o: o.get("ended_at") or "")
        success = any(o["success"] for o in rows)
        if success:
            attr, conf, prov, weight = "route", 1.0, "task landed on this route", 1.0
        else:
            worst = max(rows, key=lambda o: (order[o["attribution"]], o["attribution_confidence"]))
            attr, conf, prov = worst["attribution"], worst["attribution_confidence"], worst["attribution_provenance"]
            weight = ATTRIBUTION_WEIGHT[attr] * (0.5 + 0.5 * conf)
        walls = [o["wall_seconds"] for o in rows if o.get("wall_seconds")]
        money = [o["money_actual"] for o in rows if o.get("money_actual") is not None]
        last = rows[-1]
        out.append({
            "run_id": run_id, "task_id": task_id, "route": route, "role": last["role"],
            "harness_major": last.get("harness_major"), "playbook": last.get("playbook"),
            "size_class": last.get("size_class"), "kind": rows[0].get("kind"),
            "descriptor": last.get("descriptor") if all(o.get("descriptor") == last.get("descriptor") for o in rows) else {},
            "success": success, "attribution": attr, "attribution_confidence": conf,
            "attribution_provenance": prov, "learn_weight": round(weight, 4),
            "attempts": len(rows), "review_rounds": sum(o["review_rounds"] for o in rows),
            "wall_seconds": sum(walls) if walls else None, "money_actual": sum(money) if money else None,
            "dispatch_ids": [o["dispatch_id"] for o in rows], "ended_at": last.get("ended_at"),
        })
    out.sort(key=lambda e: (e.get("ended_at") or "", e["route"]))
    return out


# ------------------------------------------------------------------ evidence

def comparability(outcome: dict, context: dict, cfg: dict) -> float:
    """How much an outcome from `outcome`'s context says about `context`."""
    w = 1.0
    if context.get("playbook") and outcome.get("playbook") and outcome["playbook"] != context["playbook"]:
        w *= cfg["other_playbook_weight"]
    if context.get("size_class") and outcome.get("size_class") and outcome["size_class"] != context["size_class"]:
        w *= cfg["size_mismatch_weight"]
    if context.get("dispatch_kind") and outcome.get("kind") and outcome["kind"] != context["dispatch_kind"]:
        w *= cfg["fix_kind_weight"]
    current, past = context.get("task_descriptor") or {}, outcome.get("descriptor") or {}
    if current:
        if not past:
            w *= cfg["descriptor_unknown_weight"]
        else:
            if current.get("domain") and past.get("domain") and current["domain"] != past["domain"]:
                w *= cfg["descriptor_domain_mismatch_weight"]
            if current.get("modality") and past.get("modality") and current["modality"] != past["modality"]:
                w *= cfg["descriptor_modality_mismatch_weight"]
    return w


def evidence_for(outcomes: list[dict], candidates: list[dict], context: dict, *, as_of: str,
                 config: dict | None = None) -> dict:
    """Per candidate key: weighted local evidence comparable to `context`, over
    task-route episodes (`episodes`).

    Weights multiply attribution authority, context comparability, recency
    (half-life), and staleness when the harness major differs from the
    candidate's. Returned numbers are JSON-ready and are what the scorer and the
    audit record read; the raw outcome rows never enter a routing decision."""
    cfg = {**DEFAULTS, **(config or {})}
    now = _ts(as_of) or datetime.now(timezone.utc)
    want = {}
    for c in candidates:
        want.setdefault(candidate_key(c), scoring.harness_major(c.get("harness_version")))
    thresholds = {candidate_key(c): (c.get("price_fields") or {}).get("prompt_token_threshold")
                  for c in candidates}
    stats = {}
    eps = episodes(outcomes)
    for key, major in want.items():
        s = f = n = rounds = attempts = 0.0
        walls, money, runs, raw = [], [], set(), 0
        stale = 0.0
        attributions: dict[str, int] = {}
        for o in eps:
            if o["route"] != key:
                continue
            raw += 1
            attributions[o["attribution"]] = attributions.get(o["attribution"], 0) + (0 if o["success"] else 1)
            w = o["learn_weight"] * comparability(o, context, cfg)
            ended = _ts(o.get("ended_at"))
            if ended:
                age_days = max(0.0, (now - ended).total_seconds() / 86400.0)
                w *= 0.5 ** (age_days / cfg["half_life_days"])
            if o.get("harness_major") and major and o["harness_major"] != major:
                w *= cfg["stale_harness_major_weight"]
                stale += 1
            if w <= 0:
                continue
            n += w
            if o["success"]:
                s += w
            else:
                f += w
            rounds += w * o["review_rounds"]
            attempts += w * o["attempts"]
            runs.add(o["run_id"])
            # Per attempt: the scorer multiplies by expected attempts itself.
            if o.get("wall_seconds"):
                walls.append(o["wall_seconds"] / o["attempts"])
            if o.get("money_actual") is not None:
                threshold = thresholds.get(key)
                if type(threshold) is int and threshold > 0:
                    now_bucket = task_descriptors.bucket(context.get("task_descriptor"), threshold)
                    past_bucket = task_descriptors.bucket(o.get("descriptor"), threshold)
                    if now_bucket is None or now_bucket != past_bucket:
                        continue
                money.append(o["money_actual"] / o["attempts"])
        stats[key] = {
            "n_raw": raw, "n_effective": round(n, 3), "successes": round(s, 3), "failures": round(f, 3),
            "runs": len(runs), "review_rounds_mean": round(rounds / n, 3) if n else None,
            "attempts_mean": round(attempts / n, 3) if n else None,
            "wall_seconds_median": _median(walls), "money_actual_median": _median(money),
            "stale_outcomes": int(stale), "failure_attribution": attributions,
        }
    return {"as_of": now.isoformat(), "learner_version": LEARNER_VERSION, "context": dict(context),
            "pooling": cfg, "routes": stats}


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    v = sorted(values)
    mid = len(v) // 2
    return round(v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2, 3)


def beta_bounds(successes: float, failures: float, prior_p: float, strength: float) -> tuple[float, float, float]:
    """Posterior mean and a ~90% normal-approximation interval for a Beta posterior."""
    a = strength * prior_p + successes
    b = strength * (1 - prior_p) + failures
    mean = a / (a + b)
    var = a * b / ((a + b) ** 2 * (a + b + 1))
    sd = math.sqrt(var)
    return mean, max(0.0, mean - 1.645 * sd), min(1.0, mean + 1.645 * sd)


# ------------------------------------------------------------------ learned eligibility

def ensure_schema(con: sqlite3.Connection) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS learned_eligibility(id TEXT PRIMARY KEY, route TEXT NOT NULL, "
                "role TEXT NOT NULL, state TEXT NOT NULL, previous_state TEXT, evidence_json TEXT NOT NULL, "
                "replay_json TEXT NOT NULL, learner_version TEXT NOT NULL, created_at TEXT NOT NULL)")
    had_audit = _has_table(con, "route_audit")
    con.execute("CREATE TABLE IF NOT EXISTS route_audit(id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT, role TEXT, "
                "phase TEXT NOT NULL, plan_version INTEGER, decision_hash TEXT, policy_version TEXT, "
                "learner_version TEXT, seed TEXT, primary_route TEXT, dispatched_route TEXT, explored INTEGER, "
                "disclosure_json TEXT NOT NULL, created_at TEXT NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS route_attributions(dispatch_id TEXT PRIMARY KEY, run_id TEXT, "
                "route TEXT NOT NULL, success INTEGER NOT NULL, attribution TEXT NOT NULL, confidence REAL NOT NULL, "
                "provenance TEXT, learn_weight REAL NOT NULL, learner_version TEXT NOT NULL, derived_at TEXT NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS route_audit_retention(id INTEGER PRIMARY KEY CHECK(id=1), "
                "through_created_at TEXT NOT NULL, through_rowid INTEGER NOT NULL, last_run_at TEXT)")
    # Without these indexes the route_audit reads scan the whole table (disclosure_json is ~25 KB a row).
    # A table created just now is empty, so its indexes cost nothing and are safe inside a caller's
    # transaction. An existing table is indexed by ensure_audit_indexes, which never runs inside one.
    if not had_audit:
        for ddl in AUDIT_INDEXES:
            con.execute(ddl)
    else:
        ensure_audit_indexes(con)


def _has_table(con: sqlite3.Connection, name: str) -> bool:
    return name in db.table_names(con)


def audit_indexes_missing(con: sqlite3.Connection) -> bool:
    """True when route_audit exists but lacks one of AUDIT_INDEXES. A cheap catalog read."""
    if not _has_table(con, "route_audit"):
        return False
    have = db.index_names(con, "route_audit")
    return any(m.group(1) not in have for m in (re.search(r"EXISTS (\w+) ON", ddl) for ddl in AUDIT_INDEXES))


def ensure_audit_indexes(con: sqlite3.Connection) -> bool:
    """One-time build of the route_audit indexes on a database that predates them.

    Each CREATE INDEX reads the whole table, so on a large runs.db it holds the write lock for tens of
    seconds. It therefore runs only on an autocommit connection (db.connect calls it before handing the
    connection out) and is a no-op inside any caller's transaction and on a budgeted connection (one with a
    lock_deadline), so the first hook after an upgrade cannot run into its timeout. Returns True when it built something, and False
    when another process holds the write lock (it never raises for a locked database).
    """
    if con.in_transaction or getattr(con, "lock_deadline", None) is not None:
        return False  # a budgeted connection (the prompt hook's) never builds: it would outlive its budget
    if not audit_indexes_missing(con):
        return False
    try:
        for ddl in AUDIT_INDEXES:
            con.execute(ddl)
    except sqlite3.OperationalError as exc:
        # Another process holds the write lock (most likely it is building these same indexes). Skip: a
        # later connect retries, and an index that was built already stays (each CREATE INDEX is atomic).
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            return False
        raise
    return True


# ------------------------------------------------------------------ route_audit indexes and retention

# role/phase/created_at serves recent_exploration and route_probe.rolling; run_id/role serves the
# per-run explored count in candidates; created_at serves the retention sweep.
AUDIT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS route_audit_role_phase_created ON route_audit(role, phase, created_at)",
    "CREATE INDEX IF NOT EXISTS route_audit_run_role ON route_audit(run_id, role)",
    "CREATE INDEX IF NOT EXISTS route_audit_created ON route_audit(created_at)",
)
RECENT_EXPLORATION_SQL = ("SELECT explored FROM route_audit WHERE role=? AND phase IN ('plan','dispatch','reroute') "
                          "ORDER BY created_at DESC, rowid DESC LIMIT ?")

AUDIT_RETENTION_DAYS = 14.0          # older rows keep every column; only disclosure_json is compacted
AUDIT_RETENTION_ENV = "OFFICE_ROUTE_AUDIT_RETENTION_DAYS"  # a number of days, or "off"
AUDIT_COMPACT_BATCH = 100            # rows rewritten per transaction
AUDIT_COMPACT_INTERVAL_S = 60.0      # at most one opportunistic batch a minute
_AUDIT_KEEP_KEY_BYTES = 1024         # a disclosure key larger than this is dropped on compaction
_AUDIT_COMPACT_MIN_BYTES = 4096      # smaller disclosures are not worth rewriting


def audit_retention_days(days: float | None = None) -> float | None:
    """The retention window in days, or None when compaction is switched off."""
    import os
    if days is not None:
        return float(days)
    raw = (os.environ.get(AUDIT_RETENTION_ENV) or "").strip().lower()
    if raw in ("off", "none", "never"):
        return None
    try:
        value = float(raw) if raw else AUDIT_RETENTION_DAYS
    except ValueError:
        return AUDIT_RETENTION_DAYS
    return value if value >= 0 else AUDIT_RETENTION_DAYS


def compact_disclosure(text: str) -> str | None:
    """The compact form of one disclosure, or None when it is small, unparseable or already compact.

    Keeps every top-level key whose JSON is small and records the dropped keys, so a reader that
    uses .get() on the heavy ones (slate, evidence tables) sees them absent, not wrong."""
    import json
    if len(text) < _AUDIT_COMPACT_MIN_BYTES:
        return None
    try:
        audit = json.loads(text)
    except ValueError:
        return None
    if not isinstance(audit, dict) or "compacted" in audit:
        return None
    kept = {k: v for k, v in audit.items() if len(json.dumps(v, sort_keys=True, default=str)) <= _AUDIT_KEEP_KEY_BYTES}
    dropped = sorted(set(audit) - set(kept))
    return json.dumps({**kept, "compacted": {"original_bytes": len(text), "dropped": dropped}},
                      sort_keys=True, default=str)


def compact_route_audit(con: sqlite3.Connection, *, days: float | None = None, batch: int = AUDIT_COMPACT_BATCH,
                        now: datetime | None = None) -> dict:
    """Compact one batch of route_audit rows older than the window. The caller owns the transaction.

    Resumes after a watermark (created_at, rowid) kept in route_audit_retention, so a pass never
    re-reads rows it already handled. Only disclosure_json changes: the decision columns stay."""
    from datetime import timedelta
    ensure_schema(con)
    window = audit_retention_days(days)
    out = {"scanned": 0, "compacted": 0, "done": True, "enabled": window is not None}
    if window is None:
        return out
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=window)).isoformat(timespec="microseconds")
    mark = con.execute("SELECT through_created_at, through_rowid FROM route_audit_retention WHERE id=1").fetchone()
    after_created, after_rowid = (mark[0], mark[1]) if mark else ("", 0)
    rows = con.execute("SELECT rowid, created_at, disclosure_json FROM route_audit "
                       "WHERE created_at < ? AND (created_at, rowid) > (?, ?) ORDER BY created_at, rowid LIMIT ?",
                       (cutoff, after_created, after_rowid, batch)).fetchall()
    for rowid, _created, text in rows:
        compact = compact_disclosure(text)
        if compact is not None:
            con.execute("UPDATE route_audit SET disclosure_json=? WHERE rowid=?", (compact, rowid))
            out["compacted"] += 1
    out["scanned"] = len(rows)
    out["done"] = len(rows) < batch
    last = (rows[-1][1], rows[-1][0]) if rows else (after_created, after_rowid)
    con.execute("INSERT INTO route_audit_retention(id, through_created_at, through_rowid, last_run_at) "
                "VALUES(1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET through_created_at=excluded.through_created_at, "
                "through_rowid=excluded.through_rowid, last_run_at=excluded.last_run_at",
                (last[0], last[1], now.isoformat(timespec="microseconds")))
    return out


def compact_route_audit_all(con: sqlite3.Connection, *, days: float | None = None, batch: int = AUDIT_COMPACT_BATCH,
                            max_batches: int | None = None, now: datetime | None = None) -> dict:
    """Run batches to the end of the window, one short write transaction each (for gc or a manual sweep)."""
    from office import db
    total = {"scanned": 0, "compacted": 0, "batches": 0, "done": True, "enabled": True}
    while max_batches is None or total["batches"] < max_batches:
        with db.transaction(con, rules=(storage_rules.ROUTE_LEARNING,)):
            step = compact_route_audit(con, days=days, batch=batch, now=now)
        total["batches"] += 1
        total["scanned"] += step["scanned"]
        total["compacted"] += step["compacted"]
        total["enabled"] = step["enabled"]
        total["done"] = step["done"]
        if step["done"]:
            break
    return total


def maybe_compact_route_audit(con: sqlite3.Connection, *, now: datetime | None = None) -> dict | None:
    """The opportunistic path: one small batch, at most once an interval. Never raises into the caller."""
    from office.util import parse_iso
    now = now or datetime.now(timezone.utc)
    try:
        if audit_retention_days() is None:
            return None
        mark = con.execute("SELECT last_run_at FROM route_audit_retention WHERE id=1").fetchone()
        if mark and mark[0] and (now - parse_iso(mark[0])).total_seconds() < AUDIT_COMPACT_INTERVAL_S:
            return None
        return compact_route_audit(con, now=now)
    except (sqlite3.Error, ValueError):
        return None


def current_eligibility(con: sqlite3.Connection, role: str) -> dict[str, dict]:
    """route key -> latest learned eligibility event for `role` (absent = no learned change)."""
    try:
        rows = con.execute("SELECT id, route, state, created_at FROM learned_eligibility WHERE role=? "
                           "ORDER BY created_at, rowid", (role,)).fetchall()
    except sqlite3.OperationalError:
        return {}
    out = {}
    for r in rows:
        out[r[1]] = {"event_id": r[0], "state": r[2], "at": r[3]}
    return {k: v for k, v in out.items() if v["state"] != "neutral"}


def _route_samples(outcomes: list[dict], key: str) -> list[dict]:
    return [o for o in outcomes if o["route"] == key and (o["success"] or o["attribution"] == "route")]


def replay_check(samples: list[dict], direction: str, prior_p: float, strength: float) -> dict:
    """Fit on the oldest outcomes, test the change on the newest held-out slice.

    A promotion is validated when the held-out success rate stays at or above the
    promotion bound and the fitted posterior predicts the holdout no worse than the
    benchmark prior alone (log loss). A demotion mirrors it. The learner never
    tunes on the holdout."""
    ordered = sorted(samples, key=lambda o: o.get("ended_at") or "")
    k = max(MIN_HOLDOUT, int(round(len(ordered) * HOLDOUT_FRACTION)))
    train, hold = ordered[:-k], ordered[-k:]
    if len(train) < 3 or len(hold) < MIN_HOLDOUT:
        return {"validated": False, "reason": "not enough outcomes to hold any out", "train": len(train),
                "holdout": len(hold)}
    s = sum(1 for o in train if o["success"])
    fitted, _, _ = beta_bounds(s, len(train) - s, prior_p, strength)
    hold_rate = sum(1 for o in hold if o["success"]) / len(hold)

    def logloss(p):
        p = min(max(p, 1e-3), 1 - 1e-3)
        return -sum(math.log(p) if o["success"] else math.log(1 - p) for o in hold) / len(hold)
    learned, prior = logloss(fitted), logloss(prior_p)
    if direction == "promote":
        ok = hold_rate >= PROMOTE_LOWER_BOUND and learned <= prior
    else:
        ok = hold_rate <= DEMOTE_UPPER_BOUND + 0.15 and learned <= prior
    return {"validated": ok, "train": len(train), "holdout": len(hold), "holdout_success_rate": round(hold_rate, 3),
            "fitted_p": round(fitted, 3), "logloss_learned": round(learned, 4), "logloss_prior": round(prior, 4),
            "reason": "held-out outcomes agree" if ok else "held-out outcomes do not support the change"}


def eligibility_transitions(outcomes: list[dict], routes: dict[str, dict], current: dict[str, dict], *,
                            strength: float = ELIGIBILITY_PRIOR_STRENGTH) -> list[dict]:
    """Learned eligibility changes the evidence now supports.

    `routes`: route key -> {"prior_p": benchmark prior}. Only route-attributed
    failures and successes count (a brief or environment defect never moves a
    route). A route moves when its weighted sample, run spread, posterior bound
    and held-out replay all clear the maturity bar; it moves back to neutral when
    a standing change no longer holds. Factual gates (capabilities, floors,
    quota, quarantine) are not inputs here and cannot be changed by it."""
    out = []
    for key, info in sorted(routes.items()):
        samples = _route_samples(outcomes, key)
        n = len(samples)
        s = sum(1 for o in samples if o["success"])
        runs = len({o["run_id"] for o in samples})
        prior_p = info.get("prior_p", 0.5)
        mean, lo, hi = beta_bounds(s, n - s, prior_p, strength)
        evidence = {"samples": n, "successes": s, "runs": runs, "posterior_mean": round(mean, 3),
                    "lower_90": round(lo, 3), "upper_90": round(hi, 3), "prior_p": round(prior_p, 3)}
        state = (current.get(key) or {}).get("state", "neutral")
        target = None
        if n >= MIN_EFFECTIVE_SAMPLES and runs >= MIN_RUNS:
            if lo >= PROMOTE_LOWER_BOUND:
                target = "learned-eligible"
            elif hi <= DEMOTE_UPPER_BOUND:
                target = "learned-ineligible"
        if target is None and state != "neutral":
            # A standing change no longer supported reverts once mature evidence disagrees.
            if n >= MIN_EFFECTIVE_SAMPLES and not (
                    (state == "learned-eligible" and lo >= PROMOTE_LOWER_BOUND - 0.1)
                    or (state == "learned-ineligible" and hi <= DEMOTE_UPPER_BOUND + 0.1)):
                out.append({"route": key, "state": "neutral", "previous_state": state, "evidence": evidence,
                            "replay": {"validated": True, "reason": "standing change no longer supported"}})
            continue
        if target is None or target == state:
            continue
        replay = replay_check(samples, "promote" if target == "learned-eligible" else "demote", prior_p, strength)
        if not replay["validated"]:
            continue
        out.append({"route": key, "state": target, "previous_state": state, "evidence": evidence, "replay": replay})
    return out


def refresh(con: sqlite3.Connection, role_priors: dict[str, dict[str, dict]] | None = None) -> list[dict]:
    """Persist derived attributions and apply validated eligibility transitions.

    Called at run close/abandon inside the caller's transaction. It first records
    the terminal outcome of every trial whose gate result is now in (see
    `record_trial_outcomes`). It never touches `adapter_trust_acts`: learned
    eligibility is a separate, replay-validated state, and trust and quarantine
    stay with the user. Every
    transition is an append-only `learned_eligibility` row (auditable); a later
    row reverses it. `role_priors`: role -> route key -> {"prior_p"}; when omitted
    the routes seen in outcomes get a neutral 0.5 prior."""
    ensure_schema(con)
    outcomes = derive_outcomes(con)
    record_trial_outcomes(con, outcomes)
    now = datetime.now(timezone.utc).isoformat()
    for o in outcomes:
        con.execute("INSERT INTO route_attributions(dispatch_id, run_id, route, success, attribution, confidence, "
                    "provenance, learn_weight, learner_version, derived_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(dispatch_id) DO UPDATE SET run_id=excluded.run_id, route=excluded.route, "
                    "success=excluded.success, attribution=excluded.attribution, confidence=excluded.confidence, "
                    "provenance=excluded.provenance, learn_weight=excluded.learn_weight, "
                    "learner_version=excluded.learner_version, derived_at=excluded.derived_at",
                    (o["dispatch_id"], o["run_id"], o["route"], int(o["success"]), o["attribution"],
                     o["attribution_confidence"], o["attribution_provenance"], o["learn_weight"], LEARNER_VERSION, now))
    written = []
    for role in ADAPTIVE_ROLES:
        role_outcomes = [e for e in episodes(outcomes) if e["role"] == role]
        priors = (role_priors or {}).get(role) or {o["route"]: {"prior_p": 0.5} for o in role_outcomes}
        for t in eligibility_transitions(role_outcomes, priors, current_eligibility_all(con, role)):
            row_id = "LE" + uuid.uuid4().hex[:12]
            con.execute("INSERT INTO learned_eligibility VALUES(?,?,?,?,?,?,?,?,?)",
                        (row_id, t["route"], role, t["state"], t["previous_state"], json.dumps(t["evidence"]),
                         json.dumps(t["replay"]), LEARNER_VERSION, now))
            written.append({"id": row_id, "role": role, **t})
    return written


def current_eligibility_all(con: sqlite3.Connection, role: str) -> dict[str, dict]:
    """Like current_eligibility, but keeps neutral rows (the transition base)."""
    try:
        rows = con.execute("SELECT id, route, state, created_at FROM learned_eligibility WHERE role=? "
                           "ORDER BY created_at, rowid", (role,)).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {r[1]: {"event_id": r[0], "state": r[2], "at": r[3]} for r in rows}


def recent_exploration(con: sqlite3.Connection, role: str, window: int = 20) -> list[bool]:
    """Whether each of the last `window` adaptive decisions for `role` explored (newest last)."""
    try:
        rows = con.execute(RECENT_EXPLORATION_SQL, (role, window)).fetchall()
    except sqlite3.OperationalError:
        return []
    return [bool(r[0]) for r in reversed(rows)]
