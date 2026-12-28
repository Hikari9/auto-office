"""Integration: verify the actual composed result, not each green worktree.

When every task is accepted the runtime composes the accepted revisions onto
the run base in dependency order and runs the run-level checks on the composed
tree.

v3.1 contract: it also runs an integration review at a real boundary (Q7): a
task built on another's unmerged output, or two tasks that changed the same
file or share a declared interface.

Convergence contract (#337): those boundaries are lanes and shared scopes,
reviewed by office.convergence before integration starts; integration waits
until every scope converged (APPROVED, or waived by landing authority) and
adds no review of its own.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from office import (briefs, contract, db, gates, jobs, lane_repair, paths, planfile, portable, review_parse, state,
                    verification_coverage, worktree_setup)
from office.util import dumps, now_iso, sha256_obj


DETAIL_LIMIT = 400


def blocked_detail(outcome):
    """The integration blocked line: the check summary, shortened in the middle so the trailing next step survives."""
    summary = outcome.get("summary") or ""
    if len(summary) > DETAIL_LIMIT:
        # The next step is the last "; " clause; elide the middle (usually the quoted command) instead.
        cut = summary.rfind("; ")
        tail = summary[cut:] if 0 < cut and len(summary) - cut <= DETAIL_LIMIT // 2 else summary[-(DETAIL_LIMIT // 2):]
        summary = summary[:DETAIL_LIMIT - len(tail) - 3] + "..." + tail
    return f"run checks {outcome['verdict']}: {summary}"


def _topo(tasks: list[dict]) -> list[dict]:
    by_id = {t["id"]: t for t in tasks}
    out, seen = [], set()

    def visit(t):
        if t["id"] in seen:
            return
        seen.add(t["id"])
        for dep in t["depends"]:
            if dep in by_id:
                visit(by_id[dep])
        out.append(t)

    for t in tasks:
        visit(t)
    return out


def accepted_set(con, run: dict) -> list[dict] | None:
    tasks = [t for t in state.tasks(con, run["id"]) if t["status"] != "cancelled"]
    from office import rebase_carry
    if not tasks or any(t["status"] != "accepted" for t in tasks) or rebase_carry.removal_pending(con, run):
        return None
    return _topo(tasks)


def status(con, run: dict) -> dict:
    run = state.get_run(con, run["id"])
    integ = (run.get("landing") or {}).get("integration")
    tasks = accepted_set(con, run)
    if tasks is None:
        from office import rebase_carry
        if stuck := rebase_carry.removal_stuck(con, run):
            return {"required": True, "status": "blocked", "detail": stuck}
        return {"required": True, "status": "waiting", "detail": "tasks not all accepted"}
    if contract.is_convergence(run):
        from office import convergence, raising
        if defects := raising.open_defects(con, run):
            return {"required": True, "status": "converging",
                    "detail": "await disposition of " + ", ".join(f"defect:{r['seq']}" for r in defects)}
        open_scopes = [s for s in convergence.summary(con, run) if s["status"] not in convergence.CONVERGED]
        if open_scopes:
            from office import rebase_carry
            return {"required": True, "status": "converging",
                    "detail": "; ".join(f"{s['id']} {s['status']}" + (f": {s['detail']}" if (s.get("detail") or "")
                                        .startswith((rebase_carry.WAITING, rebase_carry.DIFFERENCE)) else "")
                                        for s in open_scopes[:4])}
    key = _set_key(con, tasks)
    if not integ or integ.get("key") != key:
        return {"required": True, "status": "pending", "detail": "composition queued"}
    return {"required": True, "status": integ.get("status", "pending"), "detail": integ.get("detail", ""),
            "branch": integ.get("branch"), "commit": integ.get("commit")}


def _set_key(con, tasks: list[dict]) -> str:
    return sha256_obj([(t["id"], t["accepted_revision_id"]) for t in tasks])


def final_commit(con, run: dict) -> str | None:
    s = status(con, run)
    return s.get("commit") if s.get("status") == "accepted" else None


def maybe_queue(con, run: dict) -> None:
    """Queue composition once per accepted set. Caller holds tx."""
    tasks = accepted_set(con, run)
    if tasks is None:
        return
    key = _set_key(con, tasks)
    state.enqueue(con, run, "integrate", {"key": key}, dedup_key=f"integrate:{run['id']}:{key}", max_attempts=2)


LOCK_WAIT_SECONDS = 7200.0  # a compose runs the run checks, which can take their whole timeout


@contextlib.contextmanager
def worktree_lock(run: dict, *, wait: float = 0.0):
    """Exclusive ownership of the `_integration` worktree. Held by a compose for
    its whole run and by `office land --rebase` while it queues the next one, so
    no second compose can remove the worktree under a running check. A flock
    dies with its process, so a crashed job never leaves it held."""
    path = paths.worktrees_dir() / run["id"][:8] / "_integration.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a")
    deadline = time.time() + wait
    while True:
        try:
            portable.lock_exclusive(fh, blocking=False)
            break
        except OSError:
            if time.time() >= deadline:
                fh.close()
                raise state.Refused("integration-running", "another integration is composing or running checks in "
                                    "_integration", preserved="the running checks",
                                    next_step="office wait, then retry")
            time.sleep(0.2)
    try:
        yield
    finally:
        portable.unlock(fh)
        fh.close()


def retrigger(con, run: dict) -> bool:
    """Force a fresh integration pass on the current accepted set, bypassing the
    per-set dedup key (used when run-level checks changed but the accepted
    revisions did not). Caller holds the tx."""
    tasks = accepted_set(con, run)
    if tasks is None:
        return False
    key = _set_key(con, tasks)
    state.enqueue(con, run, "integrate", {"key": key},
                  dedup_key=f"integrate:{run['id']}:{key}:recheck:{uuid.uuid4().hex[:8]}", max_attempts=2)
    return True


def branch_holder(repo: Path, branch: str, *, exclude: Path | None = None) -> str | None:
    """The worktree (other than `exclude`) that has `branch` checked out."""
    listing = paths.git(repo, "worktree", "list", "--porcelain", check=False)
    path = None
    for line in listing.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}" and path:
            try:
                same = exclude is not None and Path(path).resolve() == Path(exclude).resolve()
            except OSError:
                same = False
            if not same:
                return path
    return None


def unqueued(con, run: dict) -> bool:
    """The integration check waits, but no job will run it (#1767)."""
    return status(con, run)["status"] == "pending" and not con.execute(
        "SELECT 1 FROM outbox WHERE run_id=? AND kind IN ('integrate','auto_rebase') AND status IN ('queued','claimed') "
        "LIMIT 1", (run["id"],)).fetchone()


def retry_failed(con, run: dict) -> bool:
    """`office resume`: re-run a blocked or unavailable integration (or one
    whose job failed outright or was never queued) on the current accepted set once its cause has
    been fixed outside Office. A conflict needs a plan change, not a retry.
    Caller holds the tx."""
    from office import rebase_carry
    if rebase_carry.unjudged(con, run):  # its job may have failed for good: queue the removed-work check again
        rebase_carry.queue_removal_check(con, run, retry=True)
        return True
    if accepted_set(con, run) is None:
        return False
    if con.execute("SELECT 1 FROM outbox WHERE run_id=? AND kind='integrate' AND status IN ('queued','claimed')",
                   (run["id"],)).fetchone():
        return False
    s = status(con, run)
    if s["status"] not in ("blocked", "unavailable") and not unqueued(con, run):
        return False
    state.emit(con, run, "integration.retry", f"integration {s['status']}; retry queued")
    return retrigger(con, run)


def compose_base(run: dict) -> str:
    """Where integration composes: the run base, or the newer default-branch
    commit `office land --rebase` moved the run onto."""
    return ((run.get("landing") or {}).get("rebase") or {}).get("onto") or run["base_sha"]


def moved_base(con, run: dict) -> str | None:
    """origin/<default branch> when it moved ahead of the compose base by a
    fast-forward, else None. A failed fetch or a diverged branch is None:
    `office land --rebase` names those to the orchestrator."""
    from office import prs
    branch = prs.settings(con, run).get("base_branch") or "main"
    repo = Path(run["repo_root"])
    try:  # runs inside the integrate job, under the worktree lock: never hang it on the network
        fetched = subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin", branch], capture_output=True,
                                 timeout=120)
    except subprocess.TimeoutExpired:
        return None
    if fetched.returncode != 0:
        return None
    new = paths.git(repo, "rev-parse", f"origin/{branch}", check=False)
    old = compose_base(run)
    if not new or new == old:
        return None
    ahead = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", old, new], capture_output=True)
    return new if ahead.returncode == 0 else None


