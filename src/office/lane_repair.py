"""The lane repair record (#1719): the one place that creates, finds and reads it.

A run that pinned `review.repair_mode: lane` repairs a lane on its composed branch instead of reopening the
lane's tasks. The repair is an ordinary executor row of the tasks table, so leases, submit, revisions, evidence
and staleness apply to it unchanged. Its marker is `descriptor_json.lane_repair = {"lane": "L-T1"}`, so there is
no new table or column. Its id is X1, X2, ...: plan ids are T plus digits, so they never collide, and X sorts
after T, so the lane keeps its id. It depends on every member of its lane. Those members are the tasks it
covers: they stay accepted and land through its pull request.

Only `start_commit` runs git, outside any transaction; nothing here runs GitHub. The other functions run inside the
caller's transaction.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path

from office import contract, paths, state
from office.state import Refused
from office.util import dumps, now_iso

MARKER = "lane_repair"
REBASE_ONLY = ("rebase is the repository's only merge method, which cannot merge a repaired lane's PR, so each owning "
               "task repairs its own findings")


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


def producers(con: sqlite3.Connection, run: dict, task_ids: list[str]) -> list[str]:
    """`task_ids` without the repair rows: the tasks whose contracts and findings they are."""
    if not contract.has_lane_repair(run):
        return list(task_ids)
    return [tid for tid in task_ids if not is_repair(state.get_task(con, run["id"], tid))]


def lane_members(con: sqlite3.Connection, run: dict, lane: dict) -> list[str]:
    """The live executor tasks of `lane` (a `convergence.lanes` entry) that one repair covers."""
    return [tid for tid in lane["tasks"]
            if (t := state.get_task(con, run["id"], tid)) and t["status"] != "cancelled" and t["role"] != "planner"
            and not is_repair(t)]


def repair_in(con: sqlite3.Connection, run: dict, lane: dict) -> dict | None:
    """The live repair among `lane`'s tasks. A repair depends on its members, so it is in their lane."""
    return next((r for r in repairs(con, run) if r["id"] in lane["tasks"]), None)


def off_reason(run: dict) -> str | None:
    """Why a lane-mode run repairs task by task anyway, else None."""
    s = (run.get("landing") or {}).get("prs") or {}
    return REBASE_ONLY if s.get("enabled") and s.get("merge_method") == "rebase" else None


def lane_for(con: sqlite3.Connection, run: dict, task_id: str) -> dict | None:
    """The lane whose one repair takes `task_id`'s findings, or None when the task repairs them itself: task mode,
    a lane of one task, or a repository that only merges by rebase."""
    if not contract.has_lane_repair(run):
        return None
    from office import convergence
    run = state.get_run(con, run["id"])
    lane = next((found for found in convergence.lanes(con, run) if task_id in found["tasks"]), None)
    if lane is None or (repair_in(con, run, lane) is None
                        and (off_reason(run) or len(lane_members(con, run, lane)) < 2)):
        return None
    return lane


def finding_task_ids(con: sqlite3.Connection, run: dict, task: dict) -> list[str]:
    """Whose finding rows are `task`'s work: its own, and for a repair also its members'."""
    return [task["id"], *members(con, run, task)] if is_repair(task) else [task["id"]]


def work_findings(con: sqlite3.Connection, run: dict, task: dict) -> list[dict]:
    """The findings `task` has to fix (contract.TASK_WORK_FINDINGS), oldest first. Findings keep the member that
    owns them; a repair reads its members' lane findings, one per code though each owner has a row."""
    ids = finding_task_ids(con, run, task)
    rows = [dict(r) for r in con.execute(
        f"SELECT * FROM findings WHERE run_id=? AND task_id IN ({','.join('?' * len(ids))}) AND "
        f"{contract.TASK_WORK_FINDINGS} ORDER BY created_at NULLS FIRST, code NULLS FIRST", (run["id"], *ids))]
    if not is_repair(task):
        return rows
    out: dict = {}
    for row in rows:
        if row["task_id"] == task["id"] or row["scope"]:  # a member's own gate or plan finding is not the lane's
            out.setdefault((row["scope"], row["code"]), row)
    return list(out.values())


def label(con: sqlite3.Connection, run: dict, repair: dict) -> str:
    return f"{repair['id']} repairs lane {marker(repair)['lane']} ({', '.join(members(con, run, repair))})"


def amend_scope(con: sqlite3.Connection, run: dict, task: dict) -> str:
    """The `office amend` scope that changes `task`'s contract: a repair's is its members'."""
    return ",".join(members(con, run, task)) if is_repair(task) else task["id"]


