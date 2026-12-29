"""One role-aware `office submit`.

Planner: the run's plan draft (.office/plans/<run>/PLAN.md) becomes the next plan version.
Executor: the worktree as it is right now (commits plus uncommitted edits)
becomes an immutable revision, and every applicable gate is queued. The same
tree under the same lease and applied version is the same submission, so a
lost response never duplicates work.
"""
from __future__ import annotations

import os
import posixpath
import shlex
import stat
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from office import (
    briefs, contract, db, discovery, dispatch as dispatch_mod, gates, jobs, lane_repair, paths, planpath, plans, portable,
    state, storage_rules, version,
)
from office.result import Result
from office.state import Refused, Usage
from office.util import dumps, now_iso, sha256_bytes, sha256_file, sha256_obj, short
def _draft(con, root: Path, run: dict) -> Path:
    planpath.relocate_legacy(con, root)
    return planpath.draft(root, run)


# A task blocked by its own worker's refused or scope-requesting submit. The
# worker may still resubmit (revert, or after the amendment), so these do not
# refuse a submit the way an orchestrator pause does.
SELF_BLOCK = ("submit refused", "scope requested", "raised")


def self_blocked(task: dict) -> bool:
    return task["status"] == "blocked" and (task.get("pause_reason") or "").startswith(SELF_BLOCK)


def _record_block(con, run: dict, task: dict, d: dict, reason: str, state_key: str, state_val: dict,
                  keep_id: bool = False) -> None:
    """Durable: the task is a blocker the orchestrator sees at once, and the
    dispatch keeps what it was blocked on. Caller holds the transaction. Ownership is
    re-read here: a revoke or takeover since the caller looked refuses and changes nothing.
    `keep_id` joins a block this task is already in (a second raise) instead of replacing its id."""
    import json
    task = state.get_task(con, run["id"], task["id"])
    if task["current_dispatch_id"] != d["id"]:
        raise Refused("superseded-dispatch", f"{task['id']} now belongs to a newer dispatch; this session's submit is rejected",
                      scope=task["id"], preserved="your worktree", next_step="stop; the current holder continues the task")
    if dispatch_mod.live_lease(con, run["id"], d["lease_id"]) is None:
        raise Refused("lease-lost", f"{task['id']} lease is no longer held by this session (revoked or taken over)",
                      scope=task["id"], preserved="your worktree", next_step="stop; the orchestrator decides what happens next")
    if task["status"] in ("paused", "blocked", "cancelled") and not self_blocked(task):
        raise Refused("task-paused", f"{task['id']} is {task['status']}: {task.get('pause_reason') or ''}",
                      scope=task["id"], preserved="your worktree", next_step="stop and wait; the orchestrator is resolving it")
    row = con.execute("SELECT override_json FROM dispatches WHERE id=?", (d["id"],)).fetchone()
    data = json.loads((row["override_json"] if row else None) or "{}")
    data[state_key] = state_val
    if not (keep_id and self_blocked(task) and data.get("block_id")):
        data["block_id"] = uuid.uuid4().hex[:12]  # names this block: a stale notice cannot lift a newer one
    # Never replace another blocker (revoke, orchestrator pause) with this one. A
    # `submitted` task is blocked too: its revision and gates stay as they are (acceptance
    # waits while the task is blocked) and the status it had is kept to restore on unblock.
    if task["status"] in ("running", "launching", "changes_required", "submitted"):
        data["blocked_from"] = task["status"]
        state.update_task(con, run["id"], task["id"], status="blocked", pause_reason=reason)
    elif self_blocked(task):
        state.update_task(con, run["id"], task["id"], pause_reason=reason)
    con.execute("UPDATE dispatches SET override_json=? WHERE id=?", (json.dumps(data), d["id"]))


def block_id(con, dispatch_id: str | None) -> str | None:
    import json
    row = con.execute("SELECT override_json FROM dispatches WHERE id=?", (dispatch_id,)).fetchone() if dispatch_id else None
    return json.loads((row["override_json"] if row else None) or "{}").get("block_id")


def unblock_self(con, run: dict, task: dict) -> str | None:
    """Lift a block this task's own worker caused, back to the status it was blocked from
    (`running` for a block recorded before that was kept). Caller holds the transaction.
    Returns the restored status, or None when the task is not self-blocked."""
    import json
    if not self_blocked(task):
        return None
    d = state.get_dispatch(con, task["current_dispatch_id"]) if task.get("current_dispatch_id") else None
    prior = json.loads((d or {}).get("override_json") or "{}").get("blocked_from")
    if prior not in ("running", "launching", "changes_required", "submitted"):
        prior = "running"
    if prior == "submitted" and not task.get("current_revision_id"):
        prior = "running"
    state.update_task(con, run["id"], task["id"], status=prior, pause_reason=None)
    return prior


def submit(con, run: dict, *, cwd: Path, plan_path: str | None = None, redirect: dict | None = None,
           request_scope: list[str] | None = None, reason: str = "", exempt: str | None = None,
           no_change: bool = False) -> Result:
    """A refusal inside a dispatch is recorded on it, so a worker that stopped
    after one can be told from one that is still working."""
    try:
        if request_scope:
            return request_scope_change(con, run, cwd=cwd, files=request_scope, reason=reason)
        return _submit(con, run, cwd=cwd, plan_path=plan_path, redirect=redirect, exempt=exempt, reason=reason,
                       no_change=no_change)
    except Refused as exc:
        dispatch_id = os.environ.get("OFFICE_DISPATCH_ID")
        # outside-scope records its own events, which also block the task on exit.
        if dispatch_id and exc.category != "outside-scope":
            d = state.get_dispatch(con, dispatch_id)
            if d is not None and d["run_id"] == run["id"]:
                with db.transaction(con, run["id"]):
                    state.emit(con, run, "submit.rejected", f"{exc.category}: {exc.message}", audience="runtime",
                               task_id=d.get("task_id"), dispatch_id=dispatch_id, payload={"code": exc.category})
                    if exc.category not in ("self-review-ledger-signaled", "self-review-missing", "self-review-stale",
                                            "self-review-exemption", "no-change-submit"):
                        signal_refused(con, run, d, f"{exc.category}: {exc.message}")
        raise


def signal_refused(con, run: dict, d: dict, reason: str) -> None:
    """A refused submit is a worker stopped on something only the orchestrator resolves: `office
    wait` returns for it at once. Caller holds the transaction."""
    tid = d.get("task_id") or "run"
    if reason.startswith("superseded-dispatch"):  # a stale session ended itself; the current holder continues
        nxt = f"none: {tid} has a newer session; office status shows it"
    else:
        task = state.get_task(con, run["id"], tid)
        amend = f'office amend {tid} -- "<change>"'
        if task and lane_repair.is_repair(task):  # an ordinary amendment of its members only blocks them (#1719)
            first, scope = lane_repair.amend_step(con, run, task)
            amend = f'{first}office amend {scope} --contract -- "<change>"'
        nxt = f"office status; then office rerun {tid} --resume|--fresh, office revoke {tid}, or {amend}"
    state.signal_orchestrator(con, run, source="submit refused", task_id=d.get("task_id"), dispatch_id=d["id"],
                              reason=reason, next_step=nxt)


