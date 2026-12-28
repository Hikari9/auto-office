"""The orchestrator's choice after a worker ends: resume that session or start fresh.

Findings never start an executor by themselves (R8). The orchestrator decides:
`office rerun <task> --resume` continues the ended session through the harness's
native resume, and `office rerun <task> --fresh` starts a new session with the
open findings in its brief. `office dismiss` closes the panes of ended dispatches.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from office import (
    adapters, candidates, contract, db, dispatch, gates, jobs, lane_repair, paths, plans, portable, routing, state,
    storage_rules,
)
from office.result import Result
from office.state import Refused, Usage
from office.util import parse_iso, pid_alive, sha256_obj


def _fresh_cmd(tid: str) -> str:
    return f"office rerun {tid} --fresh"


_COLD_RESUME_IDLE_SECONDS = 300
_COLD_RESUME_CONTEXT_TOKENS = 120_000


def _cold_resume_notice(tid: str, parent: dict, session: str) -> str | None:
    """Advise, never change an explicit resume or guess at missing measurements."""
    from office import executor_context

    ended_at = parent.get("ended_at")
    if not isinstance(ended_at, str):
        return None
    try:
        idle = (datetime.now(timezone.utc) - parse_iso(ended_at)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None
    if idle <= _COLD_RESUME_IDLE_SECONDS:
        return None
    # Transcript telemetry must not prevent a resume, even if records are malformed.
    try:
        tokens = executor_context.session_tokens({**parent, "session_id": session})
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    if tokens is None or tokens <= _COLD_RESUME_CONTEXT_TOKENS:
        return None
    return (f"{tid}: last Office dispatch ended {int(idle):,}s ago "
            f"(>{_COLD_RESUME_IDLE_SECONDS}s); last measured context was about {int(tokens):,} tokens "
            f"(>{_COLD_RESUME_CONTEXT_TOKENS:,}). Resuming may rebuild the prompt cache. "
            f"Next time, consider `{_fresh_cmd(tid)}` after saving a short handoff: "
            "open findings with file:line evidence, current head SHA, and settled decisions.")


def _last_ended_executor(con, run: dict, tid: str) -> dict | None:
    return state.last_ended_executor(con, run, tid)


def modes(con, run: dict, tid: str) -> str:
    """Resume guidance from the same adapter form rerun actually executes.

    Session backfill and live-agent checks remain launch-time guards. Status
    does not infer a resumable session from an adapter name or a session alone.
    """
    parent = _last_ended_executor(con, run, tid)
    if not parent or not parent.get("session_id"):
        return "--fresh"
    adapter = adapters.load_all().get(parent.get("adapter_id") or parent.get("harness") or "")
    if adapter is None or adapters.resume_argv(
            adapter, "worker", session_id=parent["session_id"], model=parent.get("model") or "",
            effort=parent.get("effort") or "", cwd=Path(parent.get("worktree") or ".")) is None:
        return "--fresh"
    return "--resume|--fresh"


def _recovery_route(con, run: dict, task: dict, route: dict) -> tuple[dict | None, str | None]:
    """Observe current admission and invocation without committing or emitting notices.

    Use the caller's evidence, including changes in its current transaction.
    An unreadable decision is a blocker, never permission to suggest a launch.
    """
    try:
        return dispatch.qualify_recorded_route(con, run, task, route, observe=True), None
    except (Refused, Usage) as exc:
        return None, exc.message
    except sqlite3.Error as exc:
        return None, f"route evidence could not be read: {exc}"


# A dependency in one of these can still be accepted. A paused, blocked, cancelled or superseded one may never be,
# so it holds nothing.
_AWAITED = ("planned", "queued", "launching", "running", "submitted", "changes_required")


def _restack_only(con, run: dict, task: dict) -> bool:
    """True when the only thing a rerun of `task` would do is restack it: it has no open findings, no
    undelivered amendment and no contract or requirements change since its revision."""
    reason = task.get("pause_reason") or ""
    reopened = task["status"] == "changes_required" and reason.startswith("restack:")
    # An unreopened stale revision only: a blocked or interrupted session has its own work to rerun.
    stale = task["status"] in ("accepted", "submitted") and gates.has_superseded_dependency(con, run, task)
    if not (reopened or stale):
        return False
    rev = con.execute("SELECT applied_version, requirements_version FROM revisions WHERE id=?",
                      (task.get("current_revision_id"),)).fetchone()
    if (rev is None or rev["applied_version"] != task["contract_version"]
            or rev["requirements_version"] != run["requirements_version"]):
        return False
    if lane_repair.work_findings(con, run, task):
        return False
    if con.execute("SELECT 1 FROM deliveries WHERE run_id=? AND task_id=? AND status IN ('queued','delivered')",
                   (run["id"], task["id"])).fetchone():
        return False
    return not any(task["id"] in plans._task_ids_in(f.get("location") or "")
                   for f in plans.blocking_findings(con, run))


def restack_hold(con, run: dict, tid: str) -> str | None:
    """Why a restack-only rerun of `tid` waits for a direct dependency (#1718), or None."""
    task = state.get_task(con, run["id"], tid)
    if not task:
        return None
    waiting = []
    for dep in task["depends"]:
        other = state.get_task(con, run["id"], dep)
        # A dependency stacked behind this task cannot move until this task does.
        if other and other["status"] in _AWAITED and other.get("stack_after") != tid:
            waiting.append(f"{dep} is {other['status']}")
    if not waiting or not _restack_only(con, run, task):
        return None
    return f"{tid} only needs a restack and is held until its dependencies are accepted: {', '.join(waiting)}"


def recovery_hint(con, run: dict, tid: str, *, fresh: bool = False) -> str:
    """Name a usable recovery entry point; a rejected sticky route needs inspection.

    Reading this hint grants no reroute authority and launches no model. The
    command rechecks admission at dispatch time because quota can change again.
    """
    held = restack_hold(con, run, tid)
    if held:
        return f"office wait ({held})"
    task = state.get_task(con, run["id"], tid)
    parent = _last_ended_executor(con, run, tid)
    if task and parent:
        recorded = state.recorded_route(task)
        declared = bool(recorded.get("declared") and dispatch._route_quote(recorded))
        changed = declared and routing.candidate_id(recorded["candidate"]) != parent.get("triple")
        route = recorded if declared else parent.get("route") or {}
        decision, blocked = _recovery_route(con, run, task, route)
        route_id = routing.candidate_id(route["candidate"]) if route.get("candidate") else parent.get("triple")
        if blocked:
            return (f"{_fresh_cmd(tid)} (route {route_id} unavailable: {blocked}; the rerun falls through to the "
                    f"next allowed rung; office inspect route {tid} shows each rung)")
        candidate = decision["candidate"]
        invocation = (candidate["harness"], candidate.get("invocation_model_id"), candidate.get("effort"))
        original = (parent.get("adapter_id") or parent.get("harness"), parent.get("model"), parent.get("effort"))
        if changed or invocation != original:
            fresh = True
    return f"office rerun {tid} " + ("--fresh" if fresh else modes(con, run, tid))


def _route_refusal(con, run: dict, task: dict, route: dict) -> tuple[str, str] | None:
    """`(category, why)` when the next rerun would refuse `route` now, else None (#752).

    The observed qualification reads policy and capability only, so the quota reserve is read here too:
    a rerun that quota refuses must not be offered as ready. Reads evidence, launches nothing."""
    try:
        decision = dispatch.qualify_recorded_route(con, run, task, route, observe=True)
    except (Refused, Usage) as exc:
        return getattr(exc, "category", None) or "route-unavailable", exc.message
    except sqlite3.Error as exc:
        return "route-unavailable", f"route evidence could not be read: {exc}"
    why = candidates.reserve_block(decision["candidate"], state.pinned_config(run), "executor")
    return ("route-unavailable", why) if why else None


def refused_route_next(con, run: dict, tid: str) -> str | None:
    """What to name instead of `office rerun --resume|--fresh` when the next rerun would refuse the task's
    recorded route for quota or availability, else None (#752).

    A fresh rerun falls through to the next allowed rung (#1454); nobody is asked to name a route. On a user
    deny the rerun re-picks from the plan (#1106), so only `--fresh` is named: the re-picked route cannot
    resume the denied route's session."""
    task = state.get_task(con, run["id"], tid)
    if not task:
        return None
    held = restack_hold(con, run, tid)
    if held:
        return f"office wait ({held})"
    recorded = state.recorded_route(task)
    route = recorded if recorded.get("declared") and dispatch._route_quote(recorded) \
        else (_last_ended_executor(con, run, tid) or {}).get("route") or recorded
    refusal = _route_refusal(con, run, task, route) if route.get("candidate") else None
    if refusal is None:
        return None
    if refusal[0] == "route-denied":
        # The rerun re-picks another route from the plan (#1106); a resume cannot switch routes, so only --fresh works.
        return (f"route {routing.candidate_id(route['candidate'])} is now denied ({refusal[1]}); the rerun re-picks "
                f"from the plan and cannot resume: {_fresh_cmd(tid)}")
    return (f"route {routing.candidate_id(route['candidate'])} cannot run now ({refusal[1]}); {_fresh_cmd(tid)} falls "
            "through to the next allowed rung (a resume cannot leave its route)")


def agent_alive(d: dict) -> bool | None:
    """True, False, or None when liveness cannot be known (herdr unreachable).
    A pane-hosted agent is asked through herdr; a headless one by its pid."""
    if d.get("launcher") != "herdr":
        return bool(d.get("pid") and pid_alive(d["pid"]))
    name = dispatch.herdr_agent_name(d["id"])
    try:
        proc = subprocess.run(["herdr", "agent", "get", name], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        try:
            agent = (json.loads(proc.stdout or "{}").get("result") or {}).get("agent")
        except ValueError:
            return None
        return bool(agent)
    body = (proc.stdout or "") + (proc.stderr or "")
    return False if "not_found" in body else None


def own_pane_text(text: str, d: dict) -> str:
    """The pane text below this dispatch's own setup line (`... && touch <its dir>/shell-ready`).
    A reused pane still shows an earlier agent's output above it, and a usage limit printed by a
    revoked executor must not stall the dispatch that took the pane over (#753). When the setup
    line has scrolled off, the earlier agent's output has too, so the text is returned as is."""
    if not d.get("run_id") or not d.get("id"):
        return text
    marker = str(paths.run_dir(d["run_id"]) / "dispatches" / d["id"] / "shell-ready")
    raw = text.splitlines()
    flat, ends = "", []
    for line in raw:  # the setup line may wrap at the pane's width
        flat += dispatch._ANSI_SEQ.sub("", line).strip()
        ends.append(len(flat))
    at = flat.rfind(marker)
    if at < 0:
        return text
    end = at + len(marker)
    return "\n".join(raw[next(i for i, e in enumerate(ends) if e >= end) + 1:])


def agent_activity(d: dict) -> dict | None:
    """What a running agent is doing now, or None when that cannot be known
    (herdr unreachable or its pane unreadable): {"alive", "busy", "hash", "text", "status"}
    (`status` is herdr's agent status; `blocked` means it sees an approval or question UI).
    A headless process has no idle state: it is busy while its pid lives.
    A pane-hosted agent is busy when herdr reports `working` or the pane shows a
    turn in progress (agy reports idle mid-turn, so its pane decides); `hash`
    is the pane content, which changes while the agent is doing anything.
    herdr reports a codex pane `working` long after its turn ended, so for codex
    only the pane markers and the hash decide."""
    alive = agent_alive(d)
    if alive is None:
        return None
    if not alive or d.get("launcher") != "herdr":
        return {"alive": alive, "busy": alive, "hash": None, "text": None}
    name = dispatch.herdr_agent_name(d["id"])
    text = dispatch._herdr_agent_text(name)
    if text is None:
        return None
    text = own_pane_text(text, d)
    try:
        proc = subprocess.run(["herdr", "agent", "get", name], capture_output=True, text=True, timeout=30)
        agent = (json.loads(proc.stdout or "{}").get("result") or {}).get("agent") or {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    status = agent.get("status") or agent.get("agent_status")
    working = status == "working" and (d.get("adapter_id") or d.get("harness")) != "codex"
    return {"alive": True, "busy": working or dispatch._pane_busy(text), "hash": sha256_obj(text),
            "text": text, "status": status}


def _set_resumed_from(con, dispatch_id: str, parent: str, session: str | None = None) -> None:
    """Link a resumed dispatch to its parent. It continues the parent's harness
    session (the resume argv names it), so it records that id too: a later
    resume of this dispatch then still finds a session to continue."""
    try:
        con.execute("UPDATE dispatches SET resumed_from=?, session_id=COALESCE(session_id, ?) WHERE id=?",
                    (parent, session, dispatch_id))
    except sqlite3.OperationalError:
        # An older schema without the column: keep the link where inspect finds it.
        row = con.execute("SELECT override_json FROM dispatches WHERE id=?", (dispatch_id,)).fetchone()
        data = json.loads((row["override_json"] if row else None) or "{}")
        data["resumed_from"] = parent
        con.execute("UPDATE dispatches SET override_json=? WHERE id=?", (json.dumps(data), dispatch_id))


def _findings_text(con, run: dict, tid: str) -> str:
    rows = lane_repair.work_findings(con, run, state.get_task(con, run["id"], tid))
    return "; ".join(f"{r['code']} {r['location'] or ''} {r['summary'][:120]}".strip() for r in rows[:8])


def _barrier_admission_attempt() -> None:
    path = os.environ.get("OFFICE_RESTACK_BARRIER")
    if not path:
        return
    bdir = Path(path)
    bdir.mkdir(parents=True, exist_ok=True)
    attempt_1 = bdir / "attempt_1"
    attempt_2 = bdir / "attempt_2"
    try:
        fd = os.open(str(attempt_1), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        try:
            fd = os.open(str(attempt_2), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
        except FileExistsError:
            pass


@contextlib.contextmanager
def _barrier_restack_guard():
    path = os.environ.get("OFFICE_RESTACK_BARRIER")
    if not path:
        yield
        return
    bdir = Path(path)
    bdir.mkdir(parents=True, exist_ok=True)
    in_flight = bdir / "restack_in_flight"
    collision = bdir / "collision"
    attempt_2 = bdir / "attempt_2"

    with (bdir / "restack.log").open("a") as f:
        portable.lock_exclusive(f.fileno())
        try:
            f.write(f"enter:{os.getpid()}\n")
            f.flush()
        finally:
            portable.unlock(f.fileno())

    try:
        fd = os.open(str(in_flight), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        collision.touch()

    deadline = time.monotonic() + 10.0
    while not attempt_2.exists():
        if time.monotonic() > deadline:
            raise TimeoutError("Timed out waiting for second process admission attempt")
        time.sleep(0.01)

    time.sleep(0.05)

    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            in_flight.unlink()
        with (bdir / "restack.log").open("a") as f:
            portable.lock_exclusive(f.fileno())
            try:
                f.write(f"exit:{os.getpid()}\n")
                f.flush()
            finally:
                portable.unlock(f.fileno())


def _restack(con, run: dict, task: dict, worktree: str | None) -> dict | None:
    """`_restack_dependencies`, after removed work was taken out of the task branch or given back to it (#1719)."""
    from office import integration, rebase_carry
    removal = rebase_carry.apply_removals(con, run, task, worktree)
    done = _restack_dependencies(con, run, task, worktree)
    if removal is None:
        return done
    done = done or {"base": None, "merged": [], "conflict": None, "reopened": [], "line": ""}
    # The task's own files are measured from its live parents, so the removal is not counted as the task's work.
    parents = [("base", done["base"] or integration.compose_base(run))]
    for dep in task["depends"]:
        dt = state.get_task(con, run["id"], dep)
        if dt and dt["status"] == "accepted" and dt.get("accepted_revision_id"):
            parents.append((dep, con.execute("SELECT commit_sha FROM revisions WHERE id=?",
                                             (dt["accepted_revision_id"],)).fetchone()[0]))
    parents += [("returned work", commit) for commit in removal["parents"]]
    try:
        done["base"] = integration.combine(run, parents)
    except (integration.CombineConflict, paths.GitError):
        done["base"] = parents[0][1]
    done["line"] = "; ".join(x for x in (done["line"], removal["line"]) if x)
    return done


def _restack_dependencies(con, run: dict, task: dict, worktree: str | None) -> dict | None:
    """Bring the task worktree up to its dependencies' accepted revisions.

    A task built on a dependency revision that review later superseded can
    never be accepted (gates.stale_dependency). Office merges each accepted
    revision the worktree lacks; a merge is never a rebase, so the pushed
    branch needs no force-push. On a conflict the merge is aborted and the
    executor is told to make it. A dependency reopened for changes is not merged
    and is reported. Returns {"base", "merged", "conflict", "reopened", "line"}
    where `base` is every accepted dependency revision combined (the base the
    new dispatch records), or None when a merge conflicted or they cannot combine."""
    if not worktree or not (Path(worktree) / ".git").exists():
        return None
    wt = Path(worktree)
    head = paths.git(wt, "rev-parse", "HEAD")
    from office import contract, integration, rebase_carry
    onto = integration.compose_base(run)
    rebased = onto != run["base_sha"]
    # #1719: the executor resolves a conflict with the moved base; a lane repair always does.
    pinned = contract.has_rebase_carry(run) or lane_repair.is_repair(task)
    moved_to = onto
    # While the task's conflict is unresolved: the base, or the base with the earlier tasks composed on it.
    onto = rebase_carry.outstanding_repair(con, run, task["id"]) or onto
    accepted, pending, reopened = [], [], []
    if rebased:
        accepted.append(("rebased default branch", onto))
        if not gates._is_ancestor(run, onto, head):
            pending.append(("rebased default branch", "base", onto))
    for dep in task["depends"]:
        dt = state.get_task(con, run["id"], dep)
        rev_id = (dt or {}).get("accepted_revision_id")
        if dt and dt["status"] == "accepted" and rev_id:
            row = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (rev_id,)).fetchone()
            if row:
                accepted.append((dep, row["commit_sha"]))
                if not gates._is_ancestor(run, row["commit_sha"], head):
                    pending.append((dep, rev_id, row["commit_sha"]))
        elif dt and (rev_id or dt["status"] == "changes_required"):
            reopened.append({"task": dep, "status": dt["status"], "revision": rev_id})
    note = ", ".join(f"{r['task']} is {r['status']} and was not restacked" for r in reopened)

    def combine_accepted() -> str:
        try:
            return integration.combine(run, accepted, shared={
                dep: integration.shared_paths(state.get_task(con, run["id"], dep)) for dep, _ in accepted
                if dep in task["depends"]})
        except integration.CombineConflict:
            if not lane_repair.is_repair(task):
                raise
            return onto  # the repair holds the resolution, and its members' changes are inside its scope

    tips = {sha for _, sha in integration.dependency_tips(run, [(dep, sha) for dep, _, sha in pending])}
    pending = [item for item in pending if item[2] in tips]
    if not pending:
        if accepted:
            try:
                base = combine_accepted()
            except (integration.CombineConflict, paths.GitError) as exc:
                raise Refused("rebase-conflict" if rebased else "dependency-conflict",
                              f"{task['id']} cannot combine the current base with accepted dependencies: {exc}",
                              preserved="task worktree and accepted revisions", next_step="resolve the conflicting base, then rerun") from exc
            return {"base": base, "merged": [], "conflict": None, "reopened": reopened,
                    "line": "; ".join(x for x in ("task base updated to the rebased default branch" if rebased else
                                                 "task base updated to the accepted dependencies", note) if x)}
        return {"base": None, "merged": [], "conflict": None, "reopened": reopened, "line": note} if reopened else None
    # Scratch first: conflicting later dependency must never advance the real
    # task HEAD after a successful earlier merge (#580).
    if paths.git(wt, "status", "--porcelain", "--untracked-files=no").strip():
        raise Refused("restack-dirty-worktree", f"{task['id']} has uncommitted changes",
                      preserved="the task worktree",
                      next_step=f"office rerun {task['id']} --fresh --stash-wip "
                                "(Office preserves and reapplies WIP; revoke a failed pending relaunch first)")
    env = {**os.environ, **paths.commit_identity_env(wt)}
    merged = []
    with tempfile.TemporaryDirectory(prefix="office-restack-") as tmp:
        scratch = Path(tmp) / "worktree"
        paths.git(Path(run["repo_root"]), "worktree", "add", "-q", "--detach", str(scratch), head)
        failure: BaseException | None = None
        try:
            for dep, rev_id, sha in pending:
                proc = subprocess.run(["git", "-C", str(scratch), "merge", "--no-edit", "-m",
                                       f"office: restack {task['id']} onto {dep} {rev_id}", sha],
                                      capture_output=True, text=True, encoding="utf-8", env=env)
                if proc.returncode != 0:
                    files = paths.git(scratch, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
                    subprocess.run(["git", "-C", str(scratch), "merge", "--abort"], capture_output=True)
                    if rebased and dep == "rebased default branch" and not pinned:
                        raise Refused("rebase-conflict", f"{task['id']} cannot restack onto {dep} {sha[:12]}; "
                                      "executor not launched",
                                      preserved="original task HEAD and worktree",
                                      next_step=f"merge {sha[:12]} into the task branch by hand in its worktree, "
                                                f"commit the resolution, then office rerun {task['id']} --fresh")
                    base = None
                    if pinned and (rebased or lane_repair.is_repair(task)):
                        # The new dispatch is measured against the moved base, and for a repair its members' accepted
                        # work, which it is about to merge.
                        try:
                            base = combine_accepted()
                        except (integration.CombineConflict, paths.GitError):
                            base = onto
                    unmerged = [{"task": t, "revision": r, "commit": c, **({"files": files} if c == sha else {}),
                                 **({"base": moved_to} if r == "base" else {})} for t, r, c in pending]
                    return {"base": base, "merged": [], "conflict": {"task": dep, "revision": rev_id, "commit": sha,
                            "files": files}, "unmerged": unmerged, "reopened": reopened,
                            "line": f"restack onto {dep} {sha[:12]} conflicts on {', '.join(files) or 'files'}; "
                                    "task HEAD unchanged"}
                merged.append({"task": dep, "revision": rev_id, "commit": sha})
            try:
                base = combine_accepted()
            except (integration.CombineConflict, paths.GitError) as exc:
                if rebased:
                    raise Refused("rebase-conflict", f"{task['id']} cannot combine rebased base: {exc}",
                                  preserved="original task HEAD", next_step="resolve base conflict") from exc
                base = None
            if paths.git(wt, "rev-parse", "HEAD") != head:
                raise Refused("restack-raced", f"{task['id']} branch changed during restack",
                              preserved="task worktree", next_step="retry from current task revision")
            candidate = paths.git(scratch, "rev-parse", "HEAD")
            if candidate != head:
                proc = subprocess.run(["git", "-C", str(wt), "merge", "--ff-only", candidate],
                                      capture_output=True, text=True, encoding="utf-8", env=env)
                if proc.returncode != 0:
                    raise Refused("restack-publish-failed", f"cannot advance task branch: {proc.stderr[:180]}",
                                  preserved="task HEAD unchanged", next_step="inspect worktree and retry")
        except BaseException as exc:
            failure = exc
            raise
        finally:
            _remove_scratch(run["repo_root"], scratch, failure)
    return {"base": base, "merged": merged, "conflict": None, "reopened": reopened,
            "line": "; ".join(x for x in ("restacked onto " + ", ".join(f"{m['task']} {m['revision']}" for m in merged), note) if x)}


def _remove_scratch(repo_root: str, scratch: Path, failure: BaseException | None) -> None:
    """Drop the scratch worktree. A cleanup error is noted on the restack error already in
    flight instead of replacing it; with no error in flight it propagates."""
    try:
        subprocess.run(["git", "-C", str(repo_root), "worktree", "remove", "--force", str(scratch)],
                       capture_output=True)
    except Exception as exc:
        if failure is None:
            raise
        failure.add_note(f"scratch worktree cleanup failed: {exc}")


def _save_wip(wt: Path, tid: str, token: str) -> str:
    """Record dirty tracked and untracked WIP as a stash-shaped commit under refs/office/wip/<token>
    and clean the worktree. refs/stash is shared by every worktree and is only an index-addressed
    stack, so Office never pushes to or drops from it: nothing a foreign `git stash` does can
    shift or remove this entry. `git stash apply --index <sha>` restores it."""
    env = {**os.environ, **paths.commit_identity_env(wt)}
    head = paths.git(wt, "rev-parse", "HEAD")

    def commit(tree: str, subject: str, *parents: str) -> str:
        return paths.git(wt, "commit-tree", tree, *(a for p in parents for a in ("-p", p)), "-m", subject, env=env)

    index_tree = paths.git(wt, "write-tree")
    index_commit = commit(index_tree, f"index on {tid}", head)
    with tempfile.TemporaryDirectory(prefix="office-wip-") as tmp:
        tracked = {**env, "GIT_INDEX_FILE": str(Path(tmp) / "tracked")}
        paths.git(wt, "read-tree", index_tree, env=tracked)
        paths.git(wt, "add", "--update", env=tracked)
        work_tree = paths.git(wt, "write-tree", env=tracked)
        listed = subprocess.run(["git", "-C", str(wt), "ls-files", "-z", "--others", "--exclude-standard"],
                                capture_output=True, text=True, encoding="utf-8", check=True)
        # `git add -N`: listed in the index, yet neither in its tree nor among the untracked files, so without this
        # they are in no part of the saved commit and the reset below deletes them (#1661).
        intended = subprocess.run(["git", "-C", str(wt), "diff", "--name-only", "-z", "--no-renames", "--diff-filter=A"],
                                  capture_output=True, text=True, encoding="utf-8", check=True)
        names = [n for n in (listed.stdout + intended.stdout).split("\0") if n]
        parents = [head, index_commit]
        if names:
            # Literal: a name like `:(exclude)x` is a file here, not a pattern that leaves files out.
            untracked = {**env, "GIT_INDEX_FILE": str(Path(tmp) / "untracked"), "GIT_LITERAL_PATHSPECS": "1"}
            paths.git(wt, "add", "--pathspec-from-file=-", "--pathspec-file-nul", env=untracked,
                      input_text="\0".join(names) + "\0")
            parents.append(commit(paths.git(wt, "write-tree", env=untracked), f"untracked files on {tid}"))
    saved = commit(work_tree, f"office: preserve {tid} WIP before restack [{token}]", *parents)
    paths.git(wt, "update-ref", f"refs/office/wip/{token}", saved)
    paths.git(wt, "reset", "--hard", "-q", "HEAD")
    if names:
        paths.git(wt, "clean", "-fdq")
    return saved


@contextlib.contextmanager
def _stash_wip(wt: Path, tid: str):
    """Office-owned, opt-in preservation of dirty tracked/untracked WIP for a restack.

    The WIP is held in an Office ref, not refs/stash (see _save_wip), and dropped by deleting
    that ref after a clean restore. On any restore failure it is appended to refs/stash with
    `git stash store`, which only pushes, so WIP is never silently dropped and no foreign stash
    entry is touched. A restore failure never replaces an error already raised by the restack.
    """
    if not (wt / ".git").exists() or not paths.git(wt, "status", "--porcelain").strip():
        yield
        return
    token = uuid.uuid4().hex
    ref = f"refs/office/wip/{token}"
    try:
        saved = _save_wip(wt, tid, token)
    except (paths.GitError, subprocess.CalledProcessError) as exc:
        raise Refused("restack-wip-save-failed", f"Office could not save {tid}'s WIP: {str(exc)[:160]}",
                      preserved="task worktree", next_step=f"inspect {tid}'s worktree before retrying") from exc

    def retain() -> None:
        """Make the saved WIP visible in `git stash list`; the Office ref also stays until stored."""
        with contextlib.suppress(Exception):
            stored = subprocess.run(["git", "-C", str(wt), "stash", "store", "-m",
                                     f"office: preserve {tid} WIP before restack [{token}]", saved],
                                    capture_output=True, text=True, encoding="utf-8")
            if stored.returncode == 0:
                paths.git(wt, "update-ref", "-d", ref, check=False)

    def restore() -> Refused | None:
        applied = subprocess.run(["git", "-C", str(wt), "stash", "apply", "--index", saved],
                                 capture_output=True, text=True, encoding="utf-8")
        if applied.returncode:
            retain()
            return Refused("restack-wip-restore-conflict",
                           f"{tid} WIP could not be reapplied cleanly after restack; saved stash {saved[:12]} "
                           f"remains available; {applied.stderr[:130]}",
                           preserved=f"stash {saved} and current task worktree",
                           next_step=f"resolve the worktree conflict using saved stash {saved[:12]} before rerunning")
        paths.git(wt, "update-ref", "-d", ref, check=False)
        return None

    try:
        yield
    except BaseException as exc:
        try:
            conflict = restore()
        except Exception as restore_exc:
            conflict = None
            retain()
            exc.add_note(f"{tid} WIP restore failed: {restore_exc}; saved stash {saved[:12]} may remain")
        if conflict is not None:
            if isinstance(exc, state.OfficeError):
                exc.preserved = "; ".join(x for x in (exc.preserved, conflict.preserved) if x)
            exc.add_note(conflict.message)
        raise
    conflict = restore()
    if conflict is not None:
        raise conflict


def _sticky_check(con, run: dict, task: dict, parent: dict) -> str | None:
    """Why the parent's route may not run again now, from current evidence."""
    if parent.get("role") != "executor":
        return None
    try:
        dispatch.qualify_recorded_route(con, run, task, parent.get("route") or {}, observe=True)
    except (Refused, Usage) as exc:
        return exc.message
    except sqlite3.Error as exc:
        return f"route evidence could not be read: {exc}"
    return None


def _route_decision(con, run: dict, task: dict, parent: dict, *, as_model: str | None, reroute: bool,
                    resume: bool, quote: str | None = None) -> dict | None:
    """The route this rerun declares or re-evaluates, or None to keep the parent's route.

    `--as` names a route with orchestrator authority unless `--quote` records the user; `--reroute`
    routes from current evidence; a route declared between rounds (`office amend route`)
    is followed. A resumed session keeps its harness, so only `--as` on the same harness resumes."""
    if as_model is not None:
        if resume:
            cand = candidates.declared_decision(as_model, role="executor", config=state.pinned_config(run),
                                                repo_root=run.get("repo_root"), run_id=run["id"])["candidate"]
            if cand["harness"] != (parent.get("adapter_id") or parent.get("harness")):
                raise Refused("resume-impossible", f"cannot resume {task['id']} on {cand['harness']}: "
                              f"{parent['id']}'s session belongs to {parent.get('adapter_id') or parent.get('harness')}",
                              scope=task["id"], preserved="the task worktree", next_step=f"{_fresh_cmd(task['id'])} --as {as_model}")
            if cand.get("invocation_model_id") != parent.get("model") or cand.get("effort") != parent.get("effort"):
                raise Refused("resume-impossible", f"cannot resume {task['id']} on {as_model}: {parent['id']}'s session "
                              f"keeps its model and effort ({parent.get('model')}@{parent.get('effort')})",
                              scope=task["id"], preserved="the task worktree", next_step=f"{_fresh_cmd(task['id'])} --as {as_model}")
        decision = dispatch.named_executor_route(con, run, task, as_model, quote=quote)
        if decision.get("status") != "selected":
            raise Refused("no-route", dispatch._route_failure(task["id"], decision), scope=task["id"],
                          next_step=dispatch._route_next(decision, task["id"], run))
        return decision
    if reroute:
        decision = dispatch.planned_route(con, run, task, reroute=True)
        if decision.get("status") != "selected":
            raise Refused("no-route", dispatch._route_failure(task["id"], decision), scope=task["id"],
                          next_step=dispatch._route_next(decision, task["id"], run))
        return decision
    rec = state.recorded_route(task)
    declared = rec.get("declared") and dispatch._route_quote(rec)
    if declared and routing.candidate_id(rec["candidate"]) != parent.get("triple"):
        # A route declared between rounds (office amend route) is followed, not the parent's.
        if resume:
            raise Refused("resume-impossible", f"{task['id']}'s route was changed since {parent['id']}; a resumed "
                          "session keeps its own", scope=task["id"], next_step=_fresh_cmd(task["id"]))
    if not declared and state.returned_to_automatic(task):  # `amend route --auto` dropped the parent's reroute (#1106)
        decision = dispatch.replan_from_slate(con, run, task)
    else:
        decision = _reused_route(con, run, task, parent, rec if declared else parent.get("route") or {},
                                 fall_through=not resume)
    cand = decision["candidate"]
    if resume and (cand["harness"], cand.get("invocation_model_id"), cand.get("effort")) != (
            parent.get("adapter_id") or parent.get("harness"), parent.get("model"), parent.get("effort")):
        raise Refused("resume-impossible", f"cannot resume {task['id']}: {parent['id']}'s session keeps its "
                      f"harness, model and effort ({parent.get('harness')}/{parent.get('model')}@{parent.get('effort')})",
                      scope=task["id"], preserved="the task worktree", next_step=_fresh_cmd(task["id"]))
    return decision


def _reused_route(con, run: dict, task: dict, parent: dict, route: dict, *, observe: bool = False,
                  fall_through: bool = False) -> dict:
    """Requalify the route a rerun reuses. A user deny that now rejects it drops the route: the rerun
    re-picks from the approved plan and records the change (#1106). Any other refusal (quota, usage limit,
    outage) falls through to the next allowed rung when the rerun may change route (`fall_through`: a fresh
    session, not a resume) and records the notice (#1454); a resume stays route-unavailable."""
    try:
        return dispatch.qualify_recorded_route(con, run, task, route, observe=observe)
    except Refused as exc:
        if exc.category == "route-denied":
            return dispatch.replan_from_slate(con, run, task, denied=(routing.candidate_id(route["candidate"]),
                                                                     exc.data.get("reason") or exc.message),
                                              observe=observe)
        original = routing.candidate_id(route["candidate"]) if route.get("candidate") else parent.get("triple")
        if fall_through:
            decision = dispatch.planned_route(con, run, task, reroute=True, observe=observe)
            if decision.get("status") == "selected":
                taken = [{"route": original, "reason": exc.message}]
                return {**decision, "route_source": "fallback", "fallbacks_taken": taken, "planned": {"primary": original},
                        "route_note": f"route {original} cannot run now; fell through to the next allowed rung"}
        fix = f"{_fresh_cmd(task['id'])} falls through to the next allowed rung once one qualifies"
        if exc.next_step:
            fix += f"; {exc.next_step}"
        raise Refused("route-unavailable",
                      f"{task['id']}'s original route {original} cannot run now: {exc.message}",
                      scope=task["id"], preserved="the task worktree and its route history", next_step=fix) from exc


def observed_route(con, run: dict, task: dict) -> dict | None:
    """The executor route an unfinished task's next launch takes, for `office status` (#1106 F6).

    Read-only: no quota probe and no write. A task with a dispatch reuses its recorded route as a rerun
    does (`_reused_route`), and a user deny that rejects it re-picks from the plan. Any other task takes
    the planned slate in order (`dispatch.planned_route`). Returns {"decision"} for the route that will
    run; {"route", "planned", "failure"} when the selection fails, naming the route status reports and
    why it was rejected; None when the task has neither a plan slate nor a recorded route."""
    tid = task["id"]
    rec = state.recorded_route(task)
    slate = dispatch._planned_slate(con, run, tid)
    if not rec and not slate:
        return None
    primary = (slate or {}).get("primary") or routing.candidate_id(rec["candidate"])
    returned = state.returned_to_automatic(task)
    try:
        if rec and task.get("current_dispatch_id") and not returned:
            decision = _reused_route(con, run, task, {}, rec, observe=True, fall_through=True)
        else:
            decision = dispatch.planned_route(con, run, {**task, "route_json": None} if returned else task,
                                              observe=True)
    except Refused as exc:
        if exc.category == "route-unavailable":
            return {"route": routing.candidate_id(rec["candidate"]), "planned": False, "failure": exc.message}
        return {"route": primary, "planned": bool(slate), "failure": exc.message.removeprefix(f"{tid}: ")}
    if decision.get("status") != "selected":
        return {"route": primary, "planned": bool(slate),
                "failure": dispatch._route_failure(tid, decision).removeprefix(f"{tid}: ")}
    return {"decision": decision}


def _mode_required(tid: str) -> Usage:
    return Usage("rerun-mode", f"say how to rerun {tid}: --resume continues the ended session with its context "
                 "(native harness resume); --fresh starts a new session with the open findings in its brief",
                 next_step=f"office rerun {tid} --resume | {_fresh_cmd(tid)}")


def _rerun_locked(con, run: dict, tid: str, *, resume: bool, fresh: bool, reroute: bool = False,
          as_model: str | None = None, quote: str | None = None, cli: str | None = None, external: bool = False,
          review_as: str | None = None, review_cli: str | None = None, review_external: bool = False,
          stash_wip: bool = False, ignore_deps: bool = False) -> Result:
    if stash_wip and not fresh:
        raise Usage("stash-wip-needs-fresh", "--stash-wip requires --fresh",
                    next_step=f"{_fresh_cmd(tid)} --stash-wip")
    counted = routing.launch_counts(con)
    if resume == fresh and review_as is None:
        raise _mode_required(tid)
    if reroute and resume:
        raise Usage("rerun-mode", "--reroute starts a new session on another route; a resumed session keeps its own",
                    next_step=f"{_fresh_cmd(tid)} --reroute")
    if reroute and as_model is not None:
        raise Usage("invalid-override", "--reroute routes from evidence; --as names the route yourself")
    dispatch.validate_route_quote(quote, as_model)
    if cli and as_model is None:
        raise Usage("invalid-override", "--cli needs --as <harness>/<model>[@effort] so the rerun records what runs")
    if cli and external:
        raise Usage("invalid-override", "a CLI launch and an external launch are mutually exclusive")
    if (review_cli or review_external) and review_as is None:
        raise Usage("invalid-override", "--review-cli/--review-external need --review-as <harness>/<model>[@effort]")
    if review_cli and review_external:
        raise Usage("invalid-override", "a CLI review and an external review are mutually exclusive")
    if review_as is not None:
        # the route's shape and capability, before any pin is written
        candidates.declared_decision(review_as, flag="--review-as", role="code_reviewer", config=state.pinned_config(run),
                                    run_id=run["id"])
    task = state.get_task(con, run["id"], tid)
    if task is None:
        raise Usage("unknown-task", f"no task {tid}")
    if task["status"] == "cancelled" or (task["status"] == "accepted" and not gates.stale_dependency(con, run, task)):
        # A stale accepted dependent is the exception: status already recommends rerun.
        # The next launch preserves accepted evidence, with one writer and one lease (#856).
        raise Refused("task-done", f"{tid} is {task['status']}; nothing to rerun", scope=tid)
    if task["role"] == "planner":
        return _rerun_planner(con, run, tid, resume=resume, fresh=fresh,
                              ignored=[f"--{f}" for f, on in (("reroute", reroute), ("as", as_model), ("cli", cli), ("external", external),
                                                              ("review-as", review_as), ("stash-wip", stash_wip)) if on])
    if review_as is not None and gates.unavailable_review_block(con, run, task):
        # The revision is final and only its review is missing: the rerun is the review, never an executor.
        res = gates.review_only(con, run, tid, review_as=review_as, review_cli=review_cli, review_external=review_external,
                                quote=quote)
        ignored = [f"--{f}" for f, on in (("resume", resume), ("fresh", fresh), ("reroute", reroute), ("as", as_model),
                                          ("cli", cli), ("external", external)) if on]
        if ignored:
            res.lines.append(f"{tid} {' '.join(ignored)} ignored: no executor rerun applies to a review-only block")
        return res
    if resume == fresh:
        raise _mode_required(tid)
    live = gates.live_task_session(con, run["id"], tid)
    if live:
        raise Refused("worker-live", f"{tid} still has a live worker ({live})", scope=tid,
                      next_step=f'office prompt {tid} -- "<message>" to reach it (an amendment already tells it to '
                                f"resubmit), or office revoke {tid} to end it first")
    from office import queuecmd
    if paused := queuecmd.paused_block(con, run["id"], tid):  # as office dispatch refuses it
        raise Refused("scheduler-paused", f"{paused['id']} is paused by the operator", scope=tid,
                      next_step=queuecmd.resume_command(paused))
    parent = _last_ended_executor(con, run, tid)
    if parent is None:
        raise Refused("no-ended-executor", f"{tid} has no ended executor session to rerun", scope=tid,
                      next_step=f"office dispatch {tid}")
    held = None if ignore_deps else restack_hold(con, run, tid)
    if held:
        raise Refused("restack-held", held, scope=tid, preserved="the task worktree",
                      next_step=f"office wait, or {_fresh_cmd(tid)} --ignore-deps to restack it now")
    rec = state.recorded_route(task)
    if (external and as_model is None and not reroute and not (parent.get("route") or {}).get("candidate")
            and not (rec.get("declared") and dispatch._route_quote(rec))):
        raise Refused("no-route", f"{tid} has no route to carry --external; name one with --as", scope=tid,
                      next_step=f"{_fresh_cmd(tid)} --as <harness>/<model>[@effort]")
    decision = _route_decision(con, run, task, parent, as_model=as_model, quote=quote, reroute=reroute, resume=resume)
    extra = None
    resume_notice = None
    start = None
    if lane_repair.is_repair(task):
        lane_repair.require_members_accepted(con, run, task)
        try:
            start = lane_repair.start_commit(con, run, task)
        except Refused as exc:
            if exc.category != "repair-start-conflict" or not (Path(parent.get("worktree") or "") / ".git").exists():
                raise
            # A redone member or a moved base conflicts with the repair's own work: its executor merges it, below.
    if resume:
        why = None
        # An id never seen live (herdr reported none, the banner scrolled away)
        # may still be proven by the session's own transcript (#406).
        session = parent.get("session_id") or dispatch.backfill_session(con, run, parent)
        adapter = adapters.load_all().get(parent.get("adapter_id") or parent.get("harness") or "")
        argv = None
        if not session:
            why = (f"{parent['id']} has no stored harness session id (it ran headless, so there is no session to "
                   f"continue; a fresh session starts from the preserved worktree and the current contract)")
        elif adapter is None:
            why = f"no adapter {parent.get('adapter_id') or parent.get('harness')} for {parent['id']}"
        else:
            argv = adapters.resume_argv(adapter, "worker", session_id=session, model=parent.get("model") or "",
                                        effort=parent.get("effort") or "", cwd=Path(parent.get("worktree") or "."))
            if argv is None:
                why = f"adapter {adapter.get('id')} declares no resume form"
        if why is None:
            alive = agent_alive(parent)
            if alive is None:
                why = f"cannot tell whether {parent['id']}'s agent is still running (herdr unreachable)"
            elif alive:
                why = f"{parent['id']}'s agent is still running; resuming it would start a second writer"
        if why:
            raise Refused("resume-impossible", f"cannot resume {tid}: {why}", scope=tid, preserved="the task worktree",
                          next_step=_fresh_cmd(tid))
        resume_notice = _cold_resume_notice(tid, parent, session)
        found = _findings_text(con, run, tid)
        extra = {"resume": {"parent": parent["id"], "session_id": session, "argv": argv[0], "herdr_kind": argv[1],
                            "findings": found}}
    launch_prefs = {k: v for k, v in (("cli", cli), ("external", external)) if v}
    # The route this rerun runs: a declared or re-evaluated one, else the parent's (launch form only).
    parent_route = parent.get("route") or {}
    launch = decision or ({**parent_route, "status": "selected", "selected": parent.get("triple")}
                          if launch_prefs and parent_route.get("candidate") else None)
    if launch_prefs and not launch:
        raise Refused("no-route", f"{tid} has no route to carry --{'cli' if cli else 'external'}; name one with --as",
                      scope=tid, next_step=f"{_fresh_cmd(tid)} --as <harness>/<model>[@effort]")
    if launch and launch_prefs:
        launch = {**launch, "launch": launch_prefs}
    def bring_up_to_date(worktree: str | None) -> dict | None:
        nonlocal start
        if start and worktree:  # a repair takes its start commit instead of a dependency restack
            from office import rebase_carry
            try:
                lane_repair.advance(Path(worktree), tid, start)
                if not rebase_carry.holds_removals(con, run):
                    return None
            except Refused as exc:
                if exc.category != "repair-start-conflict":
                    raise
            start = None  # its own commits conflict with it, or may hold a removed task's work
        return None if start else _restack(con, run, task, worktree)

    with _barrier_restack_guard():
        if stash_wip and parent.get("worktree"):
            with _stash_wip(Path(parent["worktree"]), tid):
                restack = bring_up_to_date(parent["worktree"])
        else:
            restack = bring_up_to_date(parent.get("worktree"))
    if start:
        extra = {**(extra or {}), "repair_start": start}
        if resume:
            extra["resume"]["findings"] = (f"your worktree was brought to the reviewed composition {start[:12]}; "
                                           + extra["resume"]["findings"])
    if restack:
        extra = {**(extra or {}), "restack": {k: restack.get(k) for k in ("merged", "conflict", "unmerged", "reopened")}}
        if resume:
            # A resumed session reads only its prompt pointer first: name the restack there.
            instruction = restack["line"]
            if restack.get("conflict"):
                missing = restack.get("unmerged") or [restack["conflict"]]
                instruction = ("RESTACK FIRST: merge " + ("" if missing[0]["revision"] == "base" else "the accepted dependencies ")
                               + ", ".join(f"{m['task']} {m['commit']}"
                                           + (f" (conflicts on {', '.join(m['files'])})" if m.get("files") else "")
                                           for m in missing)
                               + "; resolve conflicts inside your scope, commit each merge, then run checks and submit. "
                               "Read the updated brief for every required merge; do not rebase or force-push")
            extra["resume"]["findings"] = "; ".join(x for x in (instruction, extra["resume"]["findings"]) if x)
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        if decision:
            if full := routing.filled_since(con, decision.get("candidate"), counted):
                raise Refused("route-full", full, scope=tid, next_step=f"office rerun {tid} again")
            dispatch._record_routing(con, run, decision)
            dispatch.note_route(con, run, task, decision)
        pin_lines: list[str] = []
        if review_as is not None:
            pin = gates.review_pin(review_as, review_cli, review_external, quote=quote)
            gates.store_review_pin(con, run, tid, [tid], pin)
            from office import convergence
            lane = next((sc for sc in convergence.all_scopes(con, run) if tid in sc["tasks"]), None) \
                if contract.is_convergence(run) else None
            if lane:  # the lane reviewer reads this pin: say which of its tasks it does not cover
                pin_lines = gates.pin_notices(con, run, lane["tasks"], pin, [])
        did = dispatch.request_launch(con, run, tid, role="executor", fix_of=task.get("current_revision_id"),
                                      extra=extra, base=start or (restack or {}).get("base"), decision=launch)
        if restack and (restack["merged"] or restack["conflict"]):
            state.emit(con, run, "task.restacked", f"{tid} {restack['line']}", task_id=tid, dispatch_id=did)
        if resume:
            _set_resumed_from(con, did, parent["id"], session)
        if (reroute and parent.get("stall_kind") == "usage_limit" and launch
                and launch.get("selected") != parent.get("triple")):
            state.emit(con, run, "route.fallback",
                       f"{tid} rerouted after {parent['id']}'s usage_limit from {parent.get('triple')} "
                       f"to {launch['selected']} as {did} (orchestrator-initiated)",
                       task_id=tid, dispatch_id=did,
                       payload={"before": parent.get("triple"), "after": launch["selected"],
                                "source": "usage_limit", "actor": "orchestrator"})
        state.emit(con, run, "task.rerun", f"{tid} rerun {'--resume from ' + parent['id'] if resume else '--fresh'} "
                   f"as {did}", task_id=tid, dispatch_id=did)
    jobs.kick(con, run["id"])
    if reroute:
        note = "rerouted"
    elif (decision or {}).get("route_source") == "fallback":
        note = "fell through to the next allowed rung"
    elif ((launch or parent.get("route")) or {}).get("override"):
        note = "user override"
    elif ((launch or parent.get("route")) or {}).get("route_authority", {}).get("actor") == "orchestrator":
        note = "orchestrator choice"
    else:
        note = "original route"
    route = launch["selected"] if launch else parent.get("triple")
    res = Result(lines=[f"{tid} -> {did} executor {'resuming ' + parent['id'] if resume else 'fresh session'}"
                        f" on {route} ({note}) launching"]
                 + ([f"{tid} {restack['line']}"] if restack else []))
    res.lines.extend(f"  {line}" for line in dispatch.launch_instructions(run, state.get_dispatch(con, did)))
    res.notices.extend(pin_lines)
    if resume_notice:
        res.notices.append(resume_notice)
    res.next = "exceptions only; office status"
    return res


@contextlib.contextmanager
def _rerun_task_guard(run: dict, tid: str, *, blocking: bool = True):
    """Serialize admission through restack and launch for one task/worktree.

    request_launch's SQLite transaction prevents duplicate live dispatches, but
    the restack edits the physical worktree before that transaction. A stable
    per-task flock makes a second rerun recheck status after the first launch.
    The kernel releases this lock after process death (#856). A mechanical
    restack uses nonblocking admission so an inline job cannot wait on the
    manual rerun that kicked it.
    """
    lock_dir = paths.run_dir(run["id"]) / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"rerun-{sha256_obj(tid)[:16]}.lock"
    if blocking:
        _barrier_admission_attempt()
    with lock_path.open("a") as fd:
        try:
            portable.lock_exclusive(fd.fileno(), blocking=blocking)
        except BlockingIOError:
            if blocking:
                raise
            yield False
            return
        try:
            yield True
        finally:
            portable.unlock(fd.fileno())


def _rerun_planner(con, run: dict, tid: str, *, resume: bool, fresh: bool, ignored: list[str]) -> Result:
    """Relaunch a planner whose session ended without a plan (#1540): it never was an executor to rerun nor a plan task
    to dispatch. Its brief is built at launch from every contract request no revision has taken."""
    if ignored:
        raise Usage("planner-rerun", f"{', '.join(ignored)} does not apply to the planner", next_step=f"office rerun {tid} --fresh")
    if resume == fresh:
        raise _mode_required(tid)
    from office import queuecmd
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        run = state.get_run(con, run["id"])
        if state.is_terminal(run):
            raise Refused("run-terminal", f"run is {run['phase']}")
        if paused := queuecmd.paused_block(con, run["id"], tid):  # as office dispatch refuses it
            raise Refused("scheduler-paused", f"{paused['id']} is paused by the operator", scope=tid,
                          next_step=queuecmd.resume_command(paused))
        if live := gates.live_task_session(con, run["id"], tid):
            raise Refused("planner-live", f"{tid} still has a live planner ({live})", scope=tid,
                          next_step=f'office prompt {tid} -- "<message>" to reach it, or office revoke {tid} to end it first')
        # Read under the lock: a planner that just finished may have taken the last request.
        waiting = [r[0] for r in con.execute("SELECT 'A' || seq FROM amendments WHERE run_id=? AND class='contract' "
                                             "AND to_plan_version IS NULL ORDER BY seq", (run["id"],))]
        if run["plan_version"] and not waiting:
            raise Refused("task-done", f"{tid} has no contract amendment left to plan", scope=tid, next_step="office status")
        did = dispatch.create_planner_task(con, run, fresh=fresh)
        state.emit(con, run, "task.rerun", f"{tid} planner rerun as {did}", task_id=tid, dispatch_id=did)
    jobs.kick(con, run["id"])
    return Result(lines=[f"{tid} -> {did} planner {'fresh session' if fresh else 'resuming its session when it can'} launching"
                         + (f" | plans {', '.join(waiting)}" if waiting else "")],
                  next="no action; the revised plan returns here (unaffected work continues)")


def rerun(con, run: dict, tid: str, *, resume: bool, fresh: bool, reroute: bool = False,
          as_model: str | None = None, quote: str | None = None, cli: str | None = None, external: bool = False,
          review_as: str | None = None, review_cli: str | None = None, review_external: bool = False,
          stash_wip: bool = False, ignore_deps: bool = False) -> Result:
    with _rerun_task_guard(run, tid):
        return _rerun_locked(con, run, tid, resume=resume, fresh=fresh, reroute=reroute,
                             as_model=as_model, quote=quote, cli=cli, external=external,
                             review_as=review_as, review_cli=review_cli, review_external=review_external,
                             stash_wip=stash_wip, ignore_deps=ignore_deps)


def _reclaim():
    fn = getattr(dispatch, "reclaim_pane", None)
    if fn is None:
        raise Refused("reclaim-unavailable", "this runtime has no pane reclaim; close the pane by hand")
    return fn


def dismiss(con, run: dict, target: str | None, *, all_: bool = False) -> Result:
    if not all_ and not target:
        raise Usage("dismiss-target", "name what to dismiss", next_step="office dismiss <task|dispatch|--all>")
    q = "SELECT id FROM dispatches WHERE run_id=? AND launcher='herdr' AND pane_id IS NOT NULL"
    args: tuple = (run["id"],)
    single = bool(target and target.upper().startswith("D"))
    if single:
        q += " AND id=?"
        args += (target[0].upper() + target[1:],)
    elif target:
        q += " AND task_id=?"
        args += (target.upper(),)
    rows = [state.get_dispatch(con, r["id"]) for r in con.execute(q + " ORDER BY started_at NULLS FIRST", args).fetchall()]
    if single and not rows:
        raise Refused("no-pane", f"{target} has no Office pane", scope=target)
    live = [d["id"] for d in rows if d["status"] in ("launching", "running") and not d.get("ended_at")]
    if single and live:
        raise Refused("dispatch-live", f"{target} is still running; office revoke its task first", scope=target)
    reclaim = _reclaim()
    lines = []
    for d in rows:
        if d["id"] in live:
            continue
        lines.append(f"{d['id']} pane {d['pane_id']}: {reclaim(run, d['id'], explicit=True)}")
    if live:
        lines.append(f"left running: {', '.join(live)}")
    return Result(lines=lines or ["no ended dispatch panes to dismiss"], next="exceptions only; office status")


def reclaim_all(run: dict) -> None:
    """Snapshot then close every Office pane of the run (close, abandon)."""
    fn = getattr(dispatch, "reclaim_pane", None)
    if fn is None:
        return
    con = db.connect()
    try:
        ids = [r["id"] for r in con.execute("SELECT id FROM dispatches WHERE run_id=? AND launcher='herdr' "
                                            "AND pane_id IS NOT NULL", (run["id"],)).fetchall()]
    finally:
        con.close()
    for did in ids:
        try:
            fn(run, did, explicit=True)
        except Exception:  # noqa: BLE001 - closing a run never fails on one pane
            pass