def amend_step(con: sqlite3.Connection, run: dict, task: dict) -> tuple[str, str]:
    """(what a next step says to do first, the `office amend` scope) to change `task`'s contract. A repair's contract is
    its members'. An orchestrator that plans records only its edited PLAN.md, and naming the members would then refuse
    each one it left as it was, so it amends the plan."""
    if not is_repair(task):
        return "", task["id"]
    from office import guide, planpath
    if guide._planner_revises(con, run):
        return "", amend_scope(con, run, task)
    ids = members(con, run, task)
    return f"edit the {', '.join(ids)} task entries that change in {planpath.display(run)}, then ", "plan"


def _title(lane_id: str, member_ids: list[str]) -> str:
    return f"Repair lane {lane_id} ({', '.join(member_ids)})"


def _contract(run: dict, rows: list[dict], findings: list[str]) -> dict:
    """A repair's contract: the members' scopes and checks together, their largest size, and `findings` followed
    by their criteria."""
    from office import plans
    ids = [t["id"] for t in rows]
    scope = list(dict.fromkeys(p for t in rows for p in t["scope"]))
    size = state.largest_size(state.task_size(t) for t in rows)
    descriptor = plans._sized_descriptor(run, {"scope": scope, "depends": ids, "descriptor":
                                               {} if size == state.UNSIZED else {"task_size": size}})
    return {"scope": scope, "checks": list(dict.fromkeys(c for t in rows for c in t["checks"])),
            "accept": list(dict.fromkeys([*findings, *(a for t in rows for a in t["accept"])])),
            "descriptor": descriptor}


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
    made = _contract(run, rows, list(findings))
    now = now_iso()
    con.execute(
        "INSERT INTO tasks(run_id, id, title, role, scope_json, depends_json, interfaces_json, accept_json, "
        "checks_json, status, introduced_plan_version, contract_version, acceptance_version, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run["id"], tid, _title(lane_id, ids), "executor", dumps(made["scope"]), dumps(ids), dumps([]),
         dumps(made["accept"]), dumps(made["checks"]), "planned", run["plan_version"], run["plan_version"],
         run["plan_version"], now, now))
    state.update_task(con, run["id"], tid, descriptor={**made["descriptor"], MARKER: {"lane": lane_id}})
    state.emit(con, run, "lane_repair.created", f"{tid} repairs lane {lane_id}; covers {', '.join(ids)}", task_id=tid)
    from office import prs
    for member in ids:  # their PR bodies now say where they land
        prs.queue(con, run, member, "covered", tid)
    return state.get_task(con, run["id"], tid)


def replaced_note(con: sqlite3.Connection, run: dict, f: dict) -> str:
    """What to add to a finding when an owner's acceptance is no longer the one it was judged by (#1799): the finding
    stays open, but it quotes an earlier rule. Empty while the acceptance is the same."""
    owners = [*json.loads(f.get("owners") or "[]"), *([f["task_id"]] if f.get("task_id") else [])]
    # The review read the acceptance when it started; its result can arrive after an amendment.
    gate = con.execute("SELECT COALESCE(started_at, created_at) FROM gates WHERE id=?", (f.get("gate_id"),)).fetchone()
    plan = con.execute("SELECT version, tasks_json FROM plans WHERE run_id=? AND created_at<=? ORDER BY version DESC "
                       "LIMIT 1", (run["id"], gate[0] if gate else f.get("created_at"))).fetchone()
    if plan is None:
        return ""
    judged = {t["id"]: t.get("accept") or [] for t in json.loads(plan["tasks_json"] or "[]")}
    changed = [tid for tid in dict.fromkeys(owners) if tid in judged
               and (now := state.get_task(con, run["id"], tid)) and (now["accept"] or []) != judged[tid]]
    if not changed:
        return ""
    return (f" [raised under plan p{plan['version']}; the acceptance of {', '.join(changed)} changed since. Where the two "
            "differ, the current acceptance is the rule and this finding's wording is not. What still fails the current "
            "acceptance stays open]")


def _finding_text(f: dict, note: str = "") -> str:
    return (f"{f['scope'] or ''} {f['code']} {f['location'] or ''}: {f['summary']}".strip()
            + (f" -> {f['action']}" if f["action"] else "") + note)


def accept_lines(task: dict, tasks: list[dict]) -> list[str]:
    """`task`'s acceptance as a reviewer reads it. A repair's list starts with the findings it repairs: they are work
    from earlier rounds, never a rule to judge by, so they are not shown as acceptance (#1799)."""
    if not is_repair(task):
        return [f"accept: {a}" for a in task.get("accept") or []]
    rules = {a for t in tasks if t["id"] in task["depends"] for a in t.get("accept") or []}
    return [f"accept: {a}" if a in rules else f"repairs an earlier finding (work to do, not an acceptance rule): {a}"
            for a in task.get("accept") or []]