def _bounded(argv: list[str], cwd: Path, limit: int) -> tuple[str, bool]:
    """Run `argv`, reading at most `limit` bytes of stdout: past that the process is
    killed, so a huge diff is never buffered. Returns (text, truncated)."""
    import subprocess
    proc = subprocess.Popen(argv, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        data = proc.stdout.read(limit + 1)
        cut = len(data) > limit
        if cut:
            proc.kill()
    finally:
        proc.stdout.close()
        proc.wait()
    return data[:limit].decode("utf-8", errors="replace"), cut


def clean_request_paths(wt: Path, files: list[str]) -> list[str]:
    """Normalized, repo-relative request paths; anything empty, absolute, pathspec magic,
    or outside the worktree is refused before the worktree is read."""
    out = []
    for raw in files:
        f = (raw or "").strip()
        # A request path is a git path: forward slashes on every OS (Windows also accepts its own separator).
        norm = posixpath.normpath(f.replace("\\", "/") if portable.IS_WINDOWS else f) if f else f
        bad = (not f or os.path.isabs(f) or Path(f).anchor or f.startswith(":") or "\0" in f
               or norm in (".", "..") or norm.startswith("../")
               or not (wt / f).resolve().is_relative_to(wt))
        if bad:
            raise Usage("scope-path", f"cannot request scope for {raw!r}: give a path inside the task worktree",
                        next_step='office submit --request-scope <repo-relative path> -- "<reason>"')
        out.append(norm)
    if not out:
        raise Usage("scope-path", "name at least one path to add to the scope",
                    next_step='office submit --request-scope <repo-relative path> -- "<reason>"')
    out = list(dict.fromkeys(out))
    if len(out) > 50:
        raise Usage("scope-path", f"{len(out)} paths is too many for one request; ask for a directory or split it",
                    next_step='office submit --request-scope <dir>/ -- "<reason>"')
    return out


def _scope_hunk(wt: Path, files: list[str], base: str = "HEAD", limit: int = 6000) -> str:
    """Everything changed since `base` (committed, staged, unstaged) plus the contents of
    new (untracked) files, read up to `limit` bytes."""
    text, cut = _bounded(["git", "--literal-pathspecs", "diff", base, "--", *files], wt, limit)
    if not cut:
        new = paths.git(wt, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *files)
        names = [x for x in new.split("\0") if x and (wt / x).is_file()]
        over = len(names) > 200  # bound enumeration; the byte limit bounds the contents
        for f in names[:200]:
            more, cut = _bounded(["git", "diff", "--no-index", "--", "/dev/null", f], wt, limit - len(text))
            text += ("\n" if text else "") + more
            if cut or len(text) >= limit:
                cut = True
                break
        cut = cut or over
    if not text.strip():
        return "(no diff for these paths yet; they are unedited or do not exist)"
    return text + "\n... (truncated)" if cut else text


def executor_dispatch(con, run: dict, cwd: Path, flag: str) -> dict:
    """The executor dispatch a command run inside a task worktree acts for (from OFFICE_DISPATCH_ID, else the
    worktree). `flag` names the command in the refusal."""
    dispatch_id = os.environ.get("OFFICE_DISPATCH_ID")
    d = state.get_dispatch(con, dispatch_id) if dispatch_id else None
    if d is None:
        d = _worktree_dispatch(con, run, cwd)
    if d is None or d["role"] != "executor" or not d.get("task_id"):
        raise Refused("not-an-executor", f"{flag} is for an executor inside its task worktree", next_step="office submit")
    return d


def task_worktree(task: dict, d: dict, cwd: Path, retry: str) -> Path:
    """The dispatch's worktree, refused unless `cwd` is inside it. `retry` is the command to run from there."""
    wt = Path(d["worktree"]).resolve()
    ident = paths.repo_identity(cwd)
    if ident is None or ident[0] != wt:
        raise Refused("wrong-worktree", f"run this from the task worktree ({task['id']}), not {cwd}",
                      scope=task["id"], next_step=f"cd {shlex.quote(str(wt))} && {retry}")
    return wt


def check_holder(con, run: dict, task: dict, d: dict, what: str) -> None:
    """Refuse unless `d` still holds `task`: not superseded, lease live, and the task not stopped by the
    orchestrator. `what` names the rejected act ("request", "raise")."""
    if task["current_dispatch_id"] != d["id"]:
        raise Refused("superseded-dispatch", f"{task['id']} now belongs to a newer dispatch; this session's {what} is rejected",
                      scope=task["id"], preserved="your worktree", next_step="stop; the current holder continues the task")
    if dispatch_mod.live_lease(con, run["id"], d["lease_id"]) is None:
        raise Refused("lease-lost", f"{task['id']} lease is no longer held by this session (revoked or taken over)",
                      scope=task["id"], preserved="your worktree", next_step="stop; the orchestrator decides what happens next")
    if task["status"] in ("paused", "blocked", "cancelled") and not self_blocked(task):
        raise Refused("task-paused", f"{task['id']} is {task['status']}: {task.get('pause_reason') or ''}",
                      scope=task["id"], preserved="your worktree", next_step="stop and wait; the orchestrator is resolving it")


def request_scope_change(con, run: dict, *, cwd: Path, files: list[str], reason: str) -> Result:
    """Executor: ask the orchestrator to widen this task's scope. Blocks the
    task and wakes `office wait`/`status` with the files, reason and diff hunk."""
    d = executor_dispatch(con, run, cwd, "--request-scope")
    if not reason.strip():
        raise Usage("scope-reason", "say why the scope must grow",
                    next_step='office submit --request-scope <path> -- "<reason>"')
    reason = reason.strip()[:2000]
    task = state.get_task(con, run["id"], d["task_id"])
    wt = task_worktree(task, d, cwd, "office submit --request-scope " + shlex.quote(files[0] if files else "<path>")
                       + ' -- "<reason>"')
    files = clean_request_paths(wt, files)
    check_holder(con, run, task, d, "request")
    hunk = _scope_hunk(wt, files, d.get("base_commit") or "HEAD")
    # Executor-controlled text reaches a command the orchestrator copies: one quoted argument.
    amend_ids = lane_repair.amend_scope(con, run, task)  # a repair's scope grows by amending a member
    first, target = lane_repair.amend_step(con, run, task)
    amend_cmd = (first + "office amend " + shlex.quote(target) + " --contract -- "
                 + shlex.quote(f'add {", ".join(files)} to {amend_ids} scope: {reason.strip()[:80]}'))
    summary = f"{task['id']} requests scope {', '.join(files)}: {reason.strip()}"
    with db.transaction(con, run["id"]):
        _record_block(con, run, task, d, f"scope requested: {', '.join(files)}: {reason.strip()}",
                      "scope_request", {"files": files, "reason": reason.strip()})
        state.emit(con, run, "task.scope_requested", f"{summary}\n{hunk}\nnext: {amend_cmd}", task_id=task["id"],
                   dispatch_id=d["id"], payload={"files": files, "reason": reason.strip(), "diff": hunk, "next": amend_cmd})
    return Result(lines=[f"{task['id']} scope request recorded for {', '.join(files)}; the orchestrator was woken"],
                  next="stop and wait; the orchestrator amends your contract and you are told to resubmit "
                       f"(it runs: {amend_cmd})")


def _submit(con, run: dict, *, cwd: Path, plan_path: str | None = None, redirect: dict | None = None,
            exempt: str | None = None, reason: str = "", no_change: bool = False) -> Result:
    """`redirect` ({defect, quote, root_cause, requirement, reviewer}) submits a plan
    revision that follows the user's redirect of a plan defect (office.redirect)."""
    dispatch_id = os.environ.get("OFFICE_DISPATCH_ID")
    if os.environ.get("OFFICE_ROLE") == "reviewer":
        raise Refused("reviewer-cannot-submit", "reviewers return their verdict in their reply; they do not submit")
    if redirect is not None:
        from office import redirect as redirect_mod
        d = state.get_dispatch(con, dispatch_id) if dispatch_id else None
        if d is not None and d["role"] != "planner":
            raise Refused("redirect-not-planner", "only the planner submits a defect redirect",
                          next_step="office submit")
        redirect = redirect_mod.validate(con, run, redirect, form=redirect_mod.SUBMIT_FORM)
    if dispatch_id:
        d = state.get_dispatch(con, dispatch_id)
        if d is None or d["run_id"] != run["id"]:
            raise Refused("unknown-dispatch", f"dispatch {dispatch_id} is not part of run {short(run['id'])}")
        if d["role"] == "planner":
            top = paths.repo_identity(cwd)
            base = top[0] if top else Path(d["worktree"])
            return plans.submit_plan(con, run, Path(plan_path) if plan_path else _draft(con, base, run),
                                     submitter=dispatch_id, dispatch_id=dispatch_id, redirect=redirect)
        return submit_revision(con, run, d, cwd, exempt=exempt, reason=reason, no_change=no_change)
    d = None if plan_path else _worktree_dispatch(con, run, cwd)
    if d is not None:
        # A restarted executor session lost OFFICE_DISPATCH_ID; its task
        # worktree still names the dispatch, and the lease check still fences it.
        return submit_revision(con, run, d, cwd, exempt=exempt, reason=reason, no_change=no_change)
    if not plan_path:
        _refuse_lost_executor(con, run, cwd)
    if run.get("planner_mode") == "dedicated" and not plan_path:
        raise Refused("orchestrator-no-submit", "in this run the dedicated planner owns the plan",
                      next_step='use office amend for ordinary changes, or office amend plan --contract -- "<request>"')
    ident = paths.repo_identity(cwd)
    if ident is None and not plan_path:
        raise Usage("no-repository", "run office submit from the repository", next_step="cd into the repository")
    if plan_path:
        path = Path(plan_path)
    else:
        root = planpath.orchestrator_root(run, ident)
        if root is None:
            raise Usage("wrong-repository", f"the run's inline plan belongs to {run['repo_root']}, not {ident[0]}",
                        next_step=f"cd {shlex.quote(run['repo_root'])} && office submit --run {short(run['id'])}")
        path = _draft(con, root, run)
    return plans.submit_plan(con, run, path, submitter="orchestrator", redirect=redirect)


def _refuse_lost_executor(con, run: dict, cwd: Path) -> None:
    """The orchestrator path with no plan to submit while executors are open:
    the caller is most likely an executor that lost its dispatch env."""
    ident = paths.repo_identity(cwd)
    if run.get("planner_mode") != "dedicated" and ident is not None and _draft(con, ident[0], run).exists():
        return
    open_ = discovery.open_executor_dispatches(con, run)
    if open_:
        raise Refused("executor-lost-binding",
                      f"no plan draft to submit, and run {short(run['id'])} has open executor dispatches; if you are "
                      "one of those executors your dispatch env was lost; each executor's recovery command:",
                      # One labelled line per dispatch and nothing chaining
                      # them, so pasting the block cannot submit every task.
                      data={"candidates": [f"{d['task_id']} ({d['id']}): {discovery.recovery_command(run, d)}"
                                           for d in open_]},
                      next_step="run only your own task's line above")


def _worktree_dispatch(con, run: dict, cwd: Path) -> dict | None:
    """The current executor dispatch whose task worktree is `cwd`, if any."""
    ident = paths.repo_identity(cwd)
    if ident is None:
        return None
    for t in state.tasks(con, run["id"]):
        d = state.get_dispatch(con, t["current_dispatch_id"]) if t.get("current_dispatch_id") else None
        if d and d["role"] == "executor" and d.get("worktree") and Path(d["worktree"]).resolve() == ident[0]:
            return d
    return None


def _dependency_bases(con, run: dict, task: dict, commit: str) -> list[str]:
    """Commits of the task's dependencies' newest revisions (accepted, else
    current) that `commit` already contains: a stacked task that merged its
    parent's later revision builds on it, not on the revision it started from."""
    out = []
    for dep in task["depends"]:
        dt = state.get_task(con, run["id"], dep) or {}
        rev_id = dt.get("accepted_revision_id") or dt.get("current_revision_id")
        row = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (rev_id,)).fetchone() if rev_id else None
        if row and gates._is_ancestor(run, row["commit_sha"], commit):
            out.append(row["commit_sha"])
    return out