def default_tip(con, run: dict) -> str | None:
    """The default branch's commit as the remote itself names it now, fetched. A local origin/<branch> is never trusted:
    every task worktree shares it and could move it. None when the remote cannot be read."""
    settings = (run.get("landing") or {}).get("prs") or {}  # pinned at the first dispatch
    if settings.get("transient"):
        return None  # GitHub did not answer yet, so the branch's name is a guess
    branch = settings.get("base_branch") or "main"
    repo = str(run["repo_root"])
    try:
        listed = subprocess.run(["git", "-C", repo, "ls-remote", "origin", f"refs/heads/{branch}"], capture_output=True,
                                text=True, timeout=120)
        tip = listed.stdout.split()[0] if listed.returncode == 0 and listed.stdout.strip() else None
        if tip is None or subprocess.run(["git", "-C", repo, "fetch", "-q", "origin", branch], capture_output=True,
                                         timeout=120).returncode != 0:
            return None
    except subprocess.TimeoutExpired:
        return None
    return tip if paths.git(repo, "cat-file", "-t", tip, check=False) == "commit" else None


def merged_default(con, run: dict, base: str, commit: str, tip: str | None) -> dict | None:
    """What a task merged from the default branch into `commit` since `base` (#1751): {base, onto, came, both, own}, or None.

    `onto` is the newest commit of the default branch (whose tip is `tip`) that `commit` holds. A diff from it shows all
    that differs from that branch, so the tasks' work and every conflict resolution stay in it. `came` are the files only
    the merge changed; `own` are identical to that branch although the run's own commits changed them (work that already
    landed there, say), so `review_diff` still shows them from `base`; `both` changed on the default branch and still differ from it here."""
    if not tip:
        return None
    repo = Path(run["repo_root"])
    found = paths.git(repo, "merge-base", "--all", tip, commit, check=False).split()
    if len(found) != 1 or found[0] == base or not paths.is_ancestor(str(repo), base, found[0]):
        return None  # several merge bases: no single commit separates the two, so the whole diff stays
    revisions = con.execute("SELECT commit_sha, base_commit FROM revisions WHERE run_id=?", (run["id"],)).fetchall()
    if any(r[0] != r[1] and paths.is_ancestor(str(repo), r[0], found[0]) for r in revisions):
        return None  # the run's own commits are on the default branch already: a diff from there would hide them

    def files(old: str, new: str) -> set[str]:
        return set(paths.git(repo, "diff", "--name-only", "--no-renames", "-z", old, new).split("\0")) - {""}
    theirs, ours = files(base, found[0]), files(found[0], commit)
    touched = set(paths.git(repo, "log", "--no-merges", "--no-renames", "--name-only", "--format=", "-z", f"{tip}..{commit}")
                  .replace("\n", "\0").split("\0"))
    return {"base": base, "onto": found[0], "came": sorted(theirs - ours - touched), "both": sorted(theirs & ours),
            "own": sorted((theirs - ours) & touched)}


def review_diff(run: dict, base: str, commit: str, merged: dict | None) -> str:
    """The diff a reviewer reads: from `base`, or from the merged default-branch commit plus what `merged_default` says
    that commit would hide."""
    repo = Path(run["repo_root"])
    if not merged:
        return gates.cap_diff(paths.git(repo, "diff", base, commit))
    diff = paths.git(repo, "diff", merged["onto"], commit)
    if merged["own"]:
        diff += "\n" + paths.git(repo, "--literal-pathspecs", "diff", base, commit, "--", *merged["own"])
    return gates.cap_diff(diff)


def _failed_check_logs(outcome: dict) -> str:
    """Surface the precise failed check and its recorded evidence path (#577)."""
    failures = [(i, row) for i, row in enumerate(outcome.get("results") or [], start=1)
                if row.get("exit") != 0]
    return "; ".join(f"check {i} exit {row['exit']} log {row.get('log') or 'unavailable'}"
                     for i, row in failures)


def _set_integration(con, run: dict, **fields) -> None:
    run = state.get_run(con, run["id"])
    landing = dict(run.get("landing") or {})
    integ = dict(landing.get("integration") or {})
    integ.update(fields)
    landing["integration"] = integ
    state.update_run(con, run["id"], landing=landing)


def _fenced_dir(run: dict) -> Path:
    return paths.worktrees_dir() / run["id"][:8] / "_integration.fenced"


def live_integrate_pids(con, run: dict, *, unfenced_only: bool = False) -> list[int]:
    """Processes running a claimed integrate job of this run. An integrate
    process from an older patch holds no flock, so the flock alone cannot see
    it; the job table can. `unfenced_only` drops processes that registered as
    flock holders (this code), which wait on the flock instead."""
    fenced = {p.name for p in _fenced_dir(run).glob("*")} if unfenced_only else set()
    rows = con.execute("SELECT * FROM outbox WHERE run_id=? AND kind='integrate' AND status='claimed'",
                       (run["id"],)).fetchall()
    return [r["claimed_pid"] for r in rows if r["claimed_pid"] and r["claimed_pid"] != os.getpid()
            and str(r["claimed_pid"]) not in fenced and jobs.claim_live(r)]


