"""The lane repair record (#1719): the one place that creates, finds and reads it.

A run that pinned `review.repair_mode: lane` repairs a lane on its composed branch instead of reopening the
lane's tasks. The repair is an ordinary executor row of the tasks table, so leases, submit, revisions, evidence
and staleness apply to it unchanged. Its marker is `descriptor_json.lane_repair = {"lane": "L-T1"}`, so there is
no new table or column. Its id is X1, X2, ...: plan ids are T plus digits, so they never collide, and X sorts
after T, so the lane keeps its id. It depends on every member of its lane. Those members are the tasks it
covers: they stay accepted and land through its pull request.

Nothing here runs git or GitHub: `create` runs inside the caller's transaction.
"""
from __future__ import annotations

import re
import sqlite3

from office import contract, state
from office.state import Refused
from office.util import dumps, now_iso

MARKER = "lane_repair"


def marker(task: dict | None) -> dict | None:
    return ((task or {}).get("descriptor") or {}).get(MARKER)


def is_repair(task: dict | None) -> bool:
    return marker(task) is not None


def repairs(con: sqlite3.Connection, run: dict) -> list[dict]:
    """The run's live repair rows; none for a run that did not pin lane repair."""
    if not contract.has_lane_repair(run):
        return []
    return [t for t in state.tasks(con, run["id"]) if is_repair(t) and t["status"] != "cancelled"]


def repair_of_lane(con: sqlite3.Connection, run: dict, lane_id: str) -> dict | None:
    return next((r for r in repairs(con, run) if marker(r)["lane"] == lane_id), None)


def members(con: sqlite3.Connection, run: dict, repair: dict) -> list[str]:
    """The tasks `repair` covers: its dependencies that were not cancelled."""
    return [tid for tid in repair["depends"]
            if (state.get_task(con, run["id"], tid) or {}).get("status") not in (None, "cancelled")]


def covered(con: sqlite3.Connection, run: dict) -> dict[str, str]:
    """Member task id -> the id of the repair whose pull request lands it."""
    return {tid: r["id"] for r in repairs(con, run) for tid in members(con, run, r)}


def create(con: sqlite3.Connection, run: dict, lane_id: str, member_ids: list[str], *,
           findings: list[str] = ()) -> dict:
    """The repair of `lane_id`, made once and reused by every later round. Caller holds the transaction.

    Its scope and checks are the members' together, its size the largest, and its acceptance `findings`
    followed by the members' criteria."""
    if not contract.has_lane_repair(run):
        raise Refused("lane-repair-off", "this run did not pin review.repair_mode lane")
    if found := repair_of_lane(con, run, lane_id):
        return found
    ids = list(dict.fromkeys(member_ids))
    rows = [state.get_task(con, run["id"], tid) for tid in ids]
    if len(rows) < 2 or any(not t or t["status"] == "cancelled" or t["role"] == "planner" or is_repair(t)
                            for t in rows):
        raise Refused("lane-repair-members", f"a repair of {lane_id} covers two or more live tasks of that lane "
                      f"(got {', '.join(ids) or 'none'})")
    used = [int(m[1]) for t in state.tasks(con, run["id"]) if (m := re.fullmatch(r"X(\d+)", t["id"]))]
    tid = f"X{max(used, default=0) + 1}"
    scope = list(dict.fromkeys(p for t in rows for p in t["scope"]))
    checks = list(dict.fromkeys(c for t in rows for c in t["checks"]))
    accept = list(dict.fromkeys([*findings, *(a for t in rows for a in t["accept"])]))
    size = state.largest_size(state.task_size(t) for t in rows)
    from office import plans, prs
    descriptor = plans._sized_descriptor(run, {"scope": scope, "depends": ids, "descriptor":
                                               {} if size == state.UNSIZED else {"task_size": size}})
    now = now_iso()
    con.execute(
        "INSERT INTO tasks(run_id, id, title, role, scope_json, depends_json, interfaces_json, accept_json, "
        "checks_json, status, introduced_plan_version, contract_version, acceptance_version, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run["id"], tid, f"Repair lane {lane_id}", "executor", dumps(scope), dumps(ids), dumps([]), dumps(accept),
         dumps(checks), "planned", run["plan_version"], run["plan_version"], run["plan_version"], now, now))
    state.update_task(con, run["id"], tid, descriptor={**descriptor, MARKER: {"lane": lane_id}})
    state.emit(con, run, "lane_repair.created", f"{tid} repairs lane {lane_id}; covers {', '.join(ids)}", task_id=tid)
    for member in ids:  # their PR bodies now say where they land
        prs.queue(con, run, member, "covered", tid)
    return state.get_task(con, run["id"], tid)