def inherited_base(con, run: dict, task: dict, d: dict, head: str, dep_commits: list[str] | None = None) -> str | None:
    """M: the commit holding everything this task inherited, or None when it cannot be composed.

    M merges the dispatch's recorded base with every other task's accepted revision that `head`
    contains, declared dependency or not, and the newest revision of each declared dependency
    (_dependency_bases). What differs between M and HEAD is the task's own work, whatever its
    parents edited in common (#490). `dep_commits` is _dependency_bases when the caller has it."""
    from office import integration
    if dep_commits is None:
        dep_commits = _dependency_bases(con, run, task, head)
    heads = [("base", d["base_commit"]), *(("dependency", c) for c in dep_commits)]
    for other in state.tasks(con, run["id"]):
        if other["id"] == task["id"] or other["id"] in task["depends"] or not other.get("accepted_revision_id"):
            continue
        row = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (other["accepted_revision_id"],)).fetchone()
        if row and gates._is_ancestor(run, row["commit_sha"], head):
            heads.append((other["id"], row["commit_sha"]))
    try:
        return integration.combine(run, heads)
    except (integration.CombineConflict, paths.GitError):
        return None


def attribution(con, run: dict, task: dict, d: dict, head: str) -> tuple[str, list[str]]:
    """(base, dep_bases) the task's own files are measured against: M and no dependency bases, or,
    when M cannot be composed, the recorded base narrowed by every dependency base it contains."""
    dep_commits = _dependency_bases(con, run, task, head)
    merged = inherited_base(con, run, task, d, head, dep_commits)
    if merged:
        return merged, []
    base = d["base_commit"]
    return base, [b for b in dep_commits if b != base]


def capture_tree(worktree: Path, scratch: Path, leave_out: list[str] | None = None,
                 restore: list[str] | None = None) -> tuple[str, str]:
    """(tree_sha, head_sha) of the worktree including uncommitted edits,
    without touching the worker's own index. `leave_out` names untracked
    paths that are not part of the revision; `restore` names tracked paths
    whose uncommitted edits are not part of it (they keep their HEAD content)."""
    scratch.mkdir(parents=True, exist_ok=True)
    fd, index = tempfile.mkstemp(prefix="index.", dir=str(scratch))
    os.close(fd)
    os.unlink(index)
    env = dict(os.environ, GIT_INDEX_FILE=index)
    try:
        head = paths.git(worktree, "rev-parse", "HEAD")
        paths.git(worktree, "read-tree", "HEAD", env=env)
        paths.git(worktree, "add", "-A", env=env)
        if leave_out:
            # A tracked path deleted in the worktree is already gone from this index after `add -A`.
            paths.git(worktree, "rm", "-q", "--cached", "--ignore-unmatch", "--", *leave_out, env=env)
        if restore:
            paths.git(worktree, "reset", "-q", "HEAD", "--", *restore, env=env)
        tree = paths.git(worktree, "write-tree", env=env)
    finally:
        try:
            os.unlink(index)
        except OSError:
            pass
    return tree, head