def refuse_if_integrating(con, run: dict) -> None:
    """Refuse while any integrate job is live, flock or not."""
    pids = live_integrate_pids(con, run)
    if pids:
        raise state.Refused("integration-running", f"an integrate job (pid {', '.join(map(str, pids))}) is composing or "
                            "running checks in _integration", preserved="the running checks",
                            next_step="office wait, then retry")


def job_integrate(con, run: dict, job: dict) -> dict:
    marker = _fenced_dir(run) / str(os.getpid())  # tells peers this process honors the flock
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    try:
        with worktree_lock(run, wait=LOCK_WAIT_SECONDS):
            # An integrate process from an older patch takes no flock: wait it out too.
            deadline = time.time() + LOCK_WAIT_SECONDS
            while live_integrate_pids(con, run, unfenced_only=True):
                if time.time() >= deadline:
                    raise state.Refused("integration-running", "an integrate job from an older Office patch is still "
                                        "running in _integration", next_step="office wait, then office resume")
                time.sleep(1.0)
            return _integrate(con, run, job)
    finally:
        marker.unlink(missing_ok=True)


def check_commands(run: dict, commit: str) -> list[str]:
    """Every command the integration check runs on `commit`, in order."""
    run_checks = list((run.get("landing") or {}).get("run_checks") or [])
    return [*run_checks, *verification_coverage.supplemental_checks(Path(run["repo_root"]), commit, run_checks)]


def _already_verified(run: dict, key: str, base: str, branch: str) -> bool:
    """Whether the accepted integration already proves what this job would check (#1761): the same accepted revisions on
    the same base, still at the accepted commit and tree on the integration branch, with the same install step and the same
    check commands. Two jobs of one set can both be live, and the second would only repeat the first. Anything that
    differs, or was not recorded, is checked again."""
    integ = (run.get("landing") or {}).get("integration") or {}
    proof = integ.get("verified")
    if integ.get("status") != "accepted" or integ.get("key") != key or not proof:
        return False
    tip = paths.git(run["repo_root"], "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
    return bool(tip) and tip == integ.get("commit") and proof == {
        "base": base, "commit": tip, "tree": paths.git(run["repo_root"], "rev-parse", f"{tip}^{{tree}}", check=False),
        "setup": worktree_setup.settings(run), "commands": check_commands(run, tip)}


def _integrate(con, run: dict, job: dict) -> dict:
    run = state.get_run(con, run["id"])  # a rebase may have moved the compose base since this job was queued
    base = compose_base(run)
    tasks = accepted_set(con, run)
    key = job["payload"]["key"]
    if tasks is None or _set_key(con, tasks) != key:
        return {"skipped": "accepted set changed"}
    repo = Path(run["repo_root"])
    branch = f"office/{run['id'][:8]}/integration"
    if _already_verified(run, key, base, branch):
        return {"skipped": "this tree already passed the same checks"}
    wt = paths.worktrees_dir() / run["id"][:8] / "_integration"
    from office import spotlight
    spotlight.ensure()  # macOS: the integration checkout is never Spotlight-indexed (#1523)
    revs = {t["id"]: dict(con.execute("SELECT * FROM revisions WHERE id=?", (t["accepted_revision_id"],)).fetchone())
            for t in tasks}
    stale = stale_composition(run, tasks, revs)
    if stale:
        # A merge would only report this as a conflict (or compose a tree no one reviewed): name the task to restack.
        with db.transaction(con, run["id"]):
            _set_integration(con, run, key=key, status="stale", detail=stale)
            state.emit(con, run, "integration.stale", f"INTEGRATION stale: {stale}")
        return {"status": "stale"}
    if (wt / ".git").exists():
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)
    wt.parent.mkdir(parents=True, exist_ok=True)
    holder = branch_holder(repo, branch, exclude=wt)
    if holder:
        # `worktree add -B` refuses a branch checked out elsewhere; say where.
        detail = (f"{branch} is checked out in another worktree: {holder}; remove it "
                  f"(git worktree remove {holder}), then office resume retries integration")
        with db.transaction(con, run["id"]):
            _set_integration(con, run, key=key, status="blocked", detail=detail, branch=branch)
            state.emit(con, run, "integration.failed", f"INTEGRATION blocked: {detail}")
        return {"status": "blocked"}
    try:
        paths.git(repo, "worktree", "add", "-B", branch, str(wt), compose_base(run))
    except paths.GitError as exc:
        detail = f"could not create the integration worktree: {exc.stderr[:200]}; fix it, then office resume"
        with db.transaction(con, run["id"]):
            _set_integration(con, run, key=key, status="blocked", detail=detail, branch=branch)
            state.emit(con, run, "integration.failed", f"INTEGRATION blocked: {detail}")
        return {"status": "blocked"}
    import os
    genv = dict(os.environ, **paths.commit_identity_env(repo))
    previous = []
    # A lane repair holds its members' commits: merged first, a member it resolved against a moved base is already in.
    for t in sorted(tasks, key=lambda t: not lane_repair.is_repair(t)):
        commit = revs[t["id"]]["commit_sha"]
        if subprocess.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", commit, "HEAD"], capture_output=True).returncode == 0:
            previous.append(t)
            continue
        proc = subprocess.run(["git", "-C", str(wt), "merge", "--no-ff", "--no-edit", "-m", f"office: land {t['id']}\n\n{paths.office_trailer(run['id'])}", commit],
                              capture_output=True, text=True, encoding="utf-8", env=genv)
        if proc.returncode != 0 and not finish_shared_append_merge(wt, t, previous, env=genv):
            conflicted = paths.git(wt, "diff", "--name-only", "--diff-filter=U", check=False)
            subprocess.run(["git", "-C", str(wt), "merge", "--abort"], capture_output=True)
            detail = f"{t['id']} conflicts with earlier tasks on {conflicted.replace(chr(10), ', ') or 'files'}"
            with db.transaction(con, run["id"]):
                _set_integration(con, run, key=key, status="conflict", detail=detail, branch=branch)
                state.emit(con, run, "integration.conflict", f"INTEGRATION CONFLICT: {detail}")
            return {"status": "conflict"}
        try:
            preserve_shared_append_multiplicity(
                wt, {**t, "base_commit": revs[t["id"]].get("base_commit") or run["base_sha"]},
                previous, env=genv)
        except SharedAppendUnsafe as exc:
            detail = f"{t['id']}: shared append integrity unverified: {exc}; {shared_append_next(t, previous)}"
            with db.transaction(con, run["id"]):
                _set_integration(con, run, key=key, status="conflict", detail=detail, branch=branch)
                state.emit(con, run, "integration.conflict", f"INTEGRATION CONFLICT: {detail}")
            return {"status": "conflict", "detail": detail}
        previous.append(t)
    commit = paths.git(wt, "rev-parse", "HEAD")
    tree = paths.git(wt, "rev-parse", "HEAD^{tree}")
    needs_review, why = review_boundary(con, run, tasks, revs)
    if contract.is_convergence(run):
        # Lanes and shared scopes (a rebase included) were reviewed before this.
        needs_review, why = False, "every lane and shared scope converged"
    elif compose_base(run) != run["base_sha"]:
        # The accepted revisions were reviewed against the old base; the
        # composition onto the newer one gets its own independent review.
        needs_review, why = True, f"rebased onto {compose_base(run)[:12]}" + (f"; {why}" if why else "")
    run_checks = list((run.get("landing") or {}).get("run_checks") or [])
    integ_rev = {"id": "I" + commit[:7], "commit_sha": commit, "tree_sha": tree, "base_commit": compose_base(run),
                 "dispatch_id": None}
    with db.transaction(con, run["id"]):
        _set_integration(con, run, key=key, status="verifying", detail=why, branch=branch, commit=commit,
                         review=needs_review)
    results = {}
    check_outcome = None
    checks_gate_id = None
    if run_checks:
        # The merged lockfile is in place; install before the checks that need it.
        worktree_setup.prepare(run, wt, "integration", paths.run_dir(run["id"]) / "setup" / "integration.log", created=True)
        gid = _gate(con, run, integ_rev, "checks", commit)
        checks_gate_id = gid
        outcome = gates.run_commands(con, run, check_commands(run, commit), wt, integ_rev,
                                     {"id": gid, "task_id": None}, check_tree=False)
        if outcome["verdict"] == "CHANGES_REQUIRED":
            try:
                base_failures = gates.preexisting_failures(
                    con, run, integ_rev, {"id": gid, "task_id": None}, outcome, allow_unchanged=True)
            except Exception:
                base_failures = []  # no proof -> block, never guess that it is pre-existing
            proven = {entry["code"] for entry in base_failures}
            check_results = outcome.get("results") or []
            failures = {f"C{i}" for i, result in enumerate(check_results, 1) if result["exit"] != 0}
            # Pre-existing failures never verify the composed result alone: a run-level check must pass too.
            passed_run_check = any(result["exit"] == 0 for result in check_results[:len(run_checks)])
            if base_failures:
                summary = (f"{len(base_failures)} integration check(s) fail identically on pinned base "
                           f"{base[:12]}: pre-existing" + (", NONBLOCKING (not green)" if passed_run_check else ""))
                with db.transaction(con, run["id"]):
                    state.emit(con, run, "integration.preexisting", summary,
                               payload={"commit": commit, "base_commit": base, "checks": base_failures})
                if failures and failures <= proven and passed_run_check:
                    outcome = {**outcome, "verdict": "PASS", "summary": summary}
                elif failures <= proven:
                    outcome = {**outcome, "summary": f"{outcome['summary']}; {summary}; no run-level check passed, "
                                                     "so nothing verifies the composed result: BLOCK"}
                else:
                    outcome = {**outcome, "summary": f"{outcome['summary']}; {summary}; introduced failures BLOCK"}
        check_outcome = outcome
        with db.transaction(con, run["id"]):
            con.execute("UPDATE gates SET status='done', verdict=?, summary=?, finished_at=? WHERE id=?",
                        (outcome["verdict"], outcome.get("summary"), now_iso(), gid))
        results["checks"] = outcome["verdict"]
        if outcome["verdict"] != "PASS":
            detail = blocked_detail(outcome)
            failed_logs = _failed_check_logs(outcome)
            if failed_logs:
                detail += f" | failing evidence: {failed_logs}"
            hint = missing_deps_hint(outcome)
            if hint:
                detail += f" | {hint}"
            # A failure on a base the default branch has since moved past may be
            # one the branch already fixed: rebase once onto the new head and
            # re-check there before calling the work blocked. The accepted
            # revisions are kept either way.
            onto = moved_base(con, run) if outcome["verdict"] == "CHANGES_REQUIRED" else None
            with db.transaction(con, run["id"]):
                if onto and state.enqueue(con, run, "auto_rebase", {"onto": onto},
                                          dedup_key=f"auto_rebase:{run['id']}:{onto}", max_attempts=1):
                    _set_integration(con, run, status="pending",
                                     detail=f"{detail} | the default branch moved to {onto[:12]}: rebasing onto it "
                                            "and re-checking")
                    state.emit(con, run, "integration.auto_rebase", f"INTEGRATION checks {outcome['verdict']} on base "
                               f"{base[:12]}; the default branch moved to {onto[:12]}, so the run rebases onto it and "
                               "re-checks" + (f"; {failed_logs}" if failed_logs else ""))
                    return results
                _set_integration(con, run, status="blocked", detail=detail)
                state.emit(con, run, "integration.failed", f"INTEGRATION checks {outcome['verdict']} on the composed result"
                           + (f"; {hint}" if hint else ""))
            return results
    executed = ([r["command"] for r in check_outcome.get("results") or [] if r.get("exit") == 0]
                if check_outcome is not None else [])
    # What the review and the acceptance after it need, kept on the run so a `review_fallback` job can finish them.
    ctx = {"key": key, "commit": commit, "base": base, "branch": branch, "integ_rev": integ_rev, "run_checks": run_checks,
           "executed": executed, "checks_gate_id": checks_gate_id, "results": results,
           "verified": {"base": base, "commit": commit, "tree": tree, "setup": worktree_setup.settings(run),
                        "commands": check_commands(run, commit)}}
    if needs_review:
        gid = _gate(con, run, integ_rev, "integration_review", commit)
        return _review_composed(con, run, {"id": job["id"], "kind": "integration_review",
                                           "payload": {"gate_id": gid, "key": key}}, gid, ctx)
    return _accept_composed(con, run, ctx)


