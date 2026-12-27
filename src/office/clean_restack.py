"""Mechanical convergence restacks (#1639), without opening an executor lease."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

from office import contract, db, gates, integration, lane_repair, paths, plans, prs, state, storage_rules
from office.util import dumps, now_iso, sha256_obj


def _snapshot(con, run, task_id):
    task = state.get_task(con, run["id"], task_id)
    if (state.is_terminal(run) or not contract.is_convergence(run)
            or not task or task["status"] != "changes_required"
            or not (task.get("pause_reason") or "").startswith("restack:")):
        return None
    rid = task.get("accepted_revision_id")
    if not rid or task["current_revision_id"] != rid or not task["checks"]:
        return None
    old = con.execute("SELECT * FROM revisions WHERE id=?", (rid,)).fetchone()
    if (not old or old["status"] != "current" or not old["base_commit"] or not old["dispatch_id"]
            or old["dispatch_id"] != task.get("accepted_producer_dispatch_id")
            or old["dispatch_id"] != task.get("current_dispatch_id")
            or old["applied_version"] != task["contract_version"]
            or old["requirements_version"] != run["requirements_version"]
            or gates.acknowledged_no_change(con, rid)):
        return None
    if con.execute("SELECT 1 FROM leases WHERE run_id=? AND task_id=? AND released_at IS NULL AND revoked_at IS NULL",
                   (run["id"], task_id)).fetchone():
        return None
    if con.execute("SELECT 1 FROM deliveries WHERE run_id=? AND task_id=? AND status IN ('queued','delivered')",
                   (run["id"], task_id)).fetchone():
        return None
    for finding in plans.blocking_findings(con, run):
        owners = plans._task_ids_in(finding.get("location") or "")
        if not owners or task_id in owners:
            return None
    parents = []
    for dep in task["depends"]:
        row = con.execute(
            "SELECT r.id,r.commit_sha FROM tasks t JOIN revisions r ON r.id=t.accepted_revision_id "
            "WHERE t.run_id=? AND t.id=? AND t.status='accepted'", (run["id"], dep)).fetchone()
        if not row:
            return None
        parents.append((dep, row["commit_sha"], row["id"]))
    if not parents:
        return None
    context = (rid, parents, integration.compose_base(run), run["plan_version"], task["checks"])
    return sha256_obj(context), dict(old), parents


def queue(con, run, task_id):
    snap = _snapshot(con, run, task_id)
    if snap is None:
        return False
    key, _, _ = snap
    return bool(state.enqueue(con, run, "clean_restack", {"task_id": task_id, "key": key},
                              dedup_key=f"clean_restack:{run['id']}:{task_id}:{key}", max_attempts=2))


def _patch(repo, base, head):
    # Blob/mode equality, not patch-id (which can ignore portions of a diff).
    return paths.git(repo, "diff", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff", "-z", base, head, "--")


def _compose(run, task_id, old, parents):
    repo = run["repo_root"]
    original = old["commit_sha"]
    old_base = old["base_commit"]
    own_patch = _patch(repo, old_base, original) if integration.contains(run, original, old_base) else ""
    if not own_patch:
        return None
    base = integration.combine(run, [("run base", integration.compose_base(run)),
                                    *((dep, commit) for dep, commit, _ in parents)])
    if base == old_base or gates._is_ancestor(run, base, original):
        return None
    tree, conflicts = integration._merge_tree(repo, original, base)
    if conflicts or not tree or _patch(repo, base, tree) != own_patch:
        return None
    commit = paths.git(repo, "commit-tree", tree, "-p", original, "-p", base, "-m",
                       f"office: clean restack {task_id}\n\n{paths.office_trailer(run['id'])}",
                       env={**os.environ, **paths.commit_identity_env(repo)})
    return base, commit, tree


def job_restack(con, run, job):
    from office import rerun

    tid, key = job["payload"]["task_id"], job["payload"]["key"]
    run = state.get_run(con, run["id"])
    snap = _snapshot(con, run, tid)
    if not snap or snap[0] != key:
        return {"skipped": "task, approvals, or dependency revision changed"}
    with rerun._rerun_task_guard(run, tid, blocking=False) as admitted:
        if not admitted:
            # Inline jobs can be called by the manual rerun holding this same
            # lock. Leave its task and existing fallback untouched.
            return {"skipped": "manual rerun holds the task lock"}
        run = state.get_run(con, run["id"])
        snap = _snapshot(con, run, tid)
        if not snap or snap[0] != key:
            return {"skipped": "task, approvals, or dependency revision changed"}
        _, old, parents = snap
        try:
            composed = _compose(run, tid, old, parents)
        except (paths.GitError, integration.CombineConflict):
            composed = None
        with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
            run = state.get_run(con, run["id"])
            check = _snapshot(con, run, tid)
            if not check or check[0] != key:
                return {"skipped": "task or dependencies changed while composing"}
            if not composed:
                state.emit(con, run, "task.restack_needed",
                           f"{tid} could not prove an exact clean restack; use office rerun {tid} --resume or --fresh",
                           task_id=tid)
                return {"skipped": "not a clean, exact-patch restack"}
            return _record(con, run, tid, old, composed)


def _record(con, run, tid, old, composed):
    base, commit, tree = composed
    seq = con.execute("SELECT COUNT(*) FROM revisions WHERE run_id=?", (run["id"],)).fetchone()[0] + 1
    rid = f"R{seq}-{run['id'][:8]}"
    repo = Path(run["repo_root"])
    paths.git(repo, "update-ref", f"refs/office/{run['id'][:8]}/{tid}/{rid}", commit)
    changed = [p for p in paths.git(repo, "diff", "--name-only", "-z", old["commit_sha"], commit).split("\0") if p]
    con.execute("INSERT INTO revisions(id,run_id,task_id,seq,dispatch_id,commit_sha,tree_sha,base_commit,"
                "requirements_version,plan_version,applied_version,env_fingerprint,refs_json,operation_id,"
                "status,supersedes,changed_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, run["id"], tid, seq, old["dispatch_id"], commit, tree, base, run["requirements_version"],
                 run["plan_version"], old["applied_version"], old["env_fingerprint"],
                 dumps({"clean_restack_from": old["id"]}), uuid.uuid4().hex, "current", old["id"], dumps(changed), now_iso()))
    con.execute("UPDATE revisions SET status='superseded' WHERE id=?", (old["id"],))
    gates.stale_open_gates(con, run, tid, rid)
    state.update_task(con, run["id"], tid, current_revision_id=rid, status="submitted", pause_reason=None)
    task = state.get_task(con, run["id"], tid)
    gates.plan_for_revision(con, run, task, rid, changed, state.get_dispatch(con, old["dispatch_id"]))
    if lane_repair.is_repair(task) and prs.enabled(run):  # the lane PR lands only the head Office pushed (#1719)
        prs.queue(con, run, tid, "revision", rid)
    state.emit(con, run, "task.restacked", f"{tid} produced {rid} from {old['id']} without an executor; checks pending",
               task_id=tid, payload={"revision": rid, "restack_from": old["id"], "base": base})
    return {"revision": rid, "commit": commit}