def matches_revision(worktree: Path, commit: str, scratch: Path) -> bool:
    """True when every file in `commit` is unchanged in the worktree. Files the
    check itself creates (caches, build output) do not count as a change."""
    scratch.mkdir(parents=True, exist_ok=True)
    fd, index = tempfile.mkstemp(prefix="verify.", dir=str(scratch))
    os.close(fd)
    os.unlink(index)
    env = dict(os.environ, GIT_INDEX_FILE=index)
    try:
        paths.git(worktree, "read-tree", commit, env=env)
        paths.git(worktree, "update-index", "-q", "--refresh", env=env, check=False)
        import subprocess
        proc = subprocess.run(["git", "-C", str(worktree), "diff-files", "--name-only", "-z", "--ignore-submodules"],
                              env=env, capture_output=True, text=True, encoding="utf-8")
        if proc.returncode:
            return False
        # Harness config edits were left out of the revision at submit (it carries
        # HEAD's content there), so they are not a change to what was submitted.
        return all(_harness_path(f) and paths.git(worktree, "rev-parse", "--verify", "-q", f"{commit}:{f}", check=False)
                   == paths.git(worktree, "rev-parse", "--verify", "-q", f"HEAD:{f}", check=False)
                   for f in proc.stdout.split("\0") if f)
    finally:
        try:
            os.unlink(index)
        except OSError:
            pass


def restore_tracked_paths(worktree: Path, commit: str, scratch: Path) -> list[str]:
    """Restore tracked worktree changes from `commit`, preserving untracked output."""
    import subprocess
    scratch.mkdir(parents=True, exist_ok=True)
    fd, index = tempfile.mkstemp(prefix="restore.", dir=str(scratch))
    os.close(fd)
    os.unlink(index)
    env = dict(os.environ, GIT_INDEX_FILE=index)
    try:
        paths.git(worktree, "read-tree", commit, env=env)
        paths.git(worktree, "update-index", "-q", "--refresh", env=env, check=False)
        changed = subprocess.run(
            ["git", "-C", str(worktree), "diff-files", "--name-only", "-z", "--ignore-submodules"],
            env=env, capture_output=True, check=True).stdout.split(b"\0")
        tracked = sorted(os.fsdecode(path) for path in changed if path)
        if tracked:
            # The temporary index contains only paths from the submitted revision.
            # checkout-index therefore restores tracked content and leaves all
            # untracked and ignored serve output in place.
            paths.git(worktree, "checkout-index", "--force", "--all", env=env)
        return tracked
    finally:
        try:
            os.unlink(index)
        except OSError:
            pass


def worktree_equals_commit(worktree: Path, commit: str) -> bool:
    """Read-only: every file in `commit` is unchanged and every untracked,
    non-ignored file in the worktree is identical in `commit`. Writes no git
    objects and nothing inside the repository or run state."""
    import subprocess
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        if subprocess.run(["git", "-C", str(worktree), "read-tree", commit], env=env, capture_output=True).returncode:
            return False
        subprocess.run(["git", "-C", str(worktree), "update-index", "-q", "--refresh"], env=env, capture_output=True)
        if subprocess.run(["git", "-C", str(worktree), "diff-files", "--quiet", "--ignore-submodules"], env=env,
                          capture_output=True).returncode:
            return False
        others = subprocess.run(["git", "-C", str(worktree), "ls-files", "--others", "--exclude-standard", "-z"],
                                env=env, capture_output=True, text=True, encoding="utf-8").stdout.split("\0")
    for rel in [o for o in others if o]:
        in_commit = paths.git(worktree, "ls-tree", commit, "--", rel, check=False).split()
        if len(in_commit) < 3 or in_commit[2] != paths.git(worktree, "hash-object", "--", rel, check=False):
            return False
    return True


# Directories where harnesses keep their own config and hook output. Edits to
# tracked files here are the harness's, not the task's, unless the task owns them.
_HARNESS_DIRS = {".claude", ".codex", ".agents", ".office"}


def _harness_path(rel: str) -> bool:
    return bool(_HARNESS_DIRS.intersection(rel.split("/")[:-1]))