def job_integration_review(con, run: dict, job: dict) -> dict:
    """Re-run the integration review of the composed commit after no reviewer returned a verdict (a `review_fallback`
    job), then finish the integration the way the integrate job would have."""
    gid = job["payload"]["gate_id"]
    gate = con.execute("SELECT status FROM gates WHERE id=?", (gid,)).fetchone()
    if gate is None or gate["status"] not in ("queued", "running"):
        return {"skipped": gate["status"] if gate else "missing"}
    run = state.get_run(con, run["id"])
    integ = (run.get("landing") or {}).get("integration") or {}
    ctx = integ.get("review_ctx")
    if not ctx or integ.get("commit") != ctx["commit"] or compose_base(run) != ctx["base"]:
        with db.transaction(con, run["id"]):
            con.execute("UPDATE gates SET status='stale', stale_reason='integration recomposed', finished_at=? WHERE id=?",
                        (now_iso(), gid))
        return {"skipped": "integration recomposed"}
    return _review_composed(con, run, job, gid, ctx)


def _review_composed(con, run: dict, job: dict, gid: str, ctx: dict) -> dict:
    """The independent review of the composed commit, then its acceptance. No verdict from any reviewer route queues
    the bounded `review_fallback` job (the gate stays open) before the gate finalizes UNAVAILABLE."""
    repo = Path(run["repo_root"])
    commit, branch = ctx["commit"], ctx["branch"]
    results = dict(ctx["results"])
    gate = dict(con.execute("SELECT * FROM gates WHERE id=?", (gid,)).fetchone())
    outcome = None
    if job["payload"].get(gates.SETTLE_KEY):
        # The reviewer was launched by an earlier run of this review, which left its checkout for it to read.
        checkout = paths.run_dir(run["id"]) / "checkouts" / f"integration-{gid}"
        try:
            outcome = gates.settle_reviewer(con, run, gate, job)
        finally:
            gates.remove_checkout(run, checkout)
    else:
        diff = gates.cap_diff(paths.git(repo, "diff", ctx["base"], commit))
        checkout = gates.detached_checkout(run, commit, f"integration-{gid}", purpose="review")
        with db.transaction(con, run["id"]):
            _set_integration(con, run, review_ctx=ctx)
        try:
            brief = briefs.code_review_brief(run, None, ctx["integ_rev"], diff,
                                             ", ".join(f"{k} {v}" for k, v in results.items()) or "none",
                                             [], str(checkout), integration=True)
            outcome = gates.run_reviewer(con, run, gate, "integration_reviewer", brief, cwd=checkout,
                                         include_dirs=[checkout], job=job)
        finally:
            if not gates.review_launched(outcome):  # a launched reviewer reads the checkout until its job settles it
                gates.remove_checkout(run, checkout)
    if gates.review_launched(outcome):
        # The gate stays open: the review_supervise job re-enters this review once the reviewer ends and finishes the
        # integration from its verdict, so nothing here finalizes the gate.
        with db.transaction(con, run["id"]):
            _set_integration(con, run, status="verifying", detail="integration review: the reviewer is running")
        return {"supervise": outcome["supervise_queued"], "dispatch_id": outcome["dispatch_id"]}
    if outcome.get("fallback_queued"):
        with db.transaction(con, run["id"]):
            _set_integration(con, run, status="verifying",
                             detail="integration review: no reviewer returned a verdict; re-running it on the next route")
        return {"fallback": outcome["fallback_queued"]}
    results["integration_review"] = outcome["verdict"]
    if outcome["verdict"] != "PASS":
        findings = (outcome.get("parsed").findings if outcome.get("parsed") else [])
        detail = "; ".join(f"{f['code']} {f['location']} {f['summary'][:80]}" for f in findings[:3]) or outcome.get("summary", "")
        with db.transaction(con, run["id"]):
            _finish_review_gate(con, gid, outcome)
            _set_integration(con, run, status="unavailable" if outcome["verdict"] in ("UNAVAILABLE", "REVOKED") else "blocked",
                             detail=f"integration review {outcome['verdict']}: {detail[:200]}", review_ctx=None)
            state.emit(con, run, "integration.failed", f"INTEGRATION review {outcome['verdict']}: {detail[:140]}")
        return results
    return _accept_composed(con, run, {**ctx, "results": results}, review=(gid, outcome))


