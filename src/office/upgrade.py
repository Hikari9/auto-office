"""Move a run across a MINOR or MAJOR release line (#223).

A run is pinned to MAJOR.MINOR, and PATCH releases on that line reach it with
no action. Crossing a line is explicit: `office upgrade [run] [--to X.Y]`
dry-runs by default and `--apply` commits. It refuses while a dispatch or job
is live, restamps queued jobs, runs any registered line migrations, and
records `run.upgraded` with the from/to lines. Requirements, plans, tasks,
gates, amendments and authorizations are not touched. The rollback path is the
same command with `--to <previous line>`, allowed only to a line the run was
on before.
"""
from __future__ import annotations

import sqlite3

from office import db, frontdoor, state, version
from office.result import Result
from office.state import Refused
from office.storage import hooks as storage_hooks
from office.util import dumps, loads, now_iso, short

# (from_line, to_line) -> fn(con, run). Runs inside the upgrade transaction,
# after the additive runs.db migration `db.connect` already applied. 3.1 -> 3.2
# needs none: every 3.2 column is nullable and additive. 3.2 -> 3.3 needs none
# either: schema v5 is additive, and a run keeps the review contract pinned in
# its gates_json (none recorded = v3.1), so an upgraded run is never converted.
# 3.3 -> 3.4 needs none: no stored review record changes meaning, and a closed
# plan review simply stays closed. A run mid-way through a plan-review state
# 3.4 no longer has is refused instead (`_plan_review_blocker`). 3.4 -> 3.5 needs
# none: onboarding (#484) adds only a user-level config key and new commands.
MIGRATIONS: dict[tuple[str, str], object] = {}


def _plan_review_blocker(con, run: dict, dest: str) -> str | None:
    """Why `run` cannot cross onto `dest` yet, or None (#418). From 3.4, plan
    review is initial-only and its round cap leaves findings to the
    orchestrator, so a 3.3 run waiting on an operator plan decision, stopped by
    one, or re-reviewing after APPROVED finishes that on its own line first."""
    from office import contract, plans
    if version.release_key(dest) < version.release_key("3.4") or not contract.is_convergence(run):
        return None
    pr = run.get("plan_review") or {}
    if pr.get("ended") or not pr.get("required"):
        return None
    reopened = any(g.get("verdict") == "APPROVED" and g.get("review_status") == contract.COMPLETED
                   for g in plans.plan_gates(con, run["id"]))
    if pr.get("status") in ("escalated", "stopped"):
        return f"its plan review is {pr['status']} at the round cap (office decide plan ...)"
    if reopened:
        return "its plan review reopened after APPROVED and has not closed"
    return None


def _prior_lines(con, run_id: str) -> set[str]:
    rows = con.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='run.upgraded'", (run_id,)).fetchall()
    return {(loads(r["payload_json"]) or {}).get("from") for r in rows} - {None}


def blockers(con, run_id: str) -> list[str]:
    """Live dispatches and claimed jobs, named, that an upgrade must not strand."""
    out = []
    for r in con.execute("SELECT d.id, d.kind, d.task_id, d.status, t.status AS task_status, "
                         "t.accepted_producer_dispatch_id AS accepted_producer "
                         "FROM dispatches d LEFT JOIN tasks t ON t.run_id=d.run_id AND t.id=d.task_id "
                         "WHERE d.run_id=? AND d.ended_at IS NULL "
                         "AND d.status IN ('launching','running') ORDER BY d.started_at NULLS FIRST", (run_id,)).fetchall():
        # Accepted immutable revisions do not hold mutable scope. A supervisor
        # launch error can leave their dispatch row running forever (#541).
        # Do not ignore any unaccepted worker, reviewer, or active lease.
        accepted = (r["kind"] == "executor" and r["task_status"] == "accepted"
                    and r["accepted_producer"] == r["id"])
        live_lease = con.execute("SELECT 1 FROM leases WHERE run_id=? AND task_id=? "
                                 "AND released_at IS NULL AND revoked_at IS NULL LIMIT 1",
                                 (run_id, r["task_id"])).fetchone() is not None
        if accepted and not live_lease:
            continue
        out.append(f"dispatch {r['id']} ({r['kind'] or 'agent'} {r['task_id'] or ''}, {r['status']})".replace(" ,", ","))
    out += [f"job {r['id']} ({r['kind']}, claimed)"
            for r in con.execute("SELECT id, kind FROM outbox WHERE run_id=? AND status='claimed'", (run_id,)).fetchall()]
    return out