def untracked_outside(worktree: Path, scope) -> list[str]:
    """New, non-ignored files outside the task's scope. They are not the task's
    work and stay out of the revision. Tracked edits outside the scope are a
    different case and are still refused (see `harness_edits_outside`)."""
    from office import planfile
    others = paths.git(worktree, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return sorted(f for f in others if f and not planfile.path_in_scope(f, scope))


def harness_edits_outside(worktree: Path, scope) -> list[str]:
    """Tracked files under harness config paths that are edited (or deleted) in
    the worktree, outside the task's scope. They keep their HEAD content in the
    revision. Tracked edits to any other path outside the scope are not listed."""
    from office import planfile
    changed = paths.git(worktree, "diff", "--name-only", "-z", "HEAD").split("\0")
    return sorted(f for f in changed if f and _harness_path(f) and not planfile.path_in_scope(f, scope))


def make_commit(worktree: Path, tree: str, head: str, message: str) -> str:
    existing = paths.git(worktree, "rev-parse", "HEAD^{tree}")
    if existing == tree:
        return head
    env = dict(os.environ, **paths.commit_identity_env(worktree))
    return paths.git(worktree, "commit-tree", tree, "-p", head, "-m", message, env=env)


def submit_revision(con, run: dict, d: dict, cwd: Path, *, exempt: str | None = None, reason: str = "",
                    no_change: bool = False) -> Result:
    task = state.get_task(con, run["id"], d["task_id"])
    if task["current_dispatch_id"] != d["id"]:
        raise Refused("superseded-dispatch", f"{task['id']} now belongs to a newer dispatch; this session's submit is rejected",
                      scope=task["id"], preserved="your worktree", next_step="stop; the current holder continues the task")
    ident = paths.repo_identity(cwd)
    wt = Path(d["worktree"]).resolve()
    if ident is None or ident[0] != wt:
        raise Refused("wrong-worktree", f"submit from the task worktree ({task['id']}), not {cwd}",
                      scope=task["id"], next_step=f"cd {shlex.quote(str(wt))} && office submit")
    seen_block = block_id(con, d["id"]) if self_blocked(task) else None  # the block this submit may resolve
    left_out = untracked_outside(wt, task["scope"])
    # Executor artifacts are evidence, never revision content, whatever the scope covers (#1544).
    left_out += [f for f in _artifact_leave_out(wt) if f not in left_out]
    ledger = _executor_ledger(wt)
    if ledger and briefs.LEDGER_FILE not in left_out and paths.git(
            wt, "ls-files", "--others", "--cached", "--exclude-standard", "--", briefs.LEDGER_FILE).strip():
        left_out.append(briefs.LEDGER_FILE)  # never part of a revision, whatever the scope covers or staged
    restored = harness_edits_outside(wt, task["scope"])
    tree, head = capture_tree(wt, paths.run_dir(run["id"]) / "tmp", left_out, restored)
    applied = d["applied_plan_version"] or 0
    op_id = sha256_obj({"task": task["id"], "lease": d["lease_id"], "tree": tree, "applied": applied})
    existing = con.execute("SELECT * FROM revisions WHERE operation_id=?", (op_id,)).fetchone()
    if existing:
        # A replay of a submission whose response was lost: same receipt,
        # regardless of what has happened to the lease or task since.
        with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
            cur = state.get_task(con, run["id"], task["id"])
            # A worker that reverted the refused file resubmits the tree already captured:
            # that clears its own block (and lets a finished review accept the task).
            if cur["current_dispatch_id"] == d["id"] and self_blocked(cur) \
                    and dispatch_mod.live_lease(con, run["id"], d["lease_id"]) is not None:
                if unblock_self(con, run, cur) == "submitted":
                    gates.evaluate_acceptance(con, run, task["id"])
        return _duplicate(con, run, dict(existing))
    if dispatch_mod.live_lease(con, run["id"], d["lease_id"]) is None:
        raise Refused("lease-lost", f"{task['id']} lease is no longer held by this session (revoked or taken over)",
                      scope=task["id"], preserved="your worktree", next_step="stop; the orchestrator decides what happens next")
    if task["status"] in ("paused", "blocked", "cancelled") and not self_blocked(task):
        raise Refused("task-paused", f"{task['id']} is {task['status']}: {task.get('pause_reason') or ''}",
                      scope=task["id"], preserved="your worktree", next_step="stop and wait; the orchestrator is resolving it")
    # A duplicate submission is returned above before this check. For a new revision,
    # use the same ledger gate as preflight against committed and pending work.
    from office import preflight
    base, dep_bases = attribution(con, run, task, d, head)  # `commit` below is HEAD plus the worktree: same ancestry
    reason = _one_line_reason(reason)
    _check_no_change(task, wt, tree, base, no_change, reason)
    tier = briefs.run_self_review_tier(run)
    # #938 retires the inline review tier, not the trivial/mechanical exemption: a low-risk run still qualifies by
    # the gear and blast radius that used to make it inline (#309).
    exempt_tier = briefs.self_review_tier(run.get("gear"), run.get("risk_json"))
    enforced = contract.of(run) != contract.LEGACY  # runs pinned to v3.1 keep ledger-less submissions (#421)
    has_ledger = _read_untracked_text(wt, briefs.LEDGER_FILE, briefs.LEDGER_MAX_CHARS) is not None
    if exempt and not has_ledger and enforced and task["scope"] and any(preflight._in_scope_changes(
            wt, task, preflight.review_changes(con, task, wt, base, head, dep_bases))):
        _check_exemption(task, exempt, reason, exempt_tier)  # empty, read-only and v3.1 work needs no exemption
    ledger_stop, ledger_fix, signaled = preflight.ledger_gate(
        con, run, task, d, wt, base, head, dep_bases, stop=[], fix=[], submission=True,
        require=enforced and not (exempt and not has_ledger))
    if ledger_stop or ledger_fix:
        details = "; ".join(ledger_stop + ledger_fix)
        category = "self-review-ledger-signaled" if signaled else "self-review-ledger"
        if enforced and not ledger_stop and not has_ledger:
            category = "self-review-missing"  # the worker writes the ledger itself: no orchestrator signal
        next_step = "run office preflight, apply its repairs, then office submit" if not ledger_stop else \
            "run office preflight, report the stop for the orchestrator, and stop"
        if enforced and not ledger_stop and not has_ledger:
            next_step = (f"write {briefs.LEDGER_FILE} (format in your brief's LEDGER lines) after your last commit with "
                         f"COMMIT {head}, then office submit"
                         + ('; a trivial or mechanical change may instead run: office submit --self-review-exempt '
                            'trivial|mechanical -- "<reason>"' if exempt_tier == "inline" else ""))
        raise Refused(category, f"{task['id']} self-review ledger refused submission: {details}",
                      scope=task["id"], preserved="your worktree (nothing was submitted)", next_step=next_step)
    from office import self_review_proof
    proof = self_review_proof.gate(con, run, task, wt, base, head,
                                   preflight.review_changes(con, task, wt, base, head, dep_bases), execute=False)
    if not proof["ok"]:
        raise Refused("self-review-proof", f"{task['id']}: {proof['reason']}",
                      scope=task["id"], preserved="your worktree (nothing was submitted)",
                      next_step="run office preflight (it runs the revert-and-fail proof), then office submit")
    receipt = _self_review_receipt(wt, task, run, head, tree, exempt_tier if exempt and not has_ledger else tier,
                                   enforced, exempt, reason,
                                   preflight.review_changes(con, task, wt, base, head, dep_bases), preflight)
    if no_change:
        receipt = {**(receipt or {"kind": "exempt", "type": "empty", "tree": tree, "tier": tier}), "no_change": reason}
    commit = make_commit(wt, tree, head, f"office: {task['id']} submission\n\nrun {run['id'][:8]} task {task['id']}\n\n"
                         f"{paths.office_trailer(run['id'])}")
    from office import planfile, prs
    touched = paths.diff_names(wt, "--no-renames", base, commit)
    for b in dep_bases:
        # A file counts only if it differs from every base the task builds on,
        # so a dependency's own later files are not this task's changes.
        also = set(paths.diff_names(wt, "--no-renames", b, commit))
        touched = [f for f in touched if f in also]
    if len(dep_bases) == 1 and gates._is_ancestor(run, base, dep_bases[0]):
        base = dep_bases[0]  # reviewers diff against the dependency revision it now contains
    # No scope entry can name a file whose name is not UTF-8, and neither the database nor a reviewer can take it.
    outside = [f"{shown} (its name is not UTF-8)" if (shown := paths.undecodable(f)) else f for f in touched
               if paths.undecodable(f) or not planfile.path_in_scope(f, task["scope"])]
    if outside:
        with db.transaction(con, run["id"]):
            # A deterministic refusal: relaunching the same brief would repeat it.
            msg = f"{task['id']} changed files outside its scope: {', '.join(outside[:6])}"
            # Recorded now, not at worker exit or idle stall: a live worker sits in its pane after a refusal.
            # First, so a revoke or takeover since the checks above refuses before anything is written.
            _record_block(con, run, task, d, f"submit refused: {msg}", "submit_refused", {"files": outside[:20]})
            state.emit(con, run, "submit.refused", msg,
                       audience="runtime", task_id=task["id"], dispatch_id=d["id"], payload={"code": "outside-scope"})
            first, target = lane_repair.amend_step(con, run, task)
            amend = f"{first}office amend {target} --contract"
            state.emit(con, run, "task.blocked", f"{task['id']} submit refused ({msg}); amend the scope "
                       f"({amend} -- ...) or tell the worker to revert; work is preserved "
                       "in its worktree", task_id=task["id"], dispatch_id=d["id"])
            state.signal_orchestrator(con, run, source="submit refused", task_id=task["id"], dispatch_id=d["id"],
                                      reason=f"outside-scope: {msg}", next_step=f'{amend} -- '
                                      f'"<add the file to SCOPE>", or office prompt {d["id"]} -- "revert <file>"')
        raise Refused("outside-scope", f"{task['id']} changed files outside its scope: {', '.join(outside[:6])}",
                      scope=task["id"], preserved="your worktree (nothing was submitted)",
                      next_step='revert those files, or run office submit --request-scope <path> -- "<reason>" '
                                "and wait (the orchestrator amends the scope)")
    pending = con.execute("SELECT id, target_version FROM deliveries WHERE run_id=? AND task_id=? AND status IN "
                          "('queued','delivered') ORDER BY target_version DESC LIMIT 1", (run["id"], task["id"])).fetchone()
    evidence = None if task["scope"] else _read_evidence(wt)
    if evidence and evidence[2] in _ingested_digests(con, run, task["id"]):
        with db.transaction(con, run["id"]):
            state.emit(con, run, "submit.refused", f"{task['id']} {briefs.EVIDENCE_FILE} repeats evidence already submitted",
                       audience="runtime", task_id=task["id"], dispatch_id=d["id"], payload={"code": "stale-evidence"})
        raise _stale_evidence(task)
    artifacts, skipped_artifacts = _read_artifacts(wt)
    res = Result()
    with _evidence_commit(ledger) as staged, db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        again = con.execute("SELECT * FROM revisions WHERE operation_id=?", (op_id,)).fetchone()
        if again:
            return _duplicate(con, run, dict(again))
        if dispatch_mod.live_lease(con, run["id"], d["lease_id"]) is None:
            raise Refused("lease-lost", f"{task['id']} lease was revoked during submit", scope=task["id"])
        now_task = state.get_task(con, run["id"], task["id"])
        if now_task["current_dispatch_id"] != d["id"]:
            raise Refused("superseded-dispatch", f"{task['id']} now belongs to a newer dispatch", scope=task["id"])
        if now_task["status"] in ("paused", "blocked", "cancelled") and \
                not (self_blocked(now_task) and block_id(con, d["id"]) == seen_block):
            # Recorded after this submit looked: keep it; only the block this submit resolves may clear.
            raise Refused("task-paused", f"{task['id']} is {now_task['status']}: {now_task.get('pause_reason') or ''}",
                          scope=task["id"], preserved="your worktree", next_step="stop and wait; the orchestrator is resolving it")
        if evidence and evidence[2] in _ingested_digests(con, run, task["id"]):
            raise _stale_evidence(task)  # a concurrent submit ingested the same file first
        if contract.has_lane_repair(run) and dispatch_mod.is_inline(d):
            # #1719: the orchestrator is this revision's producer, so it can never review the lane. The dispatch's
            # own session id is only the one Office assigned before a launch that never happened.
            own = next((s for h, s in discovery.fast_session_keys() if h != "herdr"), None)
            state.emit(con, run, "submit.inline", f"{task['id']} submitted inline by the orchestrator",
                       audience="runtime", task_id=task["id"], dispatch_id=d["id"], payload={"session": own})
        seq = con.execute("SELECT COUNT(*) FROM revisions WHERE run_id=?", (run["id"],)).fetchone()[0] + 1
        # revisions.id is a GLOBAL primary key shared by every run in runs.db; a bare
        # per-run "R{seq}" collides with the first revision of any earlier run.
        rev_id = f"R{seq}-{run['id'][:8]}"
        prev = task.get("current_revision_id")
        prev_row = con.execute("SELECT * FROM revisions WHERE id=?", (prev,)).fetchone() if prev else None
        changed = paths.diff_names(wt, prev_row["commit_sha"] if prev_row else base, commit)
        status = "amendment_pending" if pending else "current"
        env_fp = sha256_obj({"office": run["office_version"], "policy": run["config_hash"]})
        con.execute("INSERT INTO revisions(id, run_id, task_id, seq, dispatch_id, lease_id, fencing, commit_sha, tree_sha, "
                    "base_commit, requirements_version, plan_version, applied_version, env_fingerprint, operation_id, status, "
                    "supersedes, changed_json, created_at, self_review_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rev_id, run["id"], task["id"], seq, d["id"], d["lease_id"],
                     (dispatch_mod.live_lease(con, run["id"], d["lease_id"]) or {}).get("fencing"), commit, tree,
                     base, run["requirements_version"], run["plan_version"], applied, env_fp, op_id, status,
                     prev, dumps(changed), now_iso(), dumps(receipt) if receipt else None))
        paths.git(wt, "update-ref", f"refs/office/{run['id'][:8]}/{task['id']}/{rev_id}", commit)
        if base != d["base_commit"]:
            paths.git(wt, "update-ref", f"refs/office/{run['id'][:8]}/{task['id']}/{rev_id}.base", base)  # M is no one's ancestor
        if evidence:
            dest = _stage_evidence(run, d, rev_id, evidence, staged)
            # The digest is the duplicate guard for every later submit of this task.
            state.record_evidence(con, run["id"], EVIDENCE_KIND, dest, task_id=task["id"], revision_id=rev_id,
                                  digest=evidence[2])
        if artifacts:
            _stage_artifacts(con, run, task["id"], rev_id, artifacts, staged)
        ledger_copy = _stage_self_review(run, d, rev_id, wt, receipt, staged)
        if ledger_copy:
            state.record_evidence(con, run["id"], "self_review_ledger", ledger_copy, task_id=task["id"],
                                  revision_id=rev_id, digest=receipt["sha256"])
        # #937: --no-prs can be amended while this executor is working.
        # Re-read inside the submit transaction so a stale start-of-submit
        # snapshot cannot drop a revision PR sync after a confirmed toggle.
        pr_run = state.get_run(con, run["id"])
        if prs.enabled(pr_run):
            prs.advance_branch(pr_run, d, commit)
            prs.queue(con, pr_run, task["id"], "revision", rev_id)
        dispatch_mod.renew_lease(con, d["lease_id"])
        if status == "amendment_pending":
            state.emit(con, run, "submit.amendment_pending", f"{task['id']} {rev_id} submitted under p{applied}; "
                       "amendment pending", audience=f"dispatch:{d['id']}", task_id=task["id"])
            res.add(f"rev {rev_id} captured | amendment pending: apply it, then office ack; not a failure")
            res.next = ("apply the delivered amendment, office ack <id>, rewrite the self-review ledger after your last "
                        "commit, then office submit")
            return res
        if prev:
            con.execute("UPDATE revisions SET status='superseded' WHERE id=? AND status='current'", (prev,))
            gates.stale_open_gates(con, run, task["id"], rev_id)
        state.update_task(con, run["id"], task["id"], current_revision_id=rev_id, status="submitted",
                           pause_reason=None)
        planned = gates.plan_for_revision(con, run, state.get_task(con, run["id"], task["id"]), rev_id, changed, d)
        state.emit(con, run, "submit", f"{task['id']} submitted {rev_id}", audience="runtime", task_id=task["id"],
                   payload={"self_review": receipt} if receipt else None)
    if artifacts:
        _prune_empty_dirs(wt / briefs.ARTIFACTS_DIR)
    jobs.kick(con, run["id"])
    parts = [f"rev {rev_id} captured"] + ([f"supersedes {prev}"] if prev else []) + planned["summary"]
    res.add(" | ".join(parts))
    if receipt:
        res.add(describe_receipt(receipt))
    if no_change:
        res.add("no change acknowledged: independent review decides acceptance, and dependents wait for it")
    if artifacts:
        res.add(f"{len(artifacts)} executor artifact(s) recorded for the lane reviewers (office inspect evidence {rev_id})")
    if skipped_artifacts:
        shown = ", ".join(skipped_artifacts[:4]) + (f" (+{len(skipped_artifacts) - 4} more)" if len(skipped_artifacts) > 4 else "")
        res.add(f"warning: {briefs.ARTIFACTS_DIR} files not recorded: {shown}")
    left_out = [f for f in left_out if f not in (briefs.EVIDENCE_FILE, briefs.LEDGER_FILE) and not _is_artifact_path(f)]
    for label, names in (("untracked files outside", left_out), ("harness config edits outside", restored)):
        if names:
            shown = ", ".join(names[:4]) + (f" (+{len(names) - 4} more)" if len(names) > 4 else "")
            res.add(f"warning: left out of {rev_id} ({label} {task['id']} scope): {shown}")
    res.next = "you may stop; results will be delivered"
    res.data = {"revision": rev_id, "commit": commit, "gates": planned["gates"]}
    return res