def _finish_review_gate(con, gid: str, outcome: dict) -> None:
    con.execute("UPDATE gates SET status='done', verdict=?, summary=?, finished_at=? WHERE id=?",
                (outcome["verdict"], outcome.get("summary"), now_iso(), gid))


def _accept_composed(con, run: dict, ctx: dict, review: tuple[str, dict] | None = None) -> dict:
    """Accept the composed integration once its checks and any review passed. The proof must come from the original
    passing check gate, not the last reviewer. The review's gate (`review` = its id and outcome) finishes in the same
    transaction as the acceptance: a process that dies between them would leave a done gate that no reclaimed job
    revisits and an integration that stays verifying despite its recorded pass."""
    repo = Path(run["repo_root"])
    commit, base, branch, run_checks, executed = ctx["commit"], ctx["base"], ctx["branch"], ctx["run_checks"], ctx["executed"]
    coverage = verification_coverage.audit(repo, commit, run_checks, verified_commands=executed)
    incomplete = coverage and coverage[0] == verification_coverage.PARTIAL
    detail = (f"composed result verified by declared checks; FULL SUITE NOT VERIFIED: {coverage[1]}"
              if incomplete else
              "composed result verified with SCOPED PR TESTS (not full-suite)"
              if coverage and coverage[0] == verification_coverage.SCOPED
              else "composed result verified")
    with db.transaction(con, run["id"]):
        if review:
            _finish_review_gate(con, *review)
        if compose_base(state.get_run(con, run["id"])) != base:
            return {"skipped": "rebased while composing"}
        direct = next((c for c in executed
                       if verification_coverage._complete_pytest_command(c)
                       or verification_coverage._scoped_validate(repo, commit, c)), None)
        proof = ({"commit": commit, "gate": ctx["checks_gate_id"], "command": direct,
                  "scope": coverage[0] if coverage else None} if direct else None)
        _set_integration(con, run, status="accepted", detail=detail, full_suite=proof, review_ctx=None,
                         verified=ctx.get("verified"))
        if incomplete:
            state.emit(con, run, "integration.coverage_partial",
                       f"integration {commit[:12]}: FULL SUITE NOT VERIFIED: {coverage[1]}")
        state.emit(con, run, "integration.accepted", f"READY: integration verified on {commit[:10]} ({branch})"
                   if contract.is_convergence(run) else f"READY: integration PASS on {commit[:10]} ({branch})")
    return ctx["results"]


MISSING_DEPS_HINT = ("the composed worktree is a fresh checkout with no installed dependencies (anything not in git, "
                     "such as node_modules or a virtualenv, is absent and is recreated on every compose); declare the "
                     "repo's install once as `worktree.setup` in .auto-office/config.yaml (Office runs it in every new "
                     "worktree; office resume takes it into a running run), or make the plan's run-level `checks:` install them first, e.g. "
                     "`pnpm install --frozen-lockfile && pnpm lint`, then office amend plan")


def missing_deps_hint(outcome: dict) -> str | None:
    """When a run-level check could not find its command, say why that happens
    on the composed tree and what the plan must do. Office runs only the command the
    repo declares as `worktree.setup`; it never chooses a package manager."""
    if outcome.get("verdict") == "UNAVAILABLE" and "command not found" in (outcome.get("summary") or ""):
        return MISSING_DEPS_HINT
    return None


def _gate(con, run, rev, kind, commit) -> str:
    gid = "G" + uuid.uuid4().hex[:8]
    with db.transaction(con, run["id"]):
        con.execute("INSERT INTO gates(id, run_id, subject, revision_id, plan_version, kind, input_key, status, created_at, started_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)", (gid, run["id"], "integration", rev["id"], run["plan_version"], kind,
                                                   f"integration:{commit}", "running", now_iso(), now_iso()))
    return gid