def refresh(con: sqlite3.Connection, run: dict, repair: dict) -> dict:
    """Bring a repair back to the plan and the findings it holds now: it depends on the live tasks of its lane, so a
    removed task leaves and an added one joins, and its contract is theirs. Caller holds tx."""
    from office import convergence, prs
    repair = state.get_task(con, run["id"], repair["id"])
    lane = next(found for found in convergence.lanes(con, run) if repair["id"] in found["tasks"])
    others = {tid for r in repairs(con, run) if r["id"] != repair["id"] for tid in r["depends"]}
    kept = members(con, run, repair)
    ids = kept + [tid for tid in lane_members(con, run, lane) if tid not in kept and tid not in others]
    rows = [state.get_task(con, run["id"], tid) for tid in ids]
    made = _contract(run, rows, [_finding_text(f, replaced_note(con, run, f))
                                 for f in work_findings(con, run, {**repair, "depends": ids})])
    mark = {**marker(repair), "lane": lane["id"]}  # removing its first member renames the lane
    state.update_task(con, run["id"], repair["id"], title=_title(lane["id"], ids), depends=ids, scope=made["scope"],
                      checks=made["checks"], accept=made["accept"], descriptor={**made["descriptor"], MARKER: mark})
    for member in ids:
        if member not in repair["depends"]:
            prs.queue(con, run, member, "covered", repair["id"])
    con.execute("UPDATE leases SET scope=? WHERE run_id=? AND task_id=? AND released_at IS NULL AND revoked_at IS NULL",
                (dumps(made["scope"]), run["id"], repair["id"]))
    return state.get_task(con, run["id"], repair["id"])


def cancel(con: sqlite3.Connection, run: dict, repair: dict, why: str) -> None:
    """Cancel a repair and return its members' PRs to landing on their own. Caller holds tx."""
    ids = list(repair["depends"])
    state.update_task(con, run["id"], repair["id"], status="cancelled", pause_reason=why)
    con.execute("UPDATE leases SET revoked_at=?, revoke_reason=? WHERE run_id=? AND task_id=? AND released_at IS NULL "
                "AND revoked_at IS NULL", (now_iso(), why, run["id"], repair["id"]))
    state.emit(con, run, "lane_repair.cancelled", f"{repair['id']} cancelled: {why}", task_id=repair["id"])
    from office import prs
    for member in ids:
        prs.queue(con, run, member, "covered", f"cancelled:{repair['id']}")


def _only_revoked(wt: Path, repair_id: str) -> bool:
    """Whether the repair working in `wt` has no ended executor session, so `office rerun` refuses it. `advance` gets
    only the worktree, so the run is read from the dispatch that works there. No transaction may be open."""
    from office import db
    con = db.connect()
    try:
        row = con.execute("SELECT run_id FROM dispatches WHERE task_id=? AND worktree=?", (repair_id, str(wt))).fetchone()
        return row is not None and state.last_ended_executor(con, {"id": row["run_id"]}, repair_id) is None
    finally:
        con.close()


def advance(wt: Path, repair_id: str, commit: str) -> None:
    """Bring a repair's worktree up to its start commit, keeping the work it holds that `commit` lacks. A merge is
    never a rebase, so the pushed branch needs no force-push."""
    if not (wt / ".git").exists() or paths.is_ancestor(wt, commit, "HEAD"):
        return
    # A merge of its own over someone's unfinished one would end in an abort that discards their resolutions.
    if (paths.git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False)
            or paths.git(wt, "status", "--porcelain", "--untracked-files=no").strip()):
        # A launch job records only the message, so a revoked repair's step is named there too.
        revoked = _only_revoked(wt, repair_id)
        raise Refused("repair-worktree-dirty", f"{repair_id}'s worktree has uncommitted changes or an unfinished merge"
                      + (f"; commit them there, then office dispatch {repair_id}" if revoked else ""),
                      scope=repair_id, preserved="the repair worktree",
                      next_step=f"commit them in {wt}, " + (f"then office dispatch {repair_id}" if revoked
                                                            else f"or office rerun {repair_id} --fresh --stash-wip"))
    merged = subprocess.run(["git", "-C", str(wt), "merge", "-q", "--ff", "--no-edit", "-m",
                             f"office: bring {repair_id} to its start commit", commit], capture_output=True, text=True,
                            encoding="utf-8", env={**os.environ, **paths.commit_identity_env(wt)})
    if merged.returncode:
        unmerged = paths.git(wt, "diff", "--name-only", "--diff-filter=U", check=False)
        subprocess.run(["git", "-C", str(wt), "merge", "--abort"], capture_output=True)
        # Only a content conflict is one the repair's executor can resolve; anything else git names stays a refusal.
        revoked = _only_revoked(wt, repair_id)
        again = f"office dispatch {repair_id}" if revoked else f"office rerun {repair_id} --fresh"
        raise Refused("repair-start-conflict" if unmerged else "repair-start-blocked",
                      f"{repair_id}'s worktree cannot take its start commit {commit[:12]}"
                      + (f"; merge it there, commit, then {again}" if revoked else "") + ": "
                      f"{(merged.stderr or merged.stdout).strip()[:200]}", scope=repair_id,
                      preserved="the repair worktree",
                      next_step=f"merge {commit[:12]} into it by hand and commit, then {again}")