def _one_line_reason(reason: str) -> str:
    from office import preflight
    return preflight._one_line(reason or "", 200)  # it reaches the reviewer's brief: one printable line


def _check_no_change(task: dict, wt: Path, tree: str, base: str, no_change: bool, reason: str) -> None:
    """#1138: a task with accept criteria that submits its own base tree has not done the work. It makes the change
    or raises, or acknowledges with `--no-change -- "<why>"`. Read-only and external tasks (no scope) are exempt."""
    if not task["scope"]:
        return
    empty = paths.git(wt, "rev-parse", f"{base}^{{tree}}").strip() == tree
    why = next_step = None
    if no_change and not empty:
        why = "--no-change was given but the submitted tree differs from the task base"
        next_step = "run office submit without --no-change"
    elif no_change and not reason:
        why = '--no-change needs a reason: office submit --no-change -- "<why the accept criteria already hold>"'
        next_step = 'office submit --no-change -- "<why>"'
    elif empty and not no_change and task.get("accept"):
        why = ("the submitted tree equals the task base but the task has accept criteria; make the change, or run "
               "office raise if they already hold, or acknowledge with: "
               'office submit --no-change -- "<why the accept criteria already hold>"')
        next_step = 'make the change, office raise, or office submit --no-change -- "<why>"'
    if why:
        raise Refused("no-change-submit", f"{task['id']} submission refused: {why}", scope=task["id"],
                      preserved="your worktree (nothing was submitted)", next_step=next_step)