def stale_composition(run: dict, tasks: list[dict], revs: dict) -> str | None:
    """Why the accepted set cannot compose: a task's accepted revision does not contain the accepted
    revision of a dependency (it was built on one that was re-accepted since), else None."""
    for t in tasks:
        for dep in t["depends"]:
            if dep in revs and not gates._is_ancestor(run, revs[dep]["commit_sha"], revs[t["id"]]["commit_sha"]):
                return (f"{t['id']} accepted on {revs[t['id']]['id']} does not contain {dep} accepted on "
                        f"{revs[dep]['id']}; restack {t['id']} onto {dep}")
    return None


def review_boundary(con, run: dict, tasks: list[dict], revs: dict) -> tuple[bool, str]:
    if len(tasks) < 2:
        return False, "single task: composed result equals the accepted revision"
    changed = {t["id"]: set(json.loads(revs[t["id"]].get("changed_json") or "[]")) |
               set(paths.git(Path(run["repo_root"]), "diff", "--name-only",
                             revs[t["id"]].get("base_commit") or run["base_sha"], revs[t["id"]]["commit_sha"]).split())
               for t in tasks}
    ids = [t["id"] for t in tasks]
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            shared = changed[a] & changed[b]
            if shared:
                return True, f"{a} and {b} both changed {sorted(shared)[0]}"
    provides = {}
    for t in tasks:
        for item in t.get("interfaces") or []:
            words = item.lower().split()
            if words and words[0] in ("provides", "provide"):
                provides[" ".join(words[1:])] = t["id"]
    for t in tasks:
        for item in t.get("interfaces") or []:
            words = item.lower().split()
            if words and words[0] in ("consumes", "consume") and " ".join(words[1:]).split(":")[-1] in {k.split(":")[-1] for k in provides}:
                return True, f"{t['id']} consumes an interface another task provides"
    for t in tasks:
        if t["depends"]:
            return True, f"{t['id']} built on {', '.join(t['depends'])}"
    return False, "independent scopes with no shared files or interfaces"


# ------------------------------------------------------------------ combining revisions

class SharedAppendUnsafe(Exception):
    """An append-only shared file cannot be proved safe to compose."""


def shared_append_next(task: dict, previous: list[dict]) -> str:
    """The `next:` advice for an unverified shared append. Telling an orchestrator to serialize tasks
    that already depend on each other has no action behind it (#773)."""
    shared = {x for x in task.get("scope") or [] if planfile.is_shared(x)}
    by_id = {t["id"]: t for t in previous}
    reach, todo = set(), list(task.get("depends") or [])
    while todo:
        dep = todo.pop()
        if dep not in reach:
            reach.add(dep)
            todo.extend((by_id.get(dep) or {}).get("depends") or [])
    rivals = {t["id"] for t in previous if shared & {x for x in t.get("scope") or [] if planfile.is_shared(x)}}
    if rivals <= reach:
        return ("the tasks that declare it are already serialized by depends, so this is an edit made after "
                f"{task['id']}'s base that its stack does not contain: restack {task['id']} onto its dependencies "
                "(or repair the shared file's history), then office resume")
    return ("serialize the tasks that declare it with depends or repair the append-only history, "
            "then office resume")


def preserve_shared_append_multiplicity(wt: Path, task: dict, previous: list[dict], *, env: dict) -> bool:
    """Verify *every* shared path after a clean merge, not just conflict cases.

    This is a proof-or-refuse operation: Git's clean result cannot authorize a
    non-append rewrite, missing file, mode change, ambiguous merge ancestry,
    binary data, or duplicate-line collapse.  Only the scratch composition
    commit may be amended; accepted task commits are untouched.
    """
    shared = {x[1:] for x in task.get("scope") or []
              if planfile.is_shared(x) and not any(c in x for c in "*?[]")}
    prior = {x[1:] for t in previous for x in t.get("scope") or [] if planfile.is_shared(x)}
    eligible = shared & prior
    if not eligible:
        return False
    parents = paths.git(wt, "rev-list", "--parents", "-n", "1", "HEAD").split()
    if len(parents) != 3:
        raise SharedAppendUnsafe(f"{', '.join(sorted(eligible))}: merge has no two parents; "
                                 "cannot verify shared append ancestry")
    task_base = task.get("base_commit")
    if task_base:
        # Declaring a shared file does not mean this revision wrote it (#700).
        # Its recorded dependency base is the scope-diff authority, including a
        # synthetic combine commit which the composition contains by its parents.
        ancestry = {"repo_root": str(wt)}
        if not contains(ancestry, parents[2], task_base):
            raise SharedAppendUnsafe(f"{', '.join(sorted(eligible))}: incoming revision does not contain "
                                     f"recorded task base {task_base}")
        try:
            changed = set(paths.git(wt, "diff", "--name-only", "-z", task_base, parents[2]).split("\0"))
        except paths.GitError as exc:
            raise SharedAppendUnsafe(f"{', '.join(sorted(eligible))}: cannot read task diff from "
                                     f"{task_base}: {exc}") from exc
        eligible &= changed
        if not eligible:
            return False
        if not contains(ancestry, parents[1], task_base):
            raise SharedAppendUnsafe(f"{', '.join(sorted(eligible))}: composition {parents[1]} does not "
                                     f"contain task base {task_base}; restack accepted dependencies")
        bases = [task_base]
    else:
        bases = paths.git(wt, "merge-base", "--all", parents[1], parents[2]).splitlines()
    if len(bases) != 1:
        raise SharedAppendUnsafe(f"{', '.join(sorted(eligible))}: multiple or missing merge bases "
                                 f"({', '.join(bases) or 'none'}) between {parents[1]} and {parents[2]}; "
                                 "shared append ancestry is ambiguous")

    def blob(commit: str, path: str, *, absent_ok: bool = False) -> tuple[str, bytes] | None:
        if Path(path).is_absolute() or ".." in Path(path).parts:
            raise SharedAppendUnsafe(f"invalid shared path {path!r}")
        entry = subprocess.run(["git", "-C", str(wt), "ls-tree", commit, "--", path],
                               capture_output=True)
        if entry.returncode or not entry.stdout:
            if absent_ok and not entry.returncode:
                return None
            raise SharedAppendUnsafe(f"{path}: missing shared file in merge ancestry")
        mode = entry.stdout.split(b" ", 1)[0].decode("ascii", "replace")
        if mode not in ("100644", "100755") or b" blob " not in entry.stdout:
            raise SharedAppendUnsafe(f"{path}: shared path is not a regular file")
        raw = subprocess.run(["git", "-C", str(wt), "show", f"{commit}:{path}"],
                             capture_output=True)
        if raw.returncode or b"\0" in raw.stdout:
            raise SharedAppendUnsafe(f"{path}: binary or unreadable shared file")
        try:
            raw.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise SharedAppendUnsafe(f"{path}: invalid UTF-8 shared file") from None
        return mode, raw.stdout

    changes = {}
    for path in sorted(eligible):
        base_blob = blob(bases[0], path, absent_ok=True)
        (left_mode, left), (right_mode, right), (merged_mode, merged) = (
            blob(commit, path) for commit in (parents[1], parents[2], parents[0]))
        if base_blob is None:
            # Added on both sides: byte-identical adds converge to one file (#655). Differing adds
            # are an add/add conflict that Git already refuses, so nothing here may append them.
            if len({left_mode, right_mode, merged_mode}) != 1 or not left == right == merged:
                raise SharedAppendUnsafe(f"{path}: missing shared file in merge ancestry")
            continue
        base_mode, base = base_blob
        if len({base_mode, left_mode, right_mode, merged_mode}) != 1:
            raise SharedAppendUnsafe(f"{path}: shared file mode changed")
        if left == base and merged == right:
            # The composition has not touched this file since the task's recorded base (#773): the earlier
            # stacked tasks left it alone or are already part of that base, so nothing can have been appended
            # concurrently. The task's own edit, in place or not, is the file's only change.
            continue
        if not left.startswith(base) or not right.startswith(base):
            raise SharedAppendUnsafe(f"{path}: non-append edit or truncated shared file")
        if base and not base.endswith(b"\n") and (left != base or right != base):
            raise SharedAppendUnsafe(f"{path}: append to an incomplete base line")
        a, b = left[len(base):], right[len(base):]
        if any(suffix and not suffix.endswith(b"\n") for suffix in (a, b)):
            raise SharedAppendUnsafe(f"{path}: incomplete appended record")
        target = wt / path
        if target.is_symlink() or not target.is_file():
            raise SharedAppendUnsafe(f"{path}: worktree shared path is not a regular file")
        on_disk = target.read_bytes()
        if b"\r" not in merged:
            on_disk = on_disk.replace(b"\r\n", b"\n")  # git core.autocrlf (the Windows default) checks out CRLF
        if on_disk != merged:
            raise SharedAppendUnsafe(f"{path}: worktree contents differ from composition HEAD")
        expected = base + a + b
        if merged != expected:
            changes[path] = expected
    if not changes:
        return False
    try:
        for path, content in changes.items():
            target = wt / path
            fd = os.open(target, os.O_WRONLY | os.O_TRUNC | portable.O_NOFOLLOW | portable.O_BINARY)
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            paths.git(wt, "add", "--", path)
        paths.git(wt, "-c", "commit.gpgsign=false", "commit", "--amend", "--no-edit",
                  env={**os.environ, **env})
    except (OSError, paths.GitError) as exc:
        raise SharedAppendUnsafe(f"shared append correction failed; retry from clean composition: {exc}") from exc
    return True