def upgrade(con, run: dict, *, to: str | None = None, apply: bool = False) -> Result:
    run = state.get_run(con, run["id"])
    rid = short(run["id"])
    src = version.release_line(run["office_version"])
    installed = frontdoor.installed_lines()
    dest = version.release_line(to) if to else version.release_line(version.current())
    if state.is_terminal(run):
        raise Refused("run-terminal", f"run {rid} is {run['phase']}; only an active run is upgraded",
                      next_step="office list")
    if dest == src:
        return Result(lines=[f"run {rid} is already on Auto Office {src}; no change"],
                      data={"run_id": run["id"], "from": src, "to": dest, "changed": False})
    if dest not in installed:
        raise Refused("target-not-installed", f"Auto Office {dest} is not installed here (installed: {', '.join(installed)})",
                      next_step=f"install a {dest}.x runtime and run office install from it")
    if version.release_key(dest) < version.release_key(src) and dest not in _prior_lines(con, run["id"]):
        raise Refused("downgrade-refused", f"run {rid} was never on {dest}; a downgrade only rolls back an upgrade",
                      next_step="office inspect events to see the run's upgrade history")
    storage_hooks.check_upgrade(con, run, dest)
    if not version.same_line(dest, version.current()):
        # Only the destination runtime may commit the run to its line.
        frontdoor.ensure_runtime({**run, "office_version": dest})
    pending = _plan_review_blocker(con, run, dest)
    if pending:
        raise Refused("plan-review-mid-cycle", f"run {rid} cannot move to {dest} yet: {pending}",
                      scope=f"run {rid}", preserved="all run state; nothing was changed",
                      next_step=f"finish or waive that plan review on {src} (office status), then office upgrade {rid}")
    live = blockers(con, run["id"])
    if live:
        raise Refused("live-dispatches", f"run {rid} has {len(live)} live dispatch(es) or job(s); upgrade would strand them",
                      scope=f"run {rid}", preserved="all run state; nothing was changed",
                      next_step=f"wait for them to finish (office status --run {rid}), then office upgrade {rid}",
                      data={"candidates": live})
    queued = con.execute("SELECT COUNT(*) FROM outbox WHERE run_id=? AND status='queued'", (run["id"],)).fetchone()[0]
    migration = MIGRATIONS.get((src, dest))
    plan = [f"run {rid}: Auto Office {src} -> {dest} (runtime {version.current()})",
            f"restamp {queued} queued job(s) to {dest}",
            f"migration: {'registered ' + src + '->' + dest if migration else 'none needed (runs.db schema is additive)'}",
            "carried over unchanged: requirements, plans, tasks, gates, amendments, authorizations",
            f"rollback: office upgrade {rid} --to {src} --apply"]
    data = {"run_id": run["id"], "from": src, "to": dest, "queued_jobs": queued, "changed": apply}
    if not apply:
        return Result(lines=["dry run; nothing changed", *plan], next=f"office upgrade {rid} --to {dest} --apply", data=data)
    ver = version.current()
    with db.transaction(con, run["id"]):
        if blockers(con, run["id"]):  # re-check under the write lock
            raise Refused("live-dispatches", f"run {rid} gained a live dispatch; nothing was changed",
                          next_step=f"office upgrade {rid} --apply once it finishes")
        for job in con.execute("SELECT id, payload_json FROM outbox WHERE run_id=? AND status='queued'",
                               (run["id"],)).fetchall():
            payload = loads(job["payload_json"]) or {}
            payload["office_version"] = ver
            con.execute("UPDATE outbox SET office_version=?, payload_json=? WHERE id=?", (ver, dumps(payload), job["id"]))
        if migration:
            migration(con, run)
        con.execute("UPDATE runs SET office_version=?, updated_at=? WHERE id=?", (dest, now_iso(), run["id"]))
        run = state.get_run(con, run["id"])
        state.emit(con, run, "run.upgraded", f"upgraded from Auto Office {src} to {dest}",
                   payload={"from": src, "to": dest, "runtime": ver, "queued_jobs": queued,
                            "rollback": f"office upgrade {rid} --to {src} --apply"})
    state.write_projection(con, run["id"])
    return Result(lines=[f"upgraded run {rid}: Auto Office {src} -> {dest}", *plan[1:]], data=data)


def auto_adopt(con, run: dict) -> bool:
    """Move a run onto this runtime's line at a safe boundary (#843). Only a compatible later MINOR of the
    same MAJOR, with no registered migration, no plan-review blocker and nothing live in flight. Anything
    else leaves the run on its pinned line, still served by this runtime. Never raises."""
    pinned = run.get("office_version") or ""
    cur = version.current()
    if state.is_terminal(run) or version.same_line(pinned, cur) or not version.serves(pinned, cur):
        return False
    src, dest = version.release_line(pinned), version.release_line(cur)
    try:
        if MIGRATIONS.get((src, dest)) or _plan_review_blocker(con, run, dest) or blockers(con, run["id"]):
            return False
        upgrade(con, run, apply=True)
        return True
    except (Refused, OSError, sqlite3.Error):
        return False


def notice(run: dict) -> str | None:
    """One line when a newer, incompatible release line than the run's is installed."""
    line = version.release_line(run.get("office_version") or "")
    newest = frontdoor.installed_lines()[0]
    if line and version.release_key(newest) > version.release_key(line) and not version.serves(line, newest):
        return f"run {short(run['id'])} is on Auto Office {line}; {newest} is installed: office upgrade {short(run['id'])}"
    return None