EXEMPT_TYPES = ("trivial", "mechanical")  # declared by the executor; `empty` and `read-only` are derived


def describe_receipt(r: dict) -> str:
    """One line for a revision's self-review receipt, for submit output and review briefs."""
    if r.get("kind") == "exempt":
        why = f": {r['reason']}" if r.get("reason") else ""
        return f"self-review exempt ({r['type']}{why}); independent review still applies"
    return (f"self-review receipt: ledger {r['sha256'][:12]} bound to tree {r['tree'][:12]} "
            f"(tier {r['tier']}, round {r['round']}, {r['findings']} findings)")


def _check_exemption(task: dict, exempt: str, reason: str, tier: str) -> None:
    """A declared exemption is for trivial or mechanical work on a low-risk task only (the inline tier, #309)."""
    why = None
    if exempt not in EXEMPT_TYPES:
        why = f"--self-review-exempt takes {' or '.join(EXEMPT_TYPES)} (empty and read-only work is exempt on its own)"
    elif not reason.strip():
        why = 'an exemption needs a reason: office submit --self-review-exempt ' + exempt + ' -- "<reason>"'
    elif tier != "inline":
        why = (f"the {tier} self-review tier (set from this run's gear and blast radius) allows no exemption: "
               f"write {briefs.LEDGER_FILE}")
    if why:
        raise Refused("self-review-exemption", f"{task['id']} self-review exemption refused: {why}",
                      scope=task["id"], preserved="your worktree (nothing was submitted)",
                      next_step=f"write {briefs.LEDGER_FILE} after your last commit, then office submit")


def _self_review_receipt(wt: Path, task: dict, run: dict, head: str, tree: str, tier: str, enforced: bool,
                         exempt: str | None, reason: str, changed: list[str], preflight) -> dict | None:
    """What a revision records about its producer self-review (#421): the ledger's digest bound to the
    submitted tree, or a typed exemption. None only for an unenforced run that submitted no ledger.
    Never an approval: it does not touch the independent review that applies."""
    committed, pending = preflight._in_scope_changes(wt, task, changed)
    substantive = bool(committed or pending)
    text = _read_untracked_text(wt, briefs.LEDGER_FILE, briefs.LEDGER_MAX_CHARS)
    if text is not None:
        if enforced and pending:  # in-scope work newer than the HEAD the ledger names
            raise Refused("self-review-stale", f"{task['id']} has uncommitted work the self-review ledger does not "
                          f"cover: it names HEAD {head[:12]}, but the submitted tree differs from HEAD's",
                          scope=task["id"], preserved="your worktree (nothing was submitted)",
                          next_step=f"commit the work, review what changed, rewrite {briefs.LEDGER_FILE} with the new "
                                    "HEAD as COMMIT, then office submit")
        led = preflight.parse_ledger(text)[0]
        return {"kind": "ledger", "commit": head, "tree": tree, "tier": tier, "round": led["round"],
                "lenses": sorted(led["lenses"]), "findings": len(led["findings"]), "substantive": substantive,
                "sha256": sha256_bytes(text.encode("utf-8"))}
    if not enforced:
        return None
    if not task["scope"]:
        return {"kind": "exempt", "type": "read-only", "tree": tree, "tier": tier}
    if not substantive:
        return {"kind": "exempt", "type": "empty", "tree": tree, "tier": tier}
    return {"kind": "exempt", "type": exempt, "reason": reason.strip(), "tree": tree, "tier": tier}