def finish_shared_append_merge(wt: Path, task: dict, previous: list[dict], *, env: dict) -> bool:
    """Union only provable append-only changes to identically declared shared files."""
    shared = {x[1:] for x in task.get("scope") or [] if planfile.is_shared(x)
              and not any(c in x for c in "*?[]")}
    earlier = {x[1:] for t in previous for x in t.get("scope") or [] if planfile.is_shared(x)}
    eligible = shared & earlier
    merging = paths.git(wt, "rev-parse", "MERGE_HEAD", check=False).strip()
    if merging:
        bases = paths.git(wt, "merge-base", "--all", "HEAD", merging).splitlines()
        if len(bases) != 1:
            return False  # ambiguous ancestry must never be resolved automatically
    proc = subprocess.run(["git", "-C", str(wt), "diff", "--name-only", "--diff-filter=U", "-z"],
                          capture_output=True)
    try:
        conflicts = [x.decode("utf8") for x in proc.stdout.split(b"\0") if x]
    except UnicodeDecodeError:
        return False
    if proc.returncode or not conflicts or not set(conflicts) <= eligible:
        return False
    output = {}
    for path in conflicts:
        if Path(path).is_absolute() or ".." in Path(path).parts:
            return False
        ls = subprocess.run(["git", "-C", str(wt), "ls-files", "-u", "-z", "--", path],
                            capture_output=True)
        modes = {}
        for entry in ls.stdout.split(b"\0"):
            if not entry:
                continue
            try:
                metadata, name = entry.split(b"\t", 1)
                mode, _, stage = metadata.split(b" ")
                if name.decode("utf-8") == path:
                    modes[int(stage)] = mode
            except (UnicodeDecodeError, ValueError):
                return False
        if ls.returncode or set(modes) != {1, 2, 3} or len(set(modes.values())) != 1                 or modes[1] not in (b"100644", b"100755"):
            return False
        parts = []
        for i in (1, 2, 3):
            o = subprocess.run(["git", "-C", str(wt), "show", f":{i}:{path}"], capture_output=True)
            if o.returncode or b"\0" in o.stdout:
                return False
            try:
                o.stdout.decode("utf8")
            except UnicodeDecodeError:
                return False
            parts.append(o.stdout)
        base, ours, theirs = parts
        if (not ours.startswith(base) or not theirs.startswith(base)
                or (base and not base.endswith(b"\n"))):
            return False
        a, b = ours[len(base):], theirs[len(base):]
        if any(v and not v.endswith(b"\n") for v in (a,b)):
            return False
        # Both suffixes are independent append operations. Set-deduplication
        # silently discards repeated records (even when they are intentional).
        # Preserve each side's byte-exact lines and their multiplicity.
        output[path] = base + a + b
    for path, content in output.items():
        target = wt / path
        if target.is_symlink() or not target.is_file():
            return False
        fd = os.open(target, os.O_WRONLY | os.O_TRUNC | portable.O_NOFOLLOW | portable.O_BINARY)
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        if subprocess.run(["git", "-C", str(wt), "add", "--", path], capture_output=True).returncode:
            return False
    return subprocess.run(["git", "-C", str(wt), "commit", "--no-edit"],
                          capture_output=True, env=env).returncode == 0


class CombineConflict(Exception):
    """Two heads cannot be merged. `left` and `right` label them, `paths` are the conflicting files."""

    def __init__(self, left: str, right: str, paths: list[str]):
        self.left, self.right, self.paths = left, right, paths
        super().__init__(f"{left} and {right} conflict on {', '.join(paths[:6]) or 'files'}")


