"""Per-task GitHub PRs (3.2): every task branch is pushed and has a draft PR.

A root task's PR targets the repository's default branch; a task that depends
on another, or was stacked on it at dispatch, targets that task's branch, so
GitHub shows the stack the plan diagram shows. Executors push work in progress themselves; at submit the
runtime moves the branch to the reviewed revision and pushes it, so the PR
head is always what the gates judged. Verdicts are posted as one line (never
evidence), and a PR leaves draft when its task is accepted.

Everything here runs as outbox jobs (`pr_sync`): GitHub is never called inside
a transaction, and a GitHub failure is a notice, never a lifecycle failure.
PRs are off when the run is local, the repository has no `origin`, `gh` is
missing, or live run options currently have `--no-prs` set; the 3.1 flow then applies.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from office import db, lane_repair, paths, plan_view, state
from office.util import dumps

MERGE_FLAGS = {"merge": "--merge", "squash": "--squash", "rebase": "--rebase"}


# ------------------------------------------------------------------ settings

def _gh(args: list[str], cwd: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)


def _blast_radius(con, run: dict) -> str | None:
    frozen = state.current_requirements(con, run["id"])["frozen"]
    return frozen.get("blast_radius") or (run.get("risk") or {}).get("blast_radius")


def _detect(con, run: dict) -> dict:
    repo = run["repo_root"]
    if _blast_radius(con, run) == "local":
        return {"enabled": False, "reason": "blast radius is local"}
    if paths.git(Path(repo), "remote", "get-url", "origin", check=False) == "":
        return {"enabled": False, "reason": "no origin remote"}
    if shutil.which("gh") is None:
        return {"enabled": False, "reason": "gh is not installed"}
    try:
        proc = _gh(["repo", "view", "--json", "nameWithOwner,defaultBranchRef,mergeCommitAllowed,"
                    "squashMergeAllowed,rebaseMergeAllowed"], repo)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"enabled": False, "transient": True, "reason": f"gh repo view failed: {exc}"[:200]}
    if proc.returncode != 0:
        # Network, TLS, rate-limit and auth-refresh failures pass: never pin one for the whole run.
        return {"enabled": False, "transient": True,
                "reason": f"gh repo view failed: {(proc.stderr or proc.stdout).strip()}"[:200]}
    info = json.loads(proc.stdout or "{}")
    method = next((m for m, key in (("merge", "mergeCommitAllowed"), ("squash", "squashMergeAllowed"),
                                    ("rebase", "rebaseMergeAllowed")) if info.get(key, m == "merge")), "merge")
    return {"enabled": True, "repo": info.get("nameWithOwner"),
            "base_branch": (info.get("defaultBranchRef") or {}).get("name") or "main", "merge_method": method}


def settings(con, run: dict) -> dict:
    """The run's PR settings, detected outside transactions and pinned until
    a user explicitly amends them with `office amend options`.

    A transient detection failure (`gh repo view` erred or timed out) is not
    pinned for good: it is probed again on each later call (dispatch, land,
    plan view) until no task has submitted a revision, so one TLS timeout at
    submit does not turn task PRs off for the whole run (#479)."""
    run = state.get_run(con, run["id"])
    landing = dict(run.get("landing") or {})
    current = landing.get("prs") or {}
    if "enabled" in current and not (current.get("transient") and not _has_revision(con, run)):
        return current
    carried = {k: v for k, v in current.items() if k not in ("enabled", "reason", "transient")}
    detected = {**_detect(con, run), **carried}
    with db.transaction(con, run["id"]):
        landing = dict(state.get_run(con, run["id"]).get("landing") or {})
        if (landing.get("prs") or {}) != current:
            return landing.get("prs") or {}
        landing["prs"] = detected
        state.update_run(con, run["id"], landing=landing)
        if current.get("transient") and detected.get("enabled"):
            state.emit(con, run, "prs.enabled", f"task PRs on: GitHub answered after an earlier failure "
                       f"({current.get('reason')})", audience="runtime")
    return detected


def _has_revision(con, run: dict) -> bool:
    return con.execute("SELECT 1 FROM revisions WHERE run_id=? LIMIT 1", (run["id"],)).fetchone() is not None


def enabled(run: dict) -> bool:
    return bool(((run.get("landing") or {}).get("prs") or {}).get("enabled"))


# ------------------------------------------------------------------ stack shape

def parent(con, run: dict, task: dict) -> dict | None:
    """The task this one stacks on: its last dependency, as in the diagram, or
    else the task it was cut from when it was stacked at dispatch. A lane repair
    stacks on none: its PR carries its whole lane onto the default branch."""
    if lane_repair.is_repair(task):
        return None
    deps = [d for d in task["depends"] if state.get_task(con, run["id"], d)]
    return state.get_task(con, run["id"], deps[-1]) if deps else _cut_from(con, run, task)


def _cut_from(con, run: dict, task: dict) -> dict | None:
    """`office dispatch T1 T5` stacks T5 without a `depends:` line; the only trace
    is that T5's dispatch was based on one of T1's revisions rather than the run base."""
    current = state.get_dispatch(con, task["current_dispatch_id"]) if task.get("current_dispatch_id") else None
    base = (current or {}).get("base_commit")
    if not base or base == run["base_sha"]:
        return None
    row = con.execute("SELECT task_id FROM revisions WHERE run_id=? AND commit_sha=? AND task_id<>? "
                      "ORDER BY created_at DESC LIMIT 1", (run["id"], base, task["id"])).fetchone()
    return state.get_task(con, run["id"], row["task_id"]) if row else None


def pr_base(con, run: dict, task: dict) -> str:
    s = (run.get("landing") or {}).get("prs") or {}
    up = parent(con, run, task)
    if up and (up.get("pr") or {}).get("branch") and not (up.get("pr") or {}).get("merged"):
        return up["pr"]["branch"]
    return s.get("base_branch") or "main"


def body(con, run: dict, task: dict, dispatch: dict | None) -> str:
    landing = run.get("landing") or {}
    up = parent(con, run, task)
    base = pr_base(con, run, task)
    stack = f"stacked on {up['id']}" + (f" (#{up['pr']['number']})" if (up.get("pr") or {}).get("number") else "") \
        if up and base != (landing.get("prs") or {}).get("base_branch") else f"base `{base}`"
    lines = [BEGIN, f"**{task['id']}: {task['title']}** (Office run `{run['id'][:8]}`)", "", f"Stack: {stack}"]
    disclosure = ((dispatch or {}).get("route") or {}).get("selection_disclosure")
    if disclosure:
        why = plan_view.short_why(disclosure)
        lines.append(f"Route: `{plan_view.route_label(disclosure)}`" + (f", why: {why}" if why else ""))
    from office import risk as risk_mod
    if risk_mod.line(run):
        lines += ["", f"Review policy: {risk_mod.line(run)}"]
    if task["accept"]:
        lines += ["", "Accept:", *[f"- {a}" for a in task["accept"]]]
    covered = lane_repair.covered(con, run)
    if repair := covered.get(task["id"]):
        number = (state.get_task(con, run["id"], repair).get("pr") or {}).get("number")
        lines += ["", f"Lands through the lane PR of {repair}" + (f" (#{number})" if number else "")
                  + ": this PR is not merged on its own and is closed when that one merges."]
    elif task["id"] in covered.values():
        lines += ["", f"Lane PR: lands {', '.join(t for t, r in covered.items() if r == task['id'])}."]
    if landing.get("issue"):
        lines += ["", f"Part of #{str(landing['issue']).rstrip('/').rsplit('/', 1)[-1]}"]
    lines += ["", f"<!-- office:pr run={run['id']} task={task['id']} -->"]
    return "\n".join(lines) + "\n"


BEGIN = "<!-- office:begin -->"
END_RE = re.compile(r"<!-- office:pr [^>]*-->\n?")


def merge_body(current: str, managed: str) -> str:
    """Replace only Office's block in a PR body. Text before `office:begin` and
    after the `office:pr` end marker belongs to the executor or the user and is
    kept, so acceptance data reported in the PR body survives every push."""
    end = END_RE.search(current or "")
    if not end:
        return managed
    start = current.find(BEGIN, 0, end.start())
    before = current[:start] if start >= 0 else ""  # no begin marker: a pre-3.2.1 body, all Office's
    after = current[end.end():]
    return before + managed + after


def task_pr_title(run: dict, task: dict) -> str:
    """A readable run identity, stable through task changes and distinct across runs (#659)."""
    goal = re.sub(r"[^a-z0-9]+", "-", str(run.get("goal") or "").lower()).strip("-")
    slug = f"{goal[:48].rstrip('-') or 'run'}-{run['id'][:8]}"
    return f"{slug} {task['id']}: {task['title']}"


def create_command(con, run: dict, task: dict, dispatch: dict, body_path: Path) -> str:
    title = task_pr_title(run, task).replace('"', "'")
    return (f'gh pr create --draft --base {pr_base(con, run, task)} --head {dispatch["branch"]} '
            f'--title "{title}" --body-file {body_path}')


# ------------------------------------------------------------------ queueing (caller holds the tx)

def has_pr(task: dict | None) -> bool:
    """A task with no file scope (a comment or issue edit) commits nothing, so it
    gets no PR. A task with any recorded PR keeps PR handling whatever its scope;
    plans.sync_tasks refuses to make such a task scope-none (`pr_blocker`)."""
    return bool(task and (task["scope"] or task.get("pr")))


def push_refusal(task: dict) -> dict | None:
    """Return the current accepted revision's unrecorded-remote push refusal, if any."""
    refusal = (task.get("pr") or {}).get("push_refused")
    return refusal if refusal and refusal.get("revision") == task.get("accepted_revision_id") else None


def push_refusal_next(task: dict) -> str | None:
    refusal = push_refusal(task)
    if not refusal:
        return None
    branch, reason = refusal.get("branch") or "the task branch", refusal.get("reason") or "remote tip is unrecorded"
    return (f"{task['id']} PR push was refused: {reason}. Inspect origin/{branch} and reconcile its unrecorded work "
            "without force-pushing it; then open/update the task PR and hand it off with "
            "office close --handoff <pr-url>")


def pr_blocker(con, run: dict, task: dict) -> str | None:
    """Why `task` cannot become PR-free, or None. Local and conservative (no gh
    call; the caller holds the tx): any recorded PR, open or closed, or a PR job
    that is not done and so may have created a PR Office has not recorded."""
    pr = task.get("pr")
    if pr:
        return f"it has PR {'#' + str(pr['number']) if pr.get('number') else pr.get('url') or '(unnumbered)'}"
    for row in con.execute("SELECT id, status, payload_json FROM outbox WHERE run_id=? AND kind IN ('pr','pr_sync') "
                           "AND status IN ('queued','claimed','failed')", (run["id"],)).fetchall():
        if (json.loads(row["payload_json"] or "{}") or {}).get("task_id") == task["id"]:
            return f"PR job {row['id']} is {row['status']} and may have opened a PR"
    return None


def queue(con, run: dict, task_id: str, event: str, ref: str) -> None:
    # Live run options can change after a worker loaded `run`. Use the state
    # visible in this transaction, not that worker's stale snapshot (#937).
    current = state.get_run(con, run["id"])
    if enabled(current) and has_pr(state.get_task(con, run["id"], task_id)):
        state.enqueue(con, current, "pr_sync", {"task_id": task_id, "event": event, "ref": ref},
                      dedup_key=f"pr_sync:{run['id'][:8]}:{task_id}:{event}:{ref}", max_attempts=2)


# ------------------------------------------------------------------ git side

def advance_branch(run: dict, dispatch: dict, commit: str) -> None:
    """Make the task branch head the submitted revision (its parent is the
    worker's HEAD, so this is a fast-forward) and sync the worker's index."""
    wt = Path(dispatch["worktree"])
    if paths.git(wt, "rev-parse", "HEAD") != commit:
        paths.git(wt, "reset", "-q", commit)


def push(run: dict, dispatch: dict, *, commit: str = "HEAD", force: bool = False,
         expected: str | None = None) -> tuple[bool, str]:
    """Push `commit` (the reviewed revision, not whatever the worker made since) to the task branch.

    A forced push is leased to `expected`, the remote head the caller read: a
    bare `--force-with-lease` trusts a remote-tracking ref that a fetch may
    have refreshed, so a forced push without an explicit sha is refused."""
    if force and not expected:
        raise ValueError("a forced push needs the expected remote sha")
    branch = dispatch["branch"]
    run_id = run.get("id")
    if run_id:
        task_id = dispatch.get("task_id")
        # Land recovery can pass a synthesized dispatch without task_id.
        # Its exact run-prefixed Tn ref remains Office-owned, and a forced
        # update additionally requires a remote SHA lease.
        owned = (branch == f"office/{run_id[:8]}/{task_id}" if task_id
                 else bool(re.fullmatch(rf"office/{re.escape(run_id[:8])}/[TX][0-9]+", branch)))
        if not owned:
            return False, "refusing remote write to a branch not owned by this Office task"
        if force and not re.fullmatch(r"[0-9a-f]{40}", expected or ""):
            return False, "forced push must be pinned to a complete recorded remote SHA"
    args = ["git", "-C", dispatch["worktree"], "push", "origin", f"{commit}:refs/heads/{branch}"]
    if force:
        args.insert(4, f"--force-with-lease=refs/heads/{branch}:{expected}")
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return False, "push timed out after 120s"
    return proc.returncode == 0, (proc.stderr or proc.stdout).strip()


# ------------------------------------------------------------------ job

def _find(repo: str, branch: str) -> dict | None:
    proc = _gh(["pr", "list", "--head", branch, "--state", "open", "--json", "number,url,baseRefName,isDraft"], repo)
    if proc.returncode != 0:
        return None
    found = json.loads(proc.stdout or "[]")
    return found[0] if found else None


def _number(url: str) -> int | None:
    m = re.search(r"/pull/(\d+)", url or "")
    return int(m.group(1)) if m else None


def ensure_pr(con, run: dict, task: dict, dispatch: dict) -> dict:
    """Find or open the task's draft PR and keep its base and body current."""
    repo = run["repo_root"]
    ddir = paths.run_dir(run["id"]) / "dispatches" / dispatch["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    body_path = ddir / "pr-body.md"
    body_path.write_text(body(con, run, task, dispatch), encoding="utf-8")
    base = pr_base(con, run, task)
    found = _find(repo, dispatch["branch"])
    title = task_pr_title(run, task)
    if found is None:
        proc = _gh(["pr", "create", "--draft", "--base", base, "--head", dispatch["branch"],
                    "--title", title, "--body-file", str(body_path)], repo)
        if proc.returncode != 0:
            raise RuntimeError(f"gh pr create failed: {(proc.stderr or proc.stdout).strip()}"[:300])
        url = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
        found = {"number": _number(url), "url": url, "baseRefName": base, "isDraft": True}
    else:
        view = _gh(["pr", "view", str(found["number"]), "--json", "body,title"], repo)
        if view.returncode == 0:
            current = json.loads(view.stdout or "{}")
            old_body = current.get("body") or ""
            ownership_marker = f"<!-- office:pr run={run['id']} task={task['id']} -->"
            # Never adopt a manually managed PR just because it uses this
            # branch. Pre-marker Office bodies still carry the run ID and
            # managed BEGIN fence, so they can migrate on their next sync.
            owned = ownership_marker in old_body or (
                BEGIN in old_body and f"Office run `{run['id'][:8]}`" in old_body
            )
            if not owned:
                raise RuntimeError(f"PR #{found['number']} is not Office-managed for {task['id']}; not changing it")
            body_path.write_text(merge_body(old_body, body_path.read_text(encoding="utf-8")), encoding="utf-8")
            args = ["pr", "edit", str(found["number"]), "--body-file", str(body_path)]
            if found.get("baseRefName") != base:
                args += ["--base", base]
            if current.get("title") != title:
                args += ["--title", title]
            edited = _gh(args, repo)
            if edited.returncode != 0:
                raise RuntimeError(f"gh pr edit #{found['number']} failed: "
                                   f"{(edited.stderr or edited.stdout).strip()}"[:300])
        # If gh pr view is unavailable, link the task to the existing PR as
        # before, but do not edit remote title/body without ownership proof.
    pr = {k: v for k, v in (task.get("pr") or {}).items() if k != "push_refused"}
    pr.update(number=found["number"], url=found["url"], base=base, branch=dispatch["branch"])
    with db.transaction(con, run["id"]):
        state.update_task(con, run["id"], task["id"], pr=pr)
    if pr["number"] != (task.get("pr") or {}).get("number"):
        try:
            from office import dispatch
            dispatch.relabel_task_panes(run, task["id"])
        except Exception:  # a pane label is cosmetic
            pass
    return pr


def _comment(run: dict, pr: dict, text: str) -> None:
    _gh(["pr", "comment", str(pr["number"]), "--body", text], run["repo_root"])


def _gate_line(con, run: dict, task: dict, rev_id: str) -> str:
    rows = con.execute("SELECT kind, status, verdict FROM gates WHERE run_id=? AND task_id=? AND revision_id=? "
                       "ORDER BY created_at", (run["id"], task["id"], rev_id)).fetchall()
    label = {"checks": "checks", "code_review": "code review", "visual": "ui review"}
    return ", ".join(f"{label.get(r['kind'], r['kind'])} {r['verdict'] or r['status']}" for r in rows) or "no gates"


def job_pr_sync(con, run: dict, job: dict) -> dict:
    p = job["payload"]
    task = state.get_task(con, run["id"], p["task_id"])
    if not enabled(run) or task is None:
        return {"skipped": "prs disabled"}
    if not has_pr(task):
        return {"skipped": "no file scope, no PR"}
    try:
        return _sync(con, run, task, p["event"], p["ref"])
    except Exception as exc:  # GitHub trouble is a notice, never a lifecycle failure
        with db.transaction(con, run["id"]):
            state.emit(con, run, "pr.error", f"{task['id']} PR {p['event']}: {exc}"[:300], task_id=task["id"])
        return {"error": str(exc)[:300]}


def _refresh(con, run: dict, task: dict) -> None:
    """Rewrite the managed body of the task's open PR; never opens or reopens one."""
    pr = task.get("pr") or {}
    if not pr.get("number") or pr.get("merged"):
        return
    dispatch = state.get_dispatch(con, task["current_dispatch_id"])
    if _find(run["repo_root"], dispatch["branch"]) is not None:
        ensure_pr(con, run, task, dispatch)


def _safe_restack_push(con, run: dict, task: dict, dispatch: dict, rev: dict,
                       failure: str) -> tuple[bool, str]:
    """Recover an accepted task's non-fast-forward PR sync without touching shared branches (#538).

    This is only allowed for an Office-owned branch whose *current* remote tip
    is a revision already recorded for this same run/task. A literal remote SHA
    pins the lease, so a concurrent user update aborts the push rather than
    rewriting their work. Other failure types remain ordinary notices.
    """
    if not re.search(r"non-fast-forward|fetch first|rejected.*non.fast.forward", failure, re.I):
        return False, failure
    run_id, task_id = run.get("id") or "", task.get("id") or ""
    branch = dispatch.get("branch") or ""
    if not run_id or not task_id or branch != f"office/{run_id[:8]}/{task_id}":
        return False, "non-fast-forward: refusing to rewrite an unowned or shared branch"
    if task.get("current_revision_id") != rev["id"]:
        return False, "non-fast-forward: current revision moved; refusing stale PR update"
    known = {r[0] for r in con.execute(
        "SELECT commit_sha FROM revisions WHERE run_id=? AND task_id=? AND id!=?",
        (run_id, task_id, rev["id"])).fetchall()}
    if not known:
        return False, "non-fast-forward: no earlier task revision proves ownership of remote head"
    ref = f"refs/heads/{branch}"
    try:
        got = subprocess.run(["git", "-C", dispatch["worktree"], "ls-remote", "--heads", "origin", ref],
                             capture_output=True, text=True, encoding="utf-8", timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False, "non-fast-forward: could not verify remote task branch"
    if got.returncode != 0:
        return False, "non-fast-forward: could not verify remote task branch"
    sha = got.stdout.split()[0] if got.stdout.strip() else ""
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha not in known:
        return False, "non-fast-forward: remote tip is not a recorded previous task revision; refusing overwrite"
    return push(run, dispatch, commit=rev["commit_sha"], force=True, expected=sha)


def _publish(con, run: dict, task: dict, rev_id: str) -> tuple[dict, dict]:
    """Push the revision to its task branch and find or open the PR for it."""
    rev = con.execute("SELECT * FROM revisions WHERE id=?", (rev_id,)).fetchone()
    dispatch = state.get_dispatch(con, rev["dispatch_id"])
    ok, err = push(run, dispatch, commit=rev["commit_sha"])
    if not ok:
        ok, err = _safe_restack_push(con, run, task, dispatch, rev, err)
    if not ok:
        if any(reason in err for reason in (
                "no earlier task revision proves ownership of remote head",
                "remote tip is not a recorded previous task revision")):
            pr = {**(task.get("pr") or {}), "push_refused": {"revision": rev["id"],
                  "branch": dispatch["branch"], "reason": err}}
            with db.transaction(con, run["id"]):
                state.update_task(con, run["id"], task["id"], pr=pr)
        raise RuntimeError(f"push of {dispatch['branch']} failed: {err}"[:300])
    return rev, ensure_pr(con, run, task, dispatch)


def _sync(con, run: dict, task: dict, event: str, ref: str) -> dict:
    if event == "revision":
        rev, pr = _publish(con, run, task, ref)
        attempt = con.execute("SELECT COUNT(*) FROM revisions WHERE run_id=? AND task_id=?",
                              (run["id"], task["id"])).fetchone()[0]
        if attempt > 1:
            _comment(run, pr, f"office: revision {ref} pushed (attempt {attempt}, replaces attempt {attempt - 1})")
        if lane_repair.is_repair(task):
            for member in lane_repair.members(con, run, task):  # name the lane PR's number in their bodies
                _refresh(con, run, state.get_task(con, run["id"], member))
        return {"pr": pr["number"], "pushed": rev["commit_sha"]}
    if event == "covered":
        _refresh(con, run, task)
        return {"covered": ref}
    pr = task.get("pr") or {}
    if event == "accepted" and not pr.get("number"):
        pr = _publish(con, run, task, ref)[1]  # the revision sync has not recorded the PR yet
    if not pr.get("number"):
        return {"skipped": "no PR yet"}
    if event == "verdict":
        gate = con.execute("SELECT * FROM gates WHERE id=?", (ref,)).fetchone()
        kind = {"checks": "checks", "code_review": "code review", "visual": "ui review",
                "convergence_review": "convergence review"}.get(gate["kind"], gate["kind"])
        if gate["subject"] == "lane":
            # #337: one review of the composed lane, posted to each task PR in it.
            _comment(run, pr, f"office: lane {gate['scope']} {kind} {gate['verdict']} (round {gate['round']}"
                              + (", degraded orchestrator fallback" if gate["independence"] == "degraded-orchestrator"
                                 else "") + f") on {gate['revision_id']}")
            return {"commented": gate["verdict"]}
        _comment(run, pr, f"office: {kind} {gate['verdict']} on {gate['revision_id']} | gates: "
                          f"{_gate_line(con, run, task, gate['revision_id'])}")
        return {"commented": gate["verdict"]}
    if event == "accepted":
        if task["id"] in lane_repair.covered(con, run):
            return {"skipped": "lands through the lane PR"}
        ready = _gh(["pr", "ready", str(pr["number"])], run["repo_root"])
        if ready.returncode != 0:
            raise RuntimeError(f"gh pr ready failed: {(ready.stderr or ready.stdout).strip()}"[:300])
        _comment(run, pr, f"office: {task['id']} accepted on {ref}; ready for review")
        return {"ready": pr["number"]}
    return {"skipped": event}