def _stage_self_review(run: dict, d: dict, rev_id: str, wt: Path, receipt: dict | None,
                       staged: list) -> Path | None:
    """Archive the exact self-review ledger bound to this revision, privately (#576)."""
    if not receipt or receipt.get("kind") != "ledger":
        return None
    raw = _read_untracked_text(wt, briefs.LEDGER_FILE, briefs.LEDGER_MAX_CHARS)
    if raw is None or sha256_bytes(raw.encode("utf-8")) != receipt["sha256"]:
        raise Refused("self-review-stale", "self-review ledger changed before recording this revision")
    source = wt / briefs.LEDGER_FILE
    dest = briefs.self_review_path(run, d["id"], rev_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | portable.O_NOFOLLOW | portable.O_BINARY
    try:
        fd = os.open(dest, flags, 0o600)
    except FileExistsError as exc:
        raise Refused("self-review-collision",
                      "self-review evidence already exists; cannot overwrite another revision") from exc
    except OSError as exc:
        raise Refused("self-review-archive-unavailable", "cannot securely archive self-review evidence") from exc
    staged.append((source, dest))
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(raw)
    return dest


def _executor_ledger(wt: Path) -> Path | None:
    """The executor's self-review ledger when it is a file (or link) that HEAD does not track."""
    path = wt / briefs.LEDGER_FILE
    if (path.is_file() or path.is_symlink()) and not paths.git(wt, "ls-tree", "HEAD", "--", briefs.LEDGER_FILE).strip():
        return path
    return None


@contextmanager
def _evidence_commit(ledger: Path | None = None):
    """Yields a list that `_stage_evidence` fills. The worktree file (and the executor's
    self-review `ledger`) is consumed only after the surrounding transaction commits;
    on any failure the staged copy is discarded and the worktree files are kept."""
    staged: list[tuple[Path, Path]] = []
    try:
        yield staged
    except BaseException:
        for _, dest in staged:
            dest.unlink(missing_ok=True)
        raise
    for src, _ in staged:
        src.unlink(missing_ok=True)  # consumed: the next submission must write its own
    if ledger:
        try:
            ledger.unlink(missing_ok=True)
        except OSError:
            pass  # the revision is recorded; a ledger that cannot be removed is overwritten by the next one


EVIDENCE_KIND = "executor_evidence"
ARTIFACT_KIND = "executor_artifact"


def _prune_empty_dirs(root: Path) -> None:
    """Remove the consumed artifacts directory's now-empty folders; anything left in it stays."""
    if root.is_symlink() or not root.is_dir():
        return
    for sub in sorted((p for p in root.rglob("*") if p.is_dir() and not p.is_symlink()), key=lambda p: len(p.parts), reverse=True):
        try:
            sub.rmdir()
        except OSError:
            pass
    try:
        root.rmdir()
    except OSError:
        pass


def _is_artifact_path(rel: str) -> bool:
    return rel == briefs.ARTIFACTS_DIR or rel.startswith(briefs.ARTIFACTS_DIR + "/")


def _artifact_leave_out(wt: Path) -> list[str]:
    """Every path under the artifacts directory (or the directory itself when it is a link) that the captured
    index could hold: untracked non-ignored files, which `git add -A` picks up when the scope covers the worktree
    root, and files the executor staged or committed there. None of them is ever part of a revision."""
    listed = paths.git(wt, "ls-files", "--others", "--cached", "--exclude-standard", "-z", "--",
                       briefs.ARTIFACTS_DIR).split("\0")
    return sorted({f for f in listed if f and _is_artifact_path(f)})


def _read_artifacts(wt: Path) -> tuple[list[tuple[Path, str, bytes, str]], list[str]]:
    """(kept, skipped) executor artifacts. kept holds (source, relative path, bytes, sha256) of each untracked
    regular, singly linked file under the artifacts directory, ignored ones included, within the count and size
    caps. A link (the directory itself, a file, or a hard link) could expose a credential file: skipped, as is a
    tracked file, which is repo content."""
    root = wt / briefs.ARTIFACTS_DIR
    if root.is_symlink():
        return [], [f"{briefs.ARTIFACTS_DIR} (a link, not a directory)"]
    if not root.is_dir():
        return [], []
    names = sorted(f for f in paths.git(wt, "ls-files", "--others", "-z", "--", briefs.ARTIFACTS_DIR).split("\0")
                   if f.startswith(briefs.ARTIFACTS_DIR + "/"))
    kept, skipped = [], []
    cap_mb = briefs.ARTIFACTS_MAX_BYTES // (1024 * 1024)
    for rel in names:
        if len(kept) >= briefs.ARTIFACTS_MAX_FILES:
            skipped.append(f"{rel} (over {briefs.ARTIFACTS_MAX_FILES} files)")
            continue
        try:
            fd = os.open(wt / rel, os.O_RDONLY | portable.O_NOFOLLOW | portable.O_NONBLOCK | portable.O_BINARY)
            with os.fdopen(fd, "rb") as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                    skipped.append(f"{rel} (not a regular, singly linked file)")
                    continue
                data = fh.read(briefs.ARTIFACTS_MAX_BYTES + 1)
        except (OSError, ValueError):
            skipped.append(f"{rel} (a link or unreadable)")
            continue
        if len(data) > briefs.ARTIFACTS_MAX_BYTES:
            skipped.append(f"{rel} (over {cap_mb} MB)")
            continue
        kept.append((wt / rel, rel, data, sha256_bytes(data)))
    return kept, skipped


def _stage_artifacts(con, run: dict, task_id: str, rev_id: str, artifacts: list, staged: list) -> list[Path]:
    """Copy each artifact where the lane reviewers read it and record it on the revision. A flat, task-prefixed
    name keeps it apart from Office's own capture names in a visual reviewer's image list."""
    dest_dir = briefs.artifacts_path(run, task_id, rev_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for src, rel, data, digest in artifacts:
        flat = rel[len(briefs.ARTIFACTS_DIR) + 1:].replace("/", "--")
        dest = dest_dir / f"{task_id}-executor-{flat}"
        n = 1
        while dest.exists() or dest in out:
            n += 1
            dest = dest_dir / f"{task_id}-executor-{n}-{flat}"
        staged.append((src, dest))  # before the write, so a failed write still discards a partial copy
        dest.write_bytes(data)
        state.record_evidence(con, run["id"], ARTIFACT_KIND, dest, task_id=task_id, revision_id=rev_id,
                              digest=digest, meta={"source": rel})
        out.append(dest)
    return out


def revision_artifacts(con, run_id: str, revision_id: str | None) -> list[Path]:
    """The executor artifacts recorded on a revision that are still on disk, in recorded order."""
    if not revision_id:
        return []
    rows = con.execute("SELECT path FROM evidence WHERE run_id=? AND revision_id=? AND kind=? ORDER BY created_at, path NULLS FIRST",
                       (run_id, revision_id, ARTIFACT_KIND)).fetchall()
    return [Path(r[0]) for r in rows if r[0] and Path(r[0]).is_file() and not Path(r[0]).is_symlink()]


def _read_untracked_text(wt: Path, name: str, limit: int) -> str | None:
    """Text of the file `name` an executor wrote at its worktree root, or None unless it is a regular,
    untracked, singly linked file. A symlink could point at a credential file, a hard link shares its
    inode, and a tracked file is repo content. At most `limit` + 1 characters come back."""
    src = wt / name
    if src.is_symlink() or not src.is_file():
        return None
    if paths.git(wt, "ls-files", "--", name).strip():
        return None
    try:
        fd = os.open(src, os.O_RDONLY | portable.O_NOFOLLOW | portable.O_NONBLOCK | portable.O_BINARY)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            # A hard link to another file (a credential) shares its inode: ordinary files have one link.
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                return None
            raw = fh.read(limit * 4 + 1)
    except (OSError, ValueError):
        return None
    # A file written on Windows ends its lines with CRLF; the text is the same text either way.
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n")[:limit + 1]


def _read_evidence(wt: Path) -> tuple[Path, str, str] | None:
    """A scope-none task's evidence file as (path, reviewer text, sha256 of that text), or None.
    Freshness is not judged here: the launch moves any earlier file out of the
    worktree (dispatch._set_aside_evidence), and submit refuses content already ingested."""
    text = _read_untracked_text(wt, briefs.EVIDENCE_FILE, briefs.EVIDENCE_MAX_CHARS)
    if text is None:
        return None
    if len(text) > briefs.EVIDENCE_MAX_CHARS:
        text = text[:briefs.EVIDENCE_MAX_CHARS] + f"\n[evidence truncated at {briefs.EVIDENCE_MAX_CHARS} characters]\n"
    return wt / briefs.EVIDENCE_FILE, text, sha256_bytes(text.encode("utf-8"))


def _ingested_digests(con, run: dict, task_id: str) -> set[str]:
    """sha256 of every evidence text already ingested for this task, across all its dispatches."""
    digests = {r[0] for r in con.execute("SELECT sha256 FROM evidence WHERE run_id=? AND task_id=? AND kind=?",
                                         (run["id"], task_id, EVIDENCE_KIND)).fetchall() if r[0]}
    # Copies saved before digests were recorded have no evidence row: hash the saved file.
    for rev in con.execute("SELECT id, dispatch_id FROM revisions WHERE run_id=? AND task_id=? AND dispatch_id IS NOT NULL",
                           (run["id"], task_id)).fetchall():
        saved = briefs.evidence_path(run, rev["dispatch_id"], rev["id"])
        try:
            if saved.is_file() and not saved.is_symlink():
                digests.add(sha256_file(saved))
        except OSError:
            pass  # an unreadable old copy cannot be compared; its evidence row, if any, still is
    return digests


def _stale_evidence(task: dict) -> Refused:
    return Refused("stale-evidence", f"{briefs.EVIDENCE_FILE} has the same content as evidence already submitted for "
                   f"{task['id']}; it does not show work done for this submission",
                   scope=task["id"], preserved="your worktree (nothing was submitted)",
                   next_step=f"redo or reconfirm the external action (comment, issue edit), rewrite {briefs.EVIDENCE_FILE} "
                             "with what you found or did now (URLs, text, current state), then office submit")


def _stage_evidence(run: dict, d: dict, rev_id: str, evidence: tuple[Path, str, str], staged: list) -> Path:
    """Copy a scope-none task's evidence where the code reviewer's brief reads it."""
    src, text, _ = evidence
    dest = briefs.evidence_path(run, d["id"], rev_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    staged.append((src, dest))  # before the write, so a failed write still discards a partial copy
    dest.write_bytes(text.encode("utf-8"))
    return dest


def _duplicate(con, run: dict, rev: dict) -> Result:
    pending = con.execute("SELECT kind, status FROM gates WHERE revision_id=? AND status IN ('queued','running')",
                          (rev["id"],)).fetchall()
    note = "verification still running" if pending else f"status {rev['status']}"
    return Result(lines=[f"{rev['id']} already submitted | {note}"], next="no action",
                  data={"revision": rev["id"], "duplicate": True})