def _merge_tree(repo: str, a: str, b: str) -> tuple[str, list[str]]:
    """(tree, conflicting paths) of merging commits `a` and `b` without touching a checkout."""
    proc = subprocess.run(["git", "-C", repo, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", a, b],
                          capture_output=True, text=True, encoding="utf-8")
    if proc.returncode == 129:  # git before 2.38 has no --write-tree: merge in a throwaway worktree
        return _merge_in_scratch(repo, a, b)
    if proc.returncode not in (0, 1):
        raise paths.GitError(("merge-tree", a, b), proc.returncode, proc.stderr.strip())
    tree, *files = [f for f in proc.stdout.split("\0") if f]
    return tree, files if proc.returncode == 1 else []


def _merge_in_scratch(repo: str, a: str, b: str) -> tuple[str, list[str]]:
    with tempfile.TemporaryDirectory(prefix="office-combine-") as tmp:
        scratch = str(Path(tmp) / "wt")
        paths.git(repo, "worktree", "add", "-q", "--detach", scratch, a)
        try:
            proc = subprocess.run(["git", "-C", scratch, "merge", "--no-edit", "-q", "-m", "office: combine", b],
                                  capture_output=True, text=True, encoding="utf-8", env={**os.environ, **paths.commit_identity_env(repo)})
            if proc.returncode == 0:
                return paths.git(scratch, "rev-parse", "HEAD^{tree}"), []
            return "", paths.git(scratch, "diff", "--name-only", "--diff-filter=U", check=False).splitlines() or ["(unknown)"]
        finally:
            subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", scratch], capture_output=True)


def shared_paths(task: dict | None) -> set[str]:
    """The literal files a task declares `shared:` (append-only registries); globs never qualify."""
    return {x[1:] for x in (task or {}).get("scope") or [] if planfile.is_shared(x) and not any(c in x for c in "*?[]")}


def _tree_blob(repo: str, commit: str, path: str) -> tuple[str, bytes] | None:
    """(mode, bytes) of a regular UTF-8 text file at `commit`, or None for anything else."""
    entry = subprocess.run(["git", "-C", repo, "ls-tree", commit, "--", path], capture_output=True)
    if entry.returncode or not entry.stdout or b" blob " not in entry.stdout:
        return None
    mode = entry.stdout.split(b" ", 1)[0].decode("ascii", "replace")
    raw = subprocess.run(["git", "-C", repo, "show", f"{commit}:{path}"], capture_output=True)
    if mode not in ("100644", "100755") or raw.returncode or b"\0" in raw.stdout:
        return None
    try:
        raw.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return mode, raw.stdout


def _union_shared_appends(repo: str, a: str, b: str, tree: str, conflicts: list[str]) -> str | None:
    """`tree` with each conflicting shared file replaced by its base plus both sides' appended records, kept
    byte-exact and with their multiplicity (#537); None unless every conflict is a provable append on both
    sides from one merge base. The same proof as finish_shared_append_merge, without a checkout."""
    bases = paths.git(repo, "merge-base", "--all", a, b, check=False).split()
    if len(bases) != 1:
        return None
    merged: dict[str, tuple[str, bytes]] = {}
    for path in sorted(set(conflicts)):
        if Path(path).is_absolute() or ".." in Path(path).parts:
            return None
        blobs = [_tree_blob(repo, c, path) for c in (bases[0], a, b)]
        if any(x is None for x in blobs) or len({m for m, _ in blobs}) != 1:
            return None
        (mode, base), (_, left), (_, right) = blobs
        if not left.startswith(base) or not right.startswith(base) or (base and not base.endswith(b"\n")):
            return None
        ours, theirs = left[len(base):], right[len(base):]
        if any(v and not v.endswith(b"\n") for v in (ours, theirs)):
            return None
        merged[path] = (mode, base + ours + theirs)
    with tempfile.TemporaryDirectory(prefix="office-union-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        paths.git(repo, "read-tree", tree, env=env)
        for path, (mode, content) in merged.items():
            blob = subprocess.run(["git", "-C", repo, "hash-object", "-w", "--stdin"], input=content,
                                  capture_output=True, check=True).stdout.decode().strip()
            paths.git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=env)
        return paths.git(repo, "write-tree", env=env)


def dependency_tips(run: dict, parents: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Keep distinct maximal heads before merging any ancestors (#714).

    A later accepted task may already resolve a conflict between two earlier
    parents. Trying those ancestors first would reject a valid accepted tip.
    """
    unique = []
    seen = set()
    for label, commit in parents:
        if commit not in seen:
            unique.append((label, commit))
            seen.add(commit)
    return [(label, commit) for label, commit in unique
            if not any(commit != other and gates._is_ancestor(run, commit, other) for _, other in unique)]


def combine(run: dict, parents: list[tuple[str, str]], *, shared: dict[str, set[str]] | None = None) -> str:
    """One commit containing every `(label, commit)` head. A head that is an ancestor of another adds
    nothing; the rest are merged without touching any worktree. Raises CombineConflict naming the
    conflicting pair and paths, or GitError when git cannot merge (merge-tree needs git 2.38). Each commit it
    creates is anchored by a `refs/office/<run>/combine/<sha>` ref.

    `shared` maps a label to the files its task declares `shared:`. A conflict confined to files the incoming
    head and an earlier head both declare is resolved as the union of their appends when that is provable
    (#537): sibling tasks appending to one registry then compose instead of refusing the dependent task."""
    shared = shared or {}
    repo = run["repo_root"]
    acc = None
    seen: list[tuple[str, str]] = []
    for label, commit in dependency_tips(run, parents):
        if acc is None:
            acc = commit
        elif commit == acc or gates._is_ancestor(run, commit, acc):
            pass
        elif gates._is_ancestor(run, acc, commit):
            acc = commit
        else:
            tree, conflicts = _merge_tree(repo, acc, commit)
            mine = shared.get(label) or set()
            earlier = set().union(*(shared.get(l) or set() for l, _ in seen)) if seen else set()
            if conflicts and tree and set(conflicts) <= (mine & earlier):
                unioned = _union_shared_appends(repo, acc, commit, tree, conflicts)
                if unioned is not None:
                    tree, conflicts = unioned, []
            if conflicts:
                # Name the earlier head that collides, not the whole accumulated result.
                culprit = next((l for l, c in seen if _merge_tree(repo, c, commit)[1]), None)
                raise CombineConflict(culprit or " + ".join(l for l, _ in seen), label, conflicts)
            # Pin both dates to the newer parent's committer date so the same inputs always yield the same
            # SHA: preflight and submit each resolve the base and must agree on it (#1113).
            stamp = max(int(paths.git(repo, "log", "-1", "--format=%ct", p)) for p in (acc, commit))
            when = {"GIT_AUTHOR_DATE": f"{stamp} +0000", "GIT_COMMITTER_DATE": f"{stamp} +0000"}
            acc = paths.git(repo, "commit-tree", tree, "-p", acc, "-p", commit, "-m",
                            f"office: combine {', '.join(l for l, _ in [*seen, (label, commit)])}\n\n"
                            f"{paths.office_trailer(run['id'])}",
                            env={**os.environ, **paths.commit_identity_env(repo), **when})
            # No branch holds this commit: a ref under the run's namespace keeps gc from pruning the base a
            # dispatch records, and `prune` deletes it with the run's other refs/office/<run>/ refs.
            paths.git(repo, "update-ref", f"refs/office/{run['id'][:8]}/combine/{acc}", acc)
        seen.append((label, commit))
    return acc


def contains(run: dict, head: str, commit: str) -> bool:
    """`head` has `commit` in its history. A merge commit Office combined (never on the branch itself)
    counts when every parent of it is."""
    if gates._is_ancestor(run, commit, head):
        return True
    parents = paths.git(run["repo_root"], "rev-list", "--parents", "-n", "1", commit, check=False).split()[1:]
    return len(parents) > 1 and all(contains(run, head, p) for p in parents)