def start_step(con: sqlite3.Connection, run: dict, task_id: str, usual: str = "rerun") -> str:
    """The command a next step names to start `task_id` again: the `usual` one ("rerun" or "dispatch"), or for a lane
    repair the other one when only that one starts it. `office dispatch` starts nothing once a task is changes_required
    or under way, and `office rerun` needs an ended executor session, which a session that was only revoked is not."""
    task = state.get_task(con, run["id"], task_id)
    if is_repair(task):
        dispatches = task["status"] not in ("running", "launching", "submitted", "changes_required", "queued",
                                            "accepted")
        reruns = state.last_ended_executor(con, run, task_id) is not None
        if usual == "rerun" and dispatches and not reruns:
            usual = "dispatch"
        elif usual == "dispatch" and reruns and not dispatches:
            usual = "rerun"
    return f"office dispatch {task_id}" if usual == "dispatch" else f"office rerun {task_id} --resume|--fresh"


def _has_commit(repo: Path, commit: str) -> bool:
    return bool(paths.git(repo, "rev-parse", "--verify", "-q", f"{commit}^{{commit}}", check=False))


def require_members_accepted(con: sqlite3.Connection, run: dict, repair: dict) -> None:
    unmet = [tid for tid in members(con, run, repair)
             if state.get_task(con, run["id"], tid)["status"] != "accepted"]
    if unmet:
        raise Refused("dependency-not-ready", f"{label(con, run, repair)}; {', '.join(unmet)} is not accepted",
                      scope=repair["id"], next_step=f"office wait until {', '.join(unmet)} is accepted, then "
                                                    f"{start_step(con, run, repair['id'], 'dispatch')}")


def start_commit(con: sqlite3.Connection, run: dict, repair: dict) -> str:
    """The commit a repair starts from: the composition the reviewer judged, or the lane's current composition on
    the run's current base when a finding came from a shared scope or the base or a member moved since. A commit
    that is gone refuses; the run base is never a substitute. Runs git, so no transaction may be open."""
    from office import convergence, integration
    run = state.get_run(con, run["id"])
    repo = Path(run["repo_root"])
    repair = state.get_task(con, run["id"], repair["id"])
    lane = next(found for found in convergence.lanes(con, run) if repair["id"] in found["tasks"])
    state_ = convergence.scope_state(run, lane["id"])
    rid = repair["id"]
    waive = f'office waive {lane["id"]} --reason "<why>"'
    held = {}
    for tid in [*members(con, run, repair), rid]:
        rev = (state.get_task(con, run["id"], tid) or {}).get("accepted_revision_id")
        if rev:
            held[tid] = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (rev,)).fetchone()[0]
    judged = state_.get("commit")
    for what, commit in [("the reviewed composition of " + lane["id"], judged),
                         *((f"{tid}'s accepted commit", c) for tid, c in held.items())]:
        if commit and not _has_commit(repo, commit):
            step = start_step(con, run, rid, "dispatch")
            step += " again" if step.startswith("office dispatch") else ""
            raise Refused("repair-start-missing", f"{rid} cannot start: {what} {commit[:12]} is not in the repository",
                          scope=rid, preserved="every accepted revision record",
                          next_step=f"restore {commit[:12]} (git fetch it, or recover it from the reflog), then "
                                    f"{step}; or {waive}")
    shared = any(f["scope"] != lane["id"] for f in work_findings(con, run, repair))
    if (judged and not shared and state_.get("base") == integration.compose_base(run)
            and all(paths.is_ancestor(repo, c, judged) for c in held.values())):
        return judged
    composed = convergence._compose(con, run, {"id": lane["id"], "tasks": list(held)}, detached=f"repair-{rid}")
    if composed["status"] != "composed":
        conflict = composed["status"] == "conflict"
        again = f"office {'rerun' if repair.get('current_dispatch_id') else 'dispatch'} {rid}"
        raise Refused("repair-start-conflict" if conflict else "repair-start-blocked",
                      f"{rid} cannot start: {composed['detail']}", scope=rid, preserved="every accepted revision",
                      next_step=("amend the member whose work conflicts" if conflict else
                                 f"fix the git error (git worktree prune), then {again}") + f"; or {waive}")
    paths.git(repo, "update-ref", f"refs/office/{run['id'][:8]}/{rid}/start", composed["commit"])
    return composed["commit"]
