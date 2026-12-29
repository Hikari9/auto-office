"""`office land`: take accepted work as far as the user's end state says (3.2).

End states (plan requirements `end_state:`, the user's intake answer):
  ask      open PRs, then ask the user: merge, preview deploy, end to end, or stop.
  preview  deploy the verified integration to preview and verify it; PRs stay open.
  merge    merge the task PRs bottom-up.
  e2e      merge, deploy prod from the merged default branch, verify.

The approved plan carries the end state and deploy commands, so the plan
authorization is the authority for them. In `ask` mode the user's later answer
is recorded with `office land --merge|--preview|--e2e --quote "<words>"`.

Merging is bottom-up in the plan's order. A child PR is retargeted to the
default branch once its parent merged; when the repository forces squash or
rebase merges, the child is rebased onto the new base and force-pushed with
lease first. Required checks must pass before each merge, and a branch that
must be up to date is updated once. After the last merge the default branch's
tree is compared with the reviewed integration tree; if main moved meanwhile
the run checks re-run on it before any prod deploy.

A PR GitHub reports conflicting (`gh pr view --json mergeable,mergeStateStatus` says CONFLICTING or
DIRTY; not "not up to date", a draft or an unknown state) gets one recovery attempt (`_recover_conflicting`):
if the remote branch is still the recorded head, the PR merges with the default
branch without conflicts, and folding every open task onto it reproduces the
reviewed integration tree, one merge commit of the default branch is pushed to
the task branch (leased to the head just read) and the merge is retried once.
Anything else refuses with the reason and pushes nothing.

`office land --rebase` moves a run onto a default branch that moved after
`office start`: when every accepted revision still merges cleanly onto the
new head, integration re-composes there and re-runs the run checks plus an
independent integration review. A conflict refuses with the by-hand steps.

A run that pinned `rebase_carry` (#1719) carries its earlier approval onto the new base when the patch is identical
there and the checks pass (office.rebase_carry), and the land comment says so. A patch that differs a little gets one
review of only the difference. A conflict moves such a run onto the new base and reopens the first task that
conflicts, for its executor to resolve. A PR head made by update-branch gets an approval only after the carry proof.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import urllib.parse
from pathlib import Path

from office import (closeout, contract, db, gates, integration, lane_delta, lane_repair, paths, portable, prs, state,
                    storage_rules, verification_coverage)
from office.result import Result
from office.state import Refused, Usage
from office.util import now_iso, short

MODES = ("preview", "merge", "e2e")
PREVIEW_CLOSE_NEXT = closeout.DOCS_STEP + "office close (PRs stay open for the user to merge)"
CHECKS_TIMEOUT = int(os.environ.get("OFFICE_PR_CHECKS_TIMEOUT", "1800"))
# `gh pr checks` exits 1 both for a failing check and for a lookup GitHub did not answer (#772).
CHECKS_LOOKUP_FAILED = re.compile(r"rate limit|abuse detection|graphql:|http (?:429|5\d\d)|could not resolve host|"
                                  r"error connecting to|connection (?:reset|refused)|tls handshake|i/o timeout")


def end_state(con, run: dict) -> dict:
    frozen = state.current_requirements(con, run["id"])["frozen"]
    return {"mode": frozen.get("end_state") or "ask", "deploy": frozen.get("deploy") or {}}


def _require_executable_deploy(mode: str, deploy: dict) -> None:
    """Reject manual placeholders before merge, checkout or deploy execution (#662)."""
    from office import planfile
    keys = ("preview", "verify") if mode == "preview" else ("prod", "verify") if mode == "e2e" else ()
    for key in keys:
        cmd = deploy.get(key)
        if planfile.manual_deploy_placeholder(cmd):
            raise Refused("manual-deploy-command", f"deploy_{key} is a manual handoff, not a shell command: {cmd!r}",
                          preserved="nothing was merged or deployed",
                          next_step="amend requirements with a confirmed deploy command, or office close --handoff")


def land(con, run: dict, *, mode: str | None = None, quote: str | None = None, redeploy: bool = False,
         mark_deployed: bool = False) -> Result:
    if os.environ.get("OFFICE_DISPATCH_ID"):
        raise Refused("worker-cannot-land", "a worker cannot land the run")
    snap = _snapshot(con, run)
    commit = snap["commit"]
    if not commit:
        blockers = gates.close_blockers(con, run)
        raise Refused("not-ready", "nothing verified to land: " + ("; ".join(blockers[:3]) or "integration not accepted"),
                      next_step="office status")
    es = end_state(con, run)
    explicit_mode = bool(mode)
    if mode:
        if mode not in MODES:
            raise Usage("unknown-mode", f"land mode must be one of {', '.join(MODES)}")
        if not quote or len(re.sub(r"\s+", "", quote)) < 2:
            raise Usage("user-quote-required", "landing beyond PRs records the user's own words",
                        next_step=f'office land --{mode} --quote "<user\'s exact words>"')
    else:
        mode = es["mode"]
    # No user authorization or PR merge is recorded for a manual handoff.
    _require_executable_deploy(mode, es["deploy"])
    if explicit_mode and es["mode"] != mode:
        # An override (e.g. --merge over a saved e2e run) must not bypass the frozen end state's check.
        _require_executable_deploy(es["mode"], es["deploy"])
    if explicit_mode:
        _authorize(con, run, mode, quote)
    if mode == "ask":
        return _ask(con, run)
    if (redeploy or mark_deployed) and mode != "e2e":
        raise Usage("deploy-flag-needs-e2e", "--redeploy and --mark-deployed apply to a prod deploy (--e2e)")
    if redeploy and mark_deployed:
        raise Usage("deploy-flag-conflict", "--redeploy deploys again; --mark-deployed says it is already live; pick one")
    if mode in ("preview", "e2e") and not es["deploy"].get("preview" if mode == "preview" else "prod"):
        raise Refused("no-deploy-command", f"{mode} needs a confirmed deploy_{'preview' if mode == 'preview' else 'prod'} "
                      "command in the plan requirements", next_step='office amend requirements --quote "<words>" -- '
                      '"deploy_prod: <command>" (office land --detect proposes one)')
    with _land_lock(run):
        _require_unchanged(con, run, snap, "before landing")  # it may have moved while this land waited
        if mode == "preview":
            return _land_preview(con, run, snap, es["deploy"])
        return _land_merge(con, run, mode, snap, es["deploy"], redeploy=redeploy, mark_deployed=mark_deployed)


def _snapshot(con, run: dict) -> dict:
    """What a land merges and deploys: the accepted integration commit, the
    accepted revision of every task, and the integration gate verdicts on it."""
    commit = integration.final_commit(con, run)
    tasks = integration.accepted_set(con, run)
    gates_ = con.execute("SELECT id, kind, status, verdict FROM gates WHERE run_id=? AND subject='integration' "
                         "AND input_key=? ORDER BY id", (run["id"], f"integration:{commit}")).fetchall()
    if contract.is_convergence(run):
        # Lane and shared-scope reviews and waivers are part of what a land stands on.
        from office import convergence
        conv = convergence.receipt(con, run)
        gates_ = list(gates_) + [(s["id"], s["status"], s["commit"]) for s in conv["scopes"]] \
            + [(w["target"], w["by"]) for w in conv["waivers"]]
    return {"commit": commit,
            "accepted": sorted((t["id"], t["accepted_revision_id"]) for t in tasks or []) if tasks is not None else None,
            "gates": [tuple(g) for g in gates_]}


def _require_unchanged(con, run: dict, snap: dict, when: str, preserved: str = "nothing was merged or deployed") -> None:
    now = _snapshot(con, run)
    if now == snap:
        return
    what = [k for k in ("commit", "accepted", "gates") if now[k] != snap[k]]
    raise Refused("integration-changed", f"the integration this land read ({(snap['commit'] or '')[:12]}) changed {when}: "
                  + ", ".join({"commit": f"integration is now {(now['commit'] or 'not accepted')[:12]}",
                               "accepted": "the accepted tasks changed", "gates": "its gate verdicts changed"}[k]
                              for k in what),
                  preserved=preserved, next_step="office status, then office land again once integration is accepted")


@contextlib.contextmanager
def _land_lock(run: dict):
    """One `office land` per run at a time: two concurrent lands would both
    see no deploy record and both deploy. A flock dies with its process."""
    path = paths.run_dir(run["id"]) / "land.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            portable.lock_exclusive(fh, blocking=False)
        except OSError:
            raise Refused("land-running", f"another office land is running for run {short(run['id'])}",
                          preserved="the running land", next_step="wait for it to finish, then office land again")
        try:
            yield
        finally:
            portable.unlock(fh)


def _tree(repo: Path, commit: str) -> str:
    return paths.git(repo, "rev-parse", f"{commit}^{{tree}}")


def preview_delivered(run: dict, commit: str | None) -> bool:
    """A completed preview receipt only covers the currently accepted tree."""
    landing = run.get("landing") or {}
    tree = ((landing.get("deployed") or {}).get("preview") or {}).get("tree")
    if not (landing.get("delivered") and tree and commit):
        return False
    return paths.git(run["repo_root"], "rev-parse", f"{commit}^{{tree}}", check=False) == tree


def _land_preview(con, run: dict, snap: dict, deploy: dict) -> Result:
    res = Result(lines=_waivers(con, run))
    commit = snap["commit"]
    tree = _tree(Path(run["repo_root"]), commit)
    if _deployed(con, run, "preview", tree):
        res.add(f"preview already deployed from this tree ({tree[:12]}); skipped")
    else:
        # A checkout of its own: a compose may remove `_integration`, and another land may run its own deploy.
        with _deploy_checkout(run, commit, "deploy-preview", res=res) as (checkout, head, head_tree):
            _require_unchanged(con, run, snap, "before the preview deploy")
            _require_tree(head_tree, tree, "the accepted integration")
            _deploy(con, run, "preview", deploy, checkout, res, commit=head, tree=head_tree)
        _record_deployed(con, run, "preview", head, head_tree)
    _record(con, run, delivered=f"preview deployed from {commit[:12]}; PRs left open for review")
    res.next = _push_refusal_next(con, run) or PREVIEW_CLOSE_NEXT
    return res


def _land_merge(con, run: dict, mode: str, snap: dict, deploy: dict, *, redeploy: bool, mark_deployed: bool) -> Result:
    res = Result(lines=_waivers(con, run))
    if not prs.enabled(run) and not any(prs.has_pr(t) for t in integration.accepted_set(con, run) or []):
        # PRs are off and no accepted task has file scope: nothing to merge or deploy.
        res.add("nothing to merge: no accepted task has a PR (all have no file scope)")
        _record(con, run, delivered="no task PRs to merge")
        res.next = closeout.DOCS_STEP + "office close"
        return res
    commit = snap["commit"]
    repo = Path(run["repo_root"])
    landing = state.get_run(con, run["id"]).get("landing") or {}
    merged = landing.get("merged") or {}
    done = merged.get("commit")
    current = done and _landed_tree(repo, merged) == _tree(repo, commit)
    if done and not current:
        _require_landable_change(con, run, merged, commit)
        res.add(f"the run landed integration {(merged.get('integration_commit') or done)[:12]} at {done[:12]}; "
                f"the accepted integration is now {commit[:12]}: landing it")
    if mark_deployed and not current and _open_prs(con, run):
        # The operator vouches for a tree already on the default branch, never for one this land would merge.
        raise Usage("mark-deployed-open-prs", "--mark-deployed confirms a merged tree is live, but task PRs are still "
                    "open", next_step='office land --e2e --quote "<words>" (merges, then deploys)')
    if current and mark_deployed:
        _record_deployed(con, run, "prod", done, _tree(repo, done), by="operator-confirmed")
    if current and not redeploy and (mode != "e2e" or _deployed(con, run, "prod", _tree(repo, done))):
        res.add(f"already landed at {done[:12]}; merge and deploy steps skipped")
        if failed_post := post_preexisting(con, run, prs.settings(con, run)["base_branch"]):
            res.add(failed_post)
        _close_issue(con, run, done, res)
        res.next = closeout.DOCS_STEP + "office close"
        return res
    if mode == "e2e" and not (redeploy or mark_deployed):
        # Before any merge: a prod state Office cannot read refuses here, with nothing changed.
        _require_deploy_proof(con, run, _tree(repo, done) if current else _tree(repo, commit))
    # Integration PASS alone proves only the checks the plan requested. In a
    # repository that expressly deselects pytest tiers without --all, do not
    # merge any task PR based on a partial selection (#563).
    _require_run_coverage(run, commit, con=con)
    _require_head_approvals(con, run)
    if lane_repair.repairs(con, run) and (s := prs.settings(con, run)).get("enabled"):
        prove_lane_prs(con, run, method=s["merge_method"], base=s["base_branch"], integrated=commit)
    _require_clean_merges(con, run)
    before = _merge_all(con, run, res)
    before = landing.get("rollback") or before  # a rerun's `before` already holds the merges
    _record(con, run, rollback=before)
    main = _verify_main(con, run, commit, res)
    checked = _tree(repo, main)
    if mode == "e2e":
        tree = _tree(repo, main)
        if not redeploy and _deployed(con, run, "prod", tree):
            res.add(f"prod already deployed from this tree ({tree[:12]}); skipped")
        elif mark_deployed:
            _record_deployed(con, run, "prod", main, tree, by="operator-confirmed")
            res.add(f"prod recorded as live at {main[:12]} on the operator's word; not deployed")
        else:
            if not redeploy:
                _require_deploy_proof(con, run, tree)
            with _deploy_checkout(run, main, "deploy-prod", res=res) as (checkout, head, head_tree):
                _require_unchanged(con, run, snap, "before the prod deploy",
                                   preserved=f"the merges; nothing was deployed; rollback target {before[:12]}")
                # The tree _verify_main accepted: the reviewed integration tree, or main's re-checked tree.
                _require_tree(head_tree, checked, "the tree the run checks ran on")
                _deploy(con, run, "prod", deploy, checkout, res, rollback=before, commit=head, tree=head_tree)
            _record_deployed(con, run, "prod", head, head_tree, by="redeploy" if redeploy else None)
    _close_issue(con, run, main, res)
    _record(con, run, merged={"commit": main, "integration_commit": commit, "rollback": before, "at": now_iso()})
    res.next = closeout.DOCS_STEP + "office close"
    return res


def _require_clean_merges(con, run: dict) -> None:
    """Before any merge of this land: every open task PR still merges with a default branch that moved during the run
    (#1624). A conflict found after some PRs are merged leaves a half-landed run that `office land --rebase` refuses."""
    s = prs.settings(con, run)
    if not s.get("enabled"):
        return
    merged = {t["id"] for t in integration.accepted_set(con, run) or [] if (t.get("pr") or {}).get("merged")}
    base, repo = s["base_branch"], Path(run["repo_root"])
    if (fetched := _git(repo, "fetch", "-q", "origin", base)).returncode != 0:
        raise Refused("fetch-failed", f"cannot read {base} from origin to check the task PRs against it: "
                      f"{fetched.stderr.strip()[:160]}; nothing {'more ' if merged else ''}was merged",
                      preserved="every task PR and the accepted integration", next_step="office land, once origin answers")
    tip = paths.git(repo, "rev-parse", f"origin/{base}")
    if _git(repo, "merge-base", "--is-ancestor", tip, integration.compose_base(run)).returncode == 0:
        return
    tasks = [t for t in integration._topo(_landing_tasks(con, run)) if prs.has_pr(t)]
    commits = {t["id"]: _accepted_commit(con, t) for t in tasks}

    def still_open(done: set[str]) -> list[tuple[str, str]]:
        # A squashed or rebased parent conflicts here with its own child, which the merge loop restacks: only the tasks
        # that do not hold a merged one are tried then.
        gone = [commits[d] for d in done if d in commits] if s["merge_method"] != "merge" else []
        return [(tid, commit) for tid, commit in commits.items() if tid not in done
                and not any(_git(repo, "merge-base", "--is-ancestor", g, commit).returncode == 0 for g in gone)]

    try:
        _, conflict = _fold(repo, run, tip, still_open(merged))
    except Refused:
        if _git(repo, "merge-tree", "--write-tree", tip, tip).returncode == 0:
            raise
        return  # git is too old to try it: the merges themselves decide, as before
    if conflict is None:
        return
    adopted = {t["id"] for t in tasks if t["id"] not in merged and (t.get("pr") or {}).get("number")
               and (_view_pr(run, t["pr"]["number"]) or {}).get("state") == "MERGED"}
    if adopted:  # merged outside Office: the merge loop adopts it, and only the others can still conflict
        merged |= adopted
        _, conflict = _fold(repo, run, tip, still_open(merged))
        if conflict is None:
            return
    uid, files = conflict
    raise Refused("merge-conflict", f"{base} moved to {tip[:12]} during the run and {uid} conflicts with it on "
                  f"{', '.join(files) or 'files'}; nothing {'more ' if merged else ''}was merged",
                  preserved="every task PR and the accepted integration",
                  next_step=COMPOSE_BY_HAND.format(base=base) if merged else "office land --rebase" + (f" (reopens {uid} to resolve it on the new base)"
                                                      if contract.has_rebase_carry(run) else
                                                      f"; if that refuses, {COMPOSE_BY_HAND.format(base=base)}"))


def _require_tree(deployed: str, expected: str, what: str) -> None:
    if deployed != expected:
        raise Refused("deploy-tree-mismatch", f"the deploy checkout's tree {deployed[:12]} is not {what} ({expected[:12]})",
                      preserved="nothing was deployed", next_step="office status, then office land again")


def _landed_tree(repo: Path, merged: dict) -> str:
    """The integration tree a merge record covers. A record from an older Office
    names only the merged default-branch commit, whose tree matches the
    integration unless the branch moved meanwhile; then the trees differ and
    the record reads as covering some other integration (the safe side)."""
    return _tree(repo, merged.get("integration_commit") or merged["commit"])


def _landing_tasks(con, run: dict) -> list[dict]:
    """The accepted tasks that land through their own PR: every one except a repaired lane's members (#1719)."""
    covered = lane_repair.covered(con, run)
    return [t for t in integration.accepted_set(con, run) or [] if t["id"] not in covered]


def _open_prs(con, run: dict) -> list[str]:
    return [t["id"] for t in _landing_tasks(con, run)
            if not (state.get_task(con, run["id"], t["id"]).get("pr") or {}).get("merged")]


def _require_landable_change(con, run: dict, merged: dict, commit: str) -> None:
    """The integration moved after the run landed. `office land` can only land
    the difference through task PRs that are still open."""
    if _open_prs(con, run):
        return
    legacy = not merged.get("integration_commit")
    raise Refused("landed-mismatch",
                  f"run {short(run['id'])} landed at {merged['commit'][:12]}, but the accepted integration is now "
                  f"{commit[:12]} with a different tree, and every task PR is already merged, so office land has nothing "
                  "left to merge it with" + (" (the landing record predates integration tracking: the default branch may "
                                             "simply have moved after the merge)" if legacy else ""),
                  preserved="the merges, the deploy record, and the accepted integration",
                  next_step=("office close if the default branch already holds this work; otherwise " if legacy else "")
                  + "open a PR with the difference, merge it, then office close --landed-externally <PR>")


def _require_deploy_proof(con, run: dict, tree: str) -> None:
    """Refuse when Office cannot tell whether `tree` is already live in prod.

    Only a `deployed.prod` record naming the exact tree proves a deploy, and the
    caller has checked that one is absent. The latest successful prod deploy
    event decides the rest: none, or one of another tree, means this tree never
    went out and the normal path deploys it. An event from an older Office names
    no tree, so it is never credited to any tree. An event naming this tree with
    no verified record after it, or a start with no result, means a land died
    mid-deploy. A failed verify after it was reported; deploying again is its retry."""
    if _deployed(con, run, "prod", tree):
        return
    last, failed_after, started = None, False, None
    for row in con.execute("SELECT kind, payload_json FROM events WHERE run_id=? AND kind IN "
                           "('land.deploy.start','land.deploy','land.verify') ORDER BY seq", (run["id"],)).fetchall():
        payload = json.loads(row["payload_json"] or "{}")
        if payload.get("target") != "prod":
            continue
        if row["kind"] == "land.deploy.start":
            started = payload
        elif row["kind"] == "land.deploy":
            started = None
            if payload.get("exit") == 0:
                last, failed_after = payload, False
        elif payload.get("exit") not in (0, None) and last is not None:
            failed_after = True
    if started is not None and started.get("tree") == tree:
        why = "a prod deploy of this tree started and never reported its result (the land was killed mid-deploy)"
    elif last is None:
        return
    elif not last.get("tree"):
        why = "an earlier prod deploy (recorded before Office named deployed trees) may or may not be this tree"
    elif last["tree"] == tree and not failed_after:
        why = "a prod deploy of this tree ran but no verified finish was recorded (the land stopped mid-deploy)"
    else:
        return
    raise Refused("deploy-unproven", f"run {short(run['id'])}: no deploy record names tree {tree[:12]}; {why}",
                  preserved="the merges and the earlier deploy record",
                  next_step='office land --e2e --redeploy --quote "<words>" (deploy this tree) | '
                            'office land --e2e --mark-deployed --quote "<words>" (it is already live)')


@contextlib.contextmanager
def _deploy_checkout(run: dict, commit: str, name: str, *, res: Result | None = None):
    """A detached checkout of `commit` at a path unique to this invocation,
    removed after rollback output is preserved. Yields (path, commit and tree),
    which is what the deployed record names."""
    import uuid
    checkout = gates.detached_checkout(run, commit, f"{name}-{uuid.uuid4().hex[:8]}", purpose="deploy")
    primary = None
    try:
        head = paths.git(checkout, "rev-parse", "HEAD")
        head_tree = paths.git(checkout, "rev-parse", "HEAD^{tree}")
        if head != commit:
            raise Refused("checkout-mismatch", f"the deploy checkout holds {head[:12]}, not {commit[:12]}",
                          preserved="nothing was deployed", next_step="office land again")
        yield checkout, head, head_tree
    except BaseException as exc:
        primary = exc
        raise
    finally:
        from office import deploy_artifacts
        try:
            archive = deploy_artifacts.preserve(run, checkout)
        except (OSError, ValueError) as exc:
            detail = f"deploy checkout {checkout} kept: rollback output could not be archived ({exc})"
            if primary is None:
                raise Refused("deploy-artifacts-unpreserved", detail, preserved="the checkout and all rollback files",
                              next_step="make the archive storage writable, then retry office close; do not delete the checkout") from exc
            if isinstance(primary, state.OfficeError):
                primary.preserved = f"{primary.preserved}; {detail}" if primary.preserved else detail
            else:
                primary.add_note(detail)
        else:
            if archive:
                detail = f"rollback output preserved: {archive['archive']} ({len(archive['files'])} files; manifest.json)"
                if res is not None:
                    res.add(detail)
                if isinstance(primary, state.OfficeError):
                    primary.preserved = f"{primary.preserved}; {detail}" if primary.preserved else detail
                for log in (paths.run_dir(run["id"]) / "deploys").glob(f"{name.removeprefix('deploy-')}-*.log"):
                    try:
                        with log.open("a", encoding="utf-8") as fh:
                            fh.write(f"\n# {detail}\n")
                    except OSError as exc:
                        warning = f"could not annotate {log}: {exc}; {detail}"
                        if res is not None:
                            res.notices.append(warning)
                        if isinstance(primary, state.OfficeError):
                            primary.preserved = f"{primary.preserved}; {warning}"
                        elif primary is not None:
                            primary.add_note(warning)
                        elif res is None:
                            import warnings
                            warnings.warn(warning, RuntimeWarning)
            gates.remove_checkout(run, checkout)


def _deployed(con, run: dict, target: str, tree: str) -> bool:
    """Whether this tree already went out (and verified) to `target`: a land
    run again after it must not deploy the same tree twice."""
    landing = state.get_run(con, run["id"]).get("landing") or {}
    return ((landing.get("deployed") or {}).get(target) or {}).get("tree") == tree


def _record_deployed(con, run: dict, target: str, commit: str, tree: str, by: str | None = None) -> None:
    with db.transaction(con, run["id"], rules=(storage_rules.REPOSITORY,)):
        landing = dict(state.get_run(con, run["id"]).get("landing") or {})
        rec = {"commit": commit, "tree": tree, "at": now_iso(), **({"by": by} if by else {})}
        landing["deployed"] = {**(landing.get("deployed") or {}), target: rec}
        state.update_run(con, run["id"], landing=landing)


# ------------------------------------------------------------------ rebase

COMPOSE_BY_HAND = ("compose by hand: start a scratch worktree from origin/{base}; merge the accepted task "
                   "revisions in dependency order (they may be merge commits, so do not blindly cherry-pick); "
                   "repair conflicts or duplicates, compare the final tree to the reviewed integration and "
                   "have an independent review of any changed resolution; run the complete test suite, open one PR, close "
                   "the task PRs as superseded, then office close --abandon \"landed as #<N>\"")


def rebase(con, run: dict) -> Result:
    if os.environ.get("OFFICE_DISPATCH_ID"):
        raise Refused("worker-cannot-land", "a worker cannot rebase the run")
    tasks = integration.accepted_set(con, run)
    if tasks is None:
        raise Refused("not-ready", "rebase needs every task accepted", next_step="office status")
    # The land lock keeps a rebase from moving the integration under a running land;
    # the worktree lock is held until the next compose is queued.
    with _land_lock(run), integration.worktree_lock(run):
        res = _rebase_locked(con, run, tasks)
    from office import jobs
    jobs.kick(con, run["id"])
    return res


def job_auto_rebase(con, run: dict, job: dict) -> dict:
    """Integration checks failed on a base the default branch has moved past:
    rebase onto the new head and re-check, as `office land --rebase` would. The
    integrate job that queued this may still hold its claim, so wait it out. A
    refusal (conflict, divergence) leaves the integration blocked with the
    reason and every accepted revision kept."""
    import time
    deadline = time.time() + integration.LOCK_WAIT_SECONDS
    while integration.live_integrate_pids(con, run) and time.time() < deadline:
        time.sleep(1.0)
    run = state.get_run(con, run["id"])

    def block(detail: str, summary: str) -> None:
        # A manual `office land --rebase` that raced this job has already queued
        # the next compose: that integration owns the status, so leave it.
        from office import rebase_carry
        with db.transaction(con, run["id"]):
            if con.execute("SELECT 1 FROM outbox WHERE run_id=? AND kind='integrate' AND status IN ('queued','claimed')",
                           (run["id"],)).fetchone():
                return
            rebase_carry.rebase_refused(con, run, detail)
            integration._set_integration(con, run, status="blocked", detail=detail)
            state.emit(con, run, "integration.failed", summary)

    try:
        tasks = integration.accepted_set(con, run)
        if tasks is None:
            raise Refused("not-ready", "a task was reopened after integration ran; nothing to rebase yet")
        # Not rebase(): a job spawned from a worker's command inherits its
        # OFFICE_DISPATCH_ID, and this is the runtime's own step, not the worker's.
        with _land_lock(run), integration.worktree_lock(run, wait=60.0):
            res = _rebase_locked(con, run, tasks)
    except Refused as exc:
        block(f"automatic rebase refused ({exc.category}): {exc.message[:160]}",
              f"INTEGRATION automatic rebase refused: {exc.message[:140]}"
              + (f"; next: {exc.next_step}" if exc.next_step else ""))
        return {"refused": exc.category}
    except Exception as exc:
        # The job fails after its one attempt; without this the integration
        # would read "pending" with nothing queued, and office resume skips it.
        block(f"automatic rebase failed: {str(exc)[:160]}; office land --rebase retries it",
              f"INTEGRATION automatic rebase failed: {str(exc)[:140]}")
        raise
    if integration.compose_base(state.get_run(con, run["id"])) == integration.compose_base(run):
        # Nothing moved after all (a reset or a racing land): the failure stands.
        block(f"run checks failed; {res.lines[0] if res.lines else 'nothing to rebase onto'}",
              "INTEGRATION checks failed and there was nothing to rebase onto")
        return {"rebased": False, "lines": res.lines}
    from office import jobs
    jobs.kick(con, run["id"])
    return {"rebased": True, "lines": res.lines}


def _rebase_locked(con, run: dict, tasks: list[dict]) -> Result:
    integration.refuse_if_integrating(con, run)  # an older patch's integrate job holds no flock
    base = prs.settings(con, run).get("base_branch") or "main"
    if any((t.get("pr") or {}).get("merged") for t in tasks):
        raise Refused("already-merging", "some task PRs are merged; office land restacks the rest itself",
                      next_step="office land (merges the rest; a PR GitHub reports conflicting is recovered when it "
                                "provably composes to the reviewed tree, else it refuses with by-hand steps)")
    repo = Path(run["repo_root"])
    if _git(repo, "fetch", "-q", "origin", base).returncode != 0:
        raise Refused("fetch-failed", f"could not fetch origin/{base}")
    new, old = paths.git(repo, "rev-parse", f"origin/{base}"), integration.compose_base(run)
    if _git(repo, "merge-base", "--is-ancestor", new, old).returncode == 0:
        return Result(lines=[f"already on origin/{base} {new[:12]}; nothing to rebase"], next="office land")
    if _git(repo, "merge-base", "--is-ancestor", old, new).returncode != 0:
        raise Refused("base-diverged", f"origin/{base} {new[:12]} does not contain the run base {old[:12]}",
                      next_step=COMPOSE_BY_HAND.format(base=base))
    conflict = None
    revisions = {t["id"]: t["accepted_revision_id"] for t in tasks}
    if contract.has_rebase_carry(run) or lane_repair.repairs(con, run):
        from office import convergence
        trial = convergence._compose(con, run, {"id": "rebase-trial", "tasks": list(revisions)}, base=new,
                                     detached="rebase-trial")
        # A lane repair's conflict reopens the repair in every run that has one; a member's only in a pinned run.
        if trial.get("task") and (contract.has_rebase_carry(run)
                                  or lane_repair.is_repair(state.get_task(con, run["id"], trial["task"]))):
            from office import rebase_carry
            conflict = rebase_carry.conflict_on(con, run, trial, new)
        elif trial["status"] != "composed":
            raise Refused("rebase-conflict", f"cannot compose onto origin/{base} {new[:12]}: {trial['detail']}",
                          preserved="the run, its PRs, and its accepted integration",
                          next_step=COMPOSE_BY_HAND.format(base=base))
    else:
        checkout = gates.detached_checkout(run, new, "rebase-trial", purpose="rebase-trial")
        try:
            genv = dict(os.environ, **paths.commit_identity_env(repo))
            for t in tasks:
                commit = con.execute("SELECT commit_sha FROM revisions WHERE id=?",
                                     (t["accepted_revision_id"],)).fetchone()[0]
                proc = subprocess.run(["git", "-C", str(checkout), "merge", "--no-ff", "--no-edit", commit],
                                      capture_output=True, text=True, encoding="utf-8", env=genv)
                if proc.returncode != 0:
                    files = paths.git(checkout, "diff", "--name-only", "--diff-filter=U", check=False).replace("\n", ", ")
                    raise Refused("rebase-conflict",
                                  f"{t['id']} conflicts with origin/{base} {new[:12]} on {files or 'files'}",
                                  preserved="the run, its PRs, and its accepted integration",
                                  next_step=COMPOSE_BY_HAND.format(base=base))
        finally:
            gates.remove_checkout(run, checkout)
    # One transaction: the new base is never recorded without the work it needs, queued or reopened.
    with db.transaction(con, run["id"], rules=(storage_rules.REPOSITORY,)):
        _record(con, run, rebase={"from": old, "onto": new, "at": now_iso()})
        run = state.get_run(con, run["id"])
        integration._set_integration(con, run, status="pending", detail=f"rebasing onto {new[:12]}")
        state.emit(con, run, "integration.rebase", f"rebased onto origin/{base} {new[:12]}; "
                   + (f"{conflict['task']} reopened for its conflict" if conflict else "integration re-check queued"))
        if conflict:
            if {t["id"]: t["accepted_revision_id"] for t in integration.accepted_set(con, run) or []} != revisions:
                raise Refused("state-changed", "the accepted tasks changed during the rebase", next_step="office status")
            rebase_carry.reopen_conflict(con, run, conflict)
        elif contract.is_convergence(run):
            # The rebase is a shared composition boundary (S-rebase): reviewed once, then integration.
            from office import convergence
            convergence.requeue_all(con, run)
        else:
            integration.retrigger(con, run)
    if conflict:
        from office import rerun
        tid = conflict["task"]
        return Result(lines=[f"{tid} conflicts with origin/{base} {new[:12]} on {', '.join(conflict['files']) or 'files'}",
                             f"the run moved onto that base and {tid} is reopened to resolve it; another accepted task "
                             "reopens only when its new revision makes it stale"],
                      next=rerun.recovery_hint(con, run, tid))
    review = ("an identical patch carries the earlier approval once the checks pass, else one review of the rebase "
              "scope (S-rebase), of only the difference while it is small" if contract.has_rebase_carry(run)
              else "one review of the rebase scope (S-rebase)" if contract.is_convergence(run)
              else "an integration review")
    return Result(lines=[f"every accepted task merges cleanly onto origin/{base} {new[:12]}",
                         "integration re-composes there and re-runs the run checks and " + review],
                  next="office status (then office land once integration is accepted)")


# ------------------------------------------------------------------ ask

def _waivers(con, run: dict) -> list[str]:
    from office import convergence
    return convergence.waiver_lines(con, run)


def _ask(con, run: dict) -> Result:
    lines = _waivers(con, run) + ["integration verified; the task PRs are ready:"]
    commit = integration.final_commit(con, run)
    coverage = verification_coverage.audit(
        Path(run["repo_root"]), commit,
        list((run.get("landing") or {}).get("run_checks") or []),
        verified_commands=verification_coverage.attested_checks(con, run, commit)) if commit else None
    if coverage and coverage[0] == verification_coverage.SCOPED:
        lines.append("SCOPED PR TESTS VERIFIED; full suite not run (see #854).")
    if coverage and coverage[0] == verification_coverage.PARTIAL:
        lines.append(f"FULL SUITE NOT VERIFIED: {coverage[1]}. Office will refuse merge until full-tier integration checks pass.")
    covered = lane_repair.covered(con, run)
    for t in integration._topo(integration.accepted_set(con, run) or []):
        if not prs.has_pr(t) or t["id"] in covered:
            continue
        pr = t.get("pr") or {}
        members = [m for m, repair in covered.items() if repair == t["id"]]
        lines.append(f"  {t['id']} {pr.get('url') or '(no PR: ' + _pr_reason(run) + ')'}"
                     + (f" (lane PR: lands {', '.join(members)})" if members else ""))
    return Result(lines=lines, next=_push_refusal_next(con, run) or
                  'ask the user (native question tool): merge | preview deploy | merge + prod | stop; '
                  'then office land --merge|--preview|--e2e --quote "<words>", or office close --handoff <pr-url>')


def _push_refusal_next(con, run: dict) -> str | None:
    for task in _landing_tasks(con, run):
        recovery = prs.push_refusal_next(task)
        if recovery:
            return recovery
    return None


def _pr_reason(run: dict) -> str:
    return ((run.get("landing") or {}).get("prs") or {}).get("reason") or "PRs off"


def _authorize(con, run: dict, mode: str, quote: str) -> None:
    import uuid
    from office.util import dumps
    kinds = {"preview": ["deploy"], "merge": ["merge"], "e2e": ["merge", "deploy"]}[mode]
    with db.transaction(con, run["id"]):
        for kind in kinds:
            con.execute("INSERT INTO authorizations(id, run_id, kind, target, requirements_version, envelope_json, "
                        "authorized_by, quote, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        ("Z" + uuid.uuid4().hex[:8], run["id"], kind, f"land:{mode}", run["requirements_version"],
                         dumps(run.get("envelope") or []), "user", quote.strip(), now_iso()))
        state.emit(con, run, "authority.land", f"user authorized land {mode}", audience="runtime")


# ------------------------------------------------------------------ merge

def _gh(run: dict, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], cwd=run["repo_root"], capture_output=True, text=True, timeout=timeout)


def _git(cwd, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8", env=env)


def _accepted_commit(con, task: dict) -> str:
    row = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (task["accepted_revision_id"],)).fetchone()
    if row is None:
        raise Refused("no-accepted-revision", f"{task['id']} has no accepted revision to land", next_step="office status")
    return row[0]


# A branch-policy refusal also says "not mergeable", but no conflict is behind it: rewriting the branch cannot help.
NOT_MERGEABLE = re.compile(r"cannot be cleanly created|not mergeable(?!: the base branch policy)", re.I)


def _github_conflicting(run: dict, number: int) -> bool:
    """GitHub itself reports the PR has a merge conflict (`mergeable` CONFLICTING or `mergeStateStatus` DIRTY).
    Not "not up to date" (BEHIND), a draft, an unknown or still-computing state, or a policy block: no conflict is
    behind those, so rewriting the branch cannot help. An unreadable answer is not a conflict."""
    try:
        proc = _gh(run, "pr", "view", str(number), "--json", "mergeable,mergeStateStatus")
        info = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
    except (subprocess.SubprocessError, ValueError):
        return False
    return isinstance(info, dict) and (info.get("mergeable") == "CONFLICTING" or info.get("mergeStateStatus") == "DIRTY")


def _require_run_coverage(run: dict, commit: str, *, con=None) -> None:
    checks = list((run.get("landing") or {}).get("run_checks") or [])
    coverage = verification_coverage.audit(Path(run["repo_root"]), commit, checks,
                                            verified_commands=verification_coverage.attested_checks(con, run, commit)
                                            if con is not None else None)
    if coverage and coverage[0] == verification_coverage.PARTIAL:
        raise Refused("integration-coverage-incomplete",
                      f"integration checks are insufficient for landing: {coverage[1]}; "
                      f"declared run-level checks: {checks or ['none']}",
                      preserved="no additional task PRs were merged by this attempt",
                      next_step="amend the plan's run-level checks: to scripts/validate.sh --pr "
                                "(targeted) or scripts/validate.sh (full), re-run integration verification "
                                "against the same composed commit, then office land")



APPROVAL_PREFIX = "REVIEW: APPROVED head "
REVIEW_STATUS = "independent-review"  # the commit status a repository can require on its default branch
_RULES_REFUSED = re.compile(r"polic(y|ies)|required status|rule violation|independent-review", re.I)
_REVIEW_KINDS = {"code_review": "code review", "convergence_review": "convergence review"}


def _approving_review(con, run: dict, task_id: str) -> dict | None:
    """The review gate that approved exactly what this task lands, else None.

    Convergence-v1: an APPROVED lane scope that contains the task and whose key still matches its
    tasks' accepted revisions; the gate is that scope's passing convergence review of the approved
    composition. A waived, stale or unrelated scope never counts. Otherwise (v3.1 runs): a passing
    code review of the task's accepted revision itself."""
    from office import convergence
    task = state.get_task(con, run["id"], task_id) or {}
    rev = task.get("accepted_revision_id")
    if not rev:
        return None
    fresh = state.get_run(con, run["id"]) or run
    try:
        scopes = [s for s in convergence.all_scopes(con, fresh) if task_id in (s.get("tasks") or [])]
    except Exception:  # a run without convergence scopes (v3.1)
        scopes = []
    for scope in scopes:
        st = convergence.scope_state(fresh, scope["id"])
        # A lane that converged on a waiver of another gate (the visual review) still counts when its
        # convergence review itself approved: the waiver covers only the gate it names (#1615).
        if st.get("status") not in ("approved", "waived") or st.get("key") != convergence._key(con, fresh, scope):
            continue
        commits = [c for c in (st.get("commit"), (st.get("approved") or {}).get("commit")) if c]
        for commit in dict.fromkeys(commits):
            # Only the latest convergence review of this composition counts: an earlier PASS never stands in for a
            # later RECHECK on the same commit that was then waived.
            latest = convergence._latest(con, fresh, scope["id"], commit).get("convergence_review")
            passed = [latest] if latest and latest["status"] == "done" and latest["verdict"] in ("PASS", "APPROVED") \
                and not convergence.waiver_for(con, fresh, scope["id"], "convergence_review", commit) else []
            if passed:
                prefix = scope["id"] + ":"
                kinds = dict.fromkeys(
                    r["target"][len(prefix):].split("@", 1)[0]
                    for r in con.execute("SELECT target FROM authorizations WHERE run_id=? AND kind='waiver' "
                                         "AND revoked_at IS NULL AND substr(target, 1, ?)=?",
                                         (run["id"], len(prefix), prefix)))
                kinds.pop("convergence_review", None)
                waivers = [w for k in kinds if (w := convergence.waiver_for(con, fresh, scope["id"], k, commit))]
                return {**dict(passed[-1]), "waivers": waivers} if waivers else passed[-1]
    if scopes:
        return None  # a convergence lane is approved only by its own lane review, never a task-level code review
    return con.execute("SELECT * FROM gates WHERE run_id=? AND task_id=? AND revision_id=? AND kind='code_review' "
                       "AND status='done' AND verdict IN ('PASS','APPROVED') "
                       "ORDER BY COALESCE(finished_at, created_at) DESC LIMIT 1", (run["id"], task_id, rev)).fetchone()


def _waived_without_review(con, run: dict, task_id: str) -> str | None:
    """The current lane of `task_id` that converged on a waiver with no approving convergence review, else None.

    Such a lane has no review Office can post as the PR's head approval, so land refuses it (#1615)."""
    from office import convergence
    if _approving_review(con, run, task_id) is not None:
        return None
    fresh = state.get_run(con, run["id"]) or run
    try:
        scopes = [s for s in convergence.all_scopes(con, fresh) if task_id in (s.get("tasks") or [])]
    except Exception:  # a run without convergence scopes (v3.1)
        return None
    for scope in scopes:
        st = convergence.scope_state(fresh, scope["id"])
        if st.get("status") == "waived" and st.get("key") == convergence._key(con, fresh, scope):
            return scope["id"]
    return None


def _no_review_refusal(task_id: str, scope_id: str, number=None) -> Refused:
    pr = f" #{number}" if number else ""
    return Refused("no-approving-review",
                   f"{task_id}{pr}: lane {scope_id} converged on a waiver and has no APPROVED code review of its "
                   "accepted head, so Office has no REVIEW: APPROVED head <sha> to post; not merging",
                   preserved="no merge by this step",
                   next_step=f'office decide {scope_id} review --quote "<user\'s words>" for an independent code review, '
                             "then office land again")


def _require_head_approvals(con, run: dict) -> None:
    """Before the first merge: every unmerged task PR must have a review Office can post as its head approval."""
    for t in _landing_tasks(con, run):
        t = state.get_task(con, run["id"], t["id"]) or t
        if not prs.has_pr(t) or (t.get("pr") or {}).get("merged"):
            continue
        if scope_id := _waived_without_review(con, run, t["id"]):
            raise _no_review_refusal(t["id"], scope_id, (t.get("pr") or {}).get("number"))


def _pr_head(run: dict, number: int) -> str | None:
    proc = _gh(run, "pr", "view", str(number), "--json", "headRefOid")
    if proc.returncode != 0:
        return None
    try:
        sha = json.loads(proc.stdout or "{}").get("headRefOid") or ""
    except (ValueError, AttributeError):
        return None
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


def _post_approval(con, run: dict, task: dict, pr: dict, head: str | None, base: str, res: Result,
                   gh=None, carried: dict | None = None) -> str | None:
    """Post "REVIEW: APPROVED head <sha>" on the PR that lands on the default branch, before it merges, and set the
    commit status `independent-review` on that head. Returns why the status was not set, else None.

    Office's own review is the PR's one independent review, so the landing PR needs no separate /review.
    The comment names the exact head the merge is pinned to (--match-head-commit). No approving review
    gate for the task's accepted revision (a waived or stale review) means no comment: Office never claims
    a review it does not hold. A head Office cannot read refuses: nothing merges unpinned."""
    if not head:
        raise Refused("pr-head-unknown", f"could not read the head of #{pr['number']}; not merging unpinned",
                      preserved="no merge by this step", next_step="office land again")
    gh = gh or (lambda *args: _gh(run, *args))
    gate = _approving_review(con, run, task["id"])
    if gate is None and (scope_id := _waived_without_review(con, run, task["id"])):
        raise _no_review_refusal(task["id"], scope_id, pr["number"])
    if gate is None:
        with db.transaction(con, run["id"]):
            state.emit(con, run, "pr.no_approval_comment",
                       f"{task['id']} #{pr['number']}: no approving Office review gate; "
                       "no REVIEW: APPROVED comment posted", task_id=task["id"])
        return "no Office review approved it"
    line = APPROVAL_PREFIX + head
    kind = _REVIEW_KINDS.get(gate["kind"], gate["kind"])
    difference, moved, moved_waivers, newer = None, None, [], ""
    if contract.has_rebase_carry(run):
        from office import rebase_carry
        moved_waivers = rebase_carry.visual_waivers(con, run, task["id"])
        proof, reviewed_base = carried, integration.compose_base(run)
        # #1719: a proven update-branch head states what ran on the reviewed base as any head does, and adds that
        # it sits on a newer one. An unmoved composition had no review of its own: the proof is all there is.
        if proof is None or reviewed_base != run["base_sha"]:
            carried = rebase_carry.carried_for(con, run, task["id"])
            difference = None if carried else rebase_carry.difference_for(con, run, task["id"])
            moved = None if carried or difference else rebase_carry.moved_for(con, run, task["id"])
            if proof and proof["new_base"] != reviewed_base:
                newer = (f"\n\nThe default branch moved again after base {reviewed_base}: this head is on new base "
                         f"{proof['new_base']}, patch identity {proof['identity']}. No new review ran on it, only "
                         "Office's proof of the patch and its checks; it stands on the approval named above.")
        if moved and moved["waiver"]:
            moved_waivers = [moved["waiver"], *moved_waivers]
    if difference:
        body = (f"{line}\n\noffice: run {run['id'][:8]} {task['id']} convergence review APPROVED (S-rebase gate "
                f"{difference['gate']}, round {difference['round']}{difference['degraded']}) of only the difference after "
                f"the default branch moved, building on {difference['built_on']}; new base {difference['new_base']}, patch identity "
                f"{difference['identity']}. The rest of the change was approved earlier and is "
                f"unchanged; landing on {base} through office land, merge pinned to this head.")
    elif carried:
        screens = carried.get("screens")
        ran = "No new review ran;"
        if screens:
            from office import visual_carry
            left, judge = len(screens["differing"]), screens["judged_by"]
            judged = "" if not left else (f", and visual gate {judge} approved the other {left}" if judge
                                          else f", and no reviewer approved the other {left}")
            ran = f"No new code review ran. Screens on the new tree: {visual_carry.counted(screens)}{judged};"
        body = (f"{line}\n\noffice: run {run['id'][:8]} {task['id']} carries the earlier approval over an identical "
                f"patch: approved commit {carried['commit']} (convergence review gate {carried['gate']}), new base "
                f"{carried['new_base']}, patch identity {carried['identity']}. {ran} landing on {base} "
                "through office land, merge pinned to this head.")
    elif moved:
        if moved["gate"]:
            review, label = (f"lane {moved['covering']} convergence review", "gate") if moved["covering"] \
                else ("convergence review", "S-rebase gate")
            ran = (f"the whole change was reviewed again there: {review} APPROVED ({label} "
                   f"{moved['gate']}, round {moved['round']}{moved['degraded']})")
            if moved["covering"]:
                ran += ", which judged this exact tree, so no separate S-rebase review ran"
        else:
            ran = "no review approved the change there" if moved["waiver"] else "no new review ran there"
        body = (f"{line}\n\noffice: run {run['id'][:8]} {task['id']} earlier approval: "
                f"{moved['earlier'] or 'none recorded'}. The default branch moved: new base {moved['new_base']}, "
                f"patch identity {moved['identity']}; {ran}. Landing on {base} through office land, merge pinned to "
                "this head.")
    else:
        from office import rebase_carry
        degraded = rebase_carry.degraded_note(dict(gate))
        body = (f"{line}\n\noffice: run {run['id'][:8]} {task['id']} {kind} {gate['verdict']} "
                f"(gate {gate['id']}, round {gate['round']}{degraded}) on revision {gate['revision_id'] or '-'}; "
                f"landing on {base} through office land, merge pinned to this head. "
                + ("It is not an independent review of this PR." if degraded else
                   "This is the PR's independent review; no separate /review is needed."))
    body += newer
    if change := lane_delta.reviewed_since(con, run, dict(gate)):
        body += f"\n\nThe last review round (gate {gate['id']}) {lane_delta.note(change)}."
    if members := [m for m, repair in lane_repair.covered(con, run).items() if repair == task["id"]]:
        body += (f"\n\nLane PR: {gate['scope']} {kind} {gate['verdict']} (gate {gate['id']}, round {gate['round']}). It "
                 f"lands {', '.join(members)}; their own PRs are closed once it merges.")
    unwaived = "" if moved and moved["waiver"] else " The code review above is not waived."
    for w in {w["id"]: w for w in [*(dict(gate).get("waivers") or []), *moved_waivers]}.values():
        target = (w.get("target") or "").split("@", 1)[0]
        quote = " ".join((w.get("quote") or "").replace("`", "'").split())[:200]  # one inline line, no markup
        body += (f"\n\nWaived on this composition: {target} by {w.get('authorized_by') or 'unknown'} "
                 f"(waiver {w.get('id')}): `{quote}`.{unwaived}")
    # Skip only an identical comment: an older approval of this head that names a different review or none of
    # these waivers does not stand in for this one.
    view = gh("pr", "view", str(pr["number"]), "--json", "comments")
    try:
        posted = [(c or {}).get("body") or "" for c in json.loads(view.stdout or "{}").get("comments") or []] \
            if view.returncode == 0 else []
    except (ValueError, AttributeError, TypeError):
        posted = []
    if not any(b.strip() == body.strip() for b in posted):
        if gh("pr", "comment", str(pr["number"]), "--body", body).returncode != 0:
            raise Refused("approval-comment-failed", f"could not post {line[:30]}... on #{pr['number']}",
                          preserved="no merge by this step", next_step="office land again")
        res.add(f"{task['id']} #{pr['number']} {line[:30]}")
    why = _set_review_status(con, run, task, dict(gate), head, gh)
    res.add(f"{task['id']} #{pr['number']} {REVIEW_STATUS} status " + (f"not set: {why}" if why else f"set on {head[:12]}"))
    return why


def _set_review_status(con, run: dict, task: dict, gate: dict, head: str, gh) -> str | None:
    """Set the commit status `independent-review` on `head`, or return why not. The status claims that an independent
    review approved this commit: the PR head itself, or a combined version that contains it. A waiver, a degraded
    orchestrator review, or a head made after the approval (a new push, GitHub's update-branch) is not that."""
    if not _review_covers(con, run, task, gate, head):
        return f"no independent review approved {head[:12]} or a combined version that contains it"
    proc = gh("api", "--method", "POST", f"repos/{{owner}}/{{repo}}/statuses/{head}", "-f", "state=success",
              "-f", f"context={REVIEW_STATUS}", "-f",
              f"description=Office run {run['id'][:8]} {task['id']}: independent review approved this head (gate {gate['id']})")
    return None if proc.returncode == 0 else f"GitHub did not take it: {(proc.stderr or proc.stdout).strip()[:120]}"


def _review_covers(con, run: dict, task: dict, gate: dict, head: str) -> bool:
    """Whether `gate` is an approving independent review of a commit that is `head` or contains it. A carried gate's
    input key moves to the recomposed commit, but its revision id keeps naming the commit the reviewer read, and only
    that one counts. A contained head must also hold the task's whole accepted work: an earlier commit of the branch is in
    the approved version too, but its later fixes are not in the PR. Only the merges of a restack, which Office accepts
    without pushing them, may be missing. A v3.1 task review records no independence
    and never counts."""
    scope, _, short_sha = (gate.get("revision_id") or "").rpartition("@")
    if gate.get("independence") not in (contract.INDEPENDENT, contract.INDEPENDENT_ORCHESTRATOR) \
            or gate.get("verdict") not in ("PASS", "APPROVED") or not scope or scope != gate.get("scope"):
        return False
    found = _git(run["repo_root"], "rev-parse", "--verify", "--quiet", f"{short_sha}^{{commit}}")
    read = found.stdout.strip() if found.returncode == 0 else ""
    if not read:
        return False
    accepted = _accepted_commit(con, state.get_task(con, run["id"], task["id"]))
    if head == read or not paths.is_ancestor(run["repo_root"], head, read):
        return head == read
    missing = _git(run["repo_root"], "rev-list", "--first-parent", "--no-merges", "--max-count=1", accepted, f"^{head}")
    return missing.returncode == 0 and not missing.stdout.strip()


def _merge_head(run: dict, task: dict, pr: dict, method: str, head: str, unset: str | None, base: str):
    """Merge pinned to `head`. When the repository's rules refuse it and Office could not set the review status, say so."""
    proc = _gh(run, "pr", "merge", str(pr["number"]), prs.MERGE_FLAGS[method], "--match-head-commit", head)
    refuse_missing_status(proc, f"#{pr['number']} ({task['id']})", head, unset, base, lambda *a: _gh(run, *a))
    return proc


def _status_required(said: str, base: str, gh) -> bool:
    """Whether `base` requires the review status. gh words every rule's refusal alike, so ask for the rules in force."""
    if REVIEW_STATUS in said:
        return True
    proc = gh("api", f"repos/{{owner}}/{{repo}}/rules/branches/{urllib.parse.quote(base, safe='')}")
    try:
        rules = json.loads(proc.stdout) if proc.returncode == 0 else []
        return any(check["context"] == REVIEW_STATUS for rule in rules if rule["type"] == "required_status_checks"
                   for check in rule["parameters"]["required_status_checks"])
    except (ValueError, KeyError, TypeError):
        return False


def refuse_missing_status(proc, what: str, head: str, unset: str | None, base: str, gh) -> None:
    """Raise when GitHub's rules refused this merge, `base` requires the review status and it is unset. Any other
    failure is the caller's."""
    said = (proc.stderr or proc.stdout or "").strip()
    if proc.returncode != 0 and unset and _RULES_REFUSED.search(said) and _status_required(said, base, gh):
        raise Refused("review-status-missing", f"{what} did not merge: {said[:200]}; Office did not set "
                      f"the {REVIEW_STATUS} status: {unset}", preserved="PRs merged before this one stay merged; this one is unchanged",
                      next_step=f"have an independent reviewer review exactly {head}. Only once it approves, set the status: "
                                f"gh api --method POST repos/{{owner}}/{{repo}}/statuses/{head} -f state=success "
                                f"-f context={REVIEW_STATUS} -f description=<reviewer>. Then run the same land again "
                                "(merged PRs are skipped)")


def _office_heads(con, task: dict, pr: dict) -> set:
    """The PR branch heads Office itself reviewed or pushed."""
    return {_accepted_commit(con, task)} | {(pr.get(k) or {}).get("commit")
                                            for k in ("restacked", "recovering", "recovered")}


def _required_head(run: dict, task: dict, number: int) -> str:
    head = _pr_head(run, number)
    if not head:
        raise Refused("pr-head-unknown", f"could not read the head of #{number} ({task['id']}); not merging unpinned",
                      preserved="no merge by this step", next_step="office land again once gh pr view works")
    return head


def _head_has_base(con, run: dict, task: dict, head: str, base: str) -> bool:
    branch = state.get_dispatch(con, task["current_dispatch_id"])["branch"]
    _git(run["repo_root"], "fetch", "-q", "origin", base, branch)
    return paths.is_ancestor(run["repo_root"], f"origin/{base}", head)


def _merge_pinned(con, run: dict, task: dict, pr: dict, base: str, method: str, res: Result):
    """Post the approval for the PR's current head, then merge pinned to that head."""
    head = _required_head(run, task, pr["number"])
    carried = None
    if pr.get("update_branch") and head not in _office_heads(con, task, pr):
        from office import rebase_carry  # #1719: a head update-branch made is approved only by proof
        if not _head_has_base(con, run, task, head, base):  # the default branch moved again: update once more
            pr = _update_branch(con, run, task, pr)
            _wait_checks(run, pr["number"])
            head = _required_head(run, task, pr["number"])
        carried = rebase_carry.prove_head(con, run, {**task, "pr": pr}, head, base)
    if lane_repair.is_repair(task) and carried is None:
        _require_lane_head(con, run, {**task, "pr": pr}, head, base)
    unset = _post_approval(con, run, task, pr, head, base, res, carried=carried)
    return _merge_head(run, task, pr, method, head, unset, base)


def _merge_order(con, run: dict, covered: dict[str, str]) -> list[dict]:
    """Bottom-up, except that a task cut from a repaired lane's member waits for the lane PR: merged first, its
    own PR would carry that member onto the default branch."""
    order = integration._topo(integration.accepted_set(con, run) or [])
    if not covered:
        return order

    def waits(task: dict) -> bool:
        up = prs.parent(con, run, state.get_task(con, run["id"], task["id"]))
        return up is not None and task["id"] not in covered and (up["id"] in covered or waits(up))

    return sorted(order, key=waits)  # stable: every other task keeps its place


def _record_premerge(con, run: dict, repo: Path, base: str) -> None:
    """Before every try of the run's first merge: the tip it lands on, which the run checks on merged main are compared
    with (#1517). Without a fresh fetch there is no exact tip, and without a tip nothing is proven."""
    if any((t.get("pr") or {}).get("merged") for t in integration.accepted_set(con, run) or []):
        return
    fresh = _git(repo, "fetch", "-q", "origin", base).returncode == 0
    _record(con, run, premerge={"commit": paths.git(repo, "rev-parse", f"origin/{base}"), "at": now_iso()} if fresh else None)


def _proven_base(con, run: dict) -> str | None:
    """The default branch commit this run's first merge landed on, or None (#1517): the recorded tip, or the rollback
    target of a run whose merges an older Office made. Either can have been read after somebody merged a PR by hand, so
    GitHub's merge commits must prove it: none of the run's merges is in it, and one landed directly on it. A rebase
    merge of several commits does not prove that, so it blocks."""
    landing, repo = state.get_run(con, run["id"]).get("landing") or {}, Path(run["repo_root"])
    base = (landing["premerge"] or {}).get("commit") if "premerge" in landing else landing.get("rollback")
    if not base:
        return None
    landed_on = set()
    for pr in [t.get("pr") or {} for t in state.tasks(con, run["id"])]:
        if not pr.get("merged"):
            continue
        try:
            proc = _gh(run, "pr", "view", str(pr["number"]), "--json", "state,mergeCommit")
            info = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
            if pr.get("landed_by") and info.get("state") in ("CLOSED", "OPEN"):
                continue  # it landed inside its lane PR, which is read on its own
            merge = info["mergeCommit"]["oid"]
            parent = paths.git(repo, "rev-parse", "--verify", f"{merge}^1")
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError, paths.GitError):
            return None
        if paths.is_ancestor(repo, merge, base):
            return None
        landed_on.add(parent)
    return base if base in landed_on else None


def _merge_all(con, run: dict, res: Result) -> str:
    """Merge every task PR bottom-up. Returns the default branch's commit
    before the first merge (the rollback target)."""
    run = state.get_run(con, run["id"])
    s = prs.settings(con, run)
    if not s.get("enabled"):
        raise Refused("prs-off", f"merging needs task PRs, which are off ({s.get('reason')})",
                      next_step="push the integration branch, open a PR, then office close --handoff <pr-url>")
    base, method = s["base_branch"], s["merge_method"]
    repo = Path(run["repo_root"])
    _git(repo, "fetch", "-q", "origin", base)
    before = paths.git(repo, "rev-parse", f"origin/{base}")
    merged: list[str] = []
    covered = lane_repair.covered(con, run)
    for t in _merge_order(con, run, covered):
        t = state.get_task(con, run["id"], t["id"])
        if t["id"] in covered:
            continue  # lands through its lane PR; recorded once that PR has merged
        if not prs.has_pr(t):
            res.add(f"{t['id']} has no file scope and no PR; skipped")
            continue
        pr = t.get("pr") or {}
        refusal = prs.push_refusal(t)
        if refusal:
            reason = refusal.get("reason") or "remote tip is unrecorded"
            raise Refused("push-refused", f"{t['id']} PR push was refused: {reason}",
                          next_step=prs.push_refusal_next(t))
        if not pr.get("number"):
            raise Refused("no-pr", f"{t['id']} has no PR",
                          next_step="office status (a pr.error notice names why)")
        if pr.get("merged"):
            cover_members(con, run, t["id"], base, res)  # a land stopped before it recorded them
            continue
        # A user may already have merged this task PR outside Office. Read
        # GitHub state before restacking the accepted revision: a squash
        # merged branch can no longer be rebased onto the new default (#654).
        remote = _gh(run, "pr", "view", str(pr["number"]), "--json", "state,baseRefName")
        if remote.returncode == 0:
            try:
                remote_details = json.loads(remote.stdout or "{}")
                remote_state = (remote_details.get("state") or "").upper()
                remote_base = remote_details.get("baseRefName")
            except (ValueError, TypeError, AttributeError):
                remote_state, remote_base = "", None
            if remote_state == "MERGED" and remote_base != base:
                raise Refused("merged-to-other-base",
                              f"#{pr['number']} ({t['id']}) was merged into {remote_base or 'an unknown branch'}, "
                              f"not {base}; it cannot be adopted as landed on {base}",
                              preserved="no new task merges by this attempt",
                              next_step="verify where this PR was merged, then bring its reviewed tree to "
                                        f"{base} through an authorized reviewed PR")
            if remote_state == "MERGED":
                with db.transaction(con, run["id"]):
                    state.update_task(con, run["id"], t["id"],
                                      pr={**pr, "merged": True, "base": base, "merged_externally": True})
                    state.emit(con, run, "pr.merged",
                               f"{t['id']} #{pr['number']} already merged on GitHub; adopted by Office",
                               task_id=t["id"])
                res.add(f"{t['id']} #{pr['number']} already merged externally; adopted")
                merged.append(t["id"])
                cover_members(con, run, t["id"], base, res)
                continue
        up = prs.parent(con, run, t)
        if up is not None and pr.get("base") != base:
            if method != "merge" and (pr.get("restacked") or {}).get("base") != base:
                pr = _restack(con, run, t, up, base)
            if _gh(run, "pr", "edit", str(pr["number"]), "--base", base).returncode != 0:
                raise Refused("retarget-failed", f"could not retarget #{pr['number']} to {base}")
            # Recorded at once: a retry after a failed merge must not restack the restacked branch again.
            pr = {**pr, "base": base}
            with db.transaction(con, run["id"]):
                state.update_task(con, run["id"], t["id"], pr=pr)
        _wait_checks(run, pr["number"])
        _record_premerge(con, run, repo, base)
        proc = _merge_pinned(con, run, t, pr, base, method, res)
        if proc.returncode != 0 and re.search(r"not up to date|behind|out of date", proc.stderr + proc.stdout, re.I):
            if contract.has_rebase_carry(run):
                pr = _update_branch(con, run, t, pr)
            else:
                _gh(run, "pr", "update-branch", str(pr["number"]))
            _wait_checks(run, pr["number"])
            _record_premerge(con, run, repo, base)
            proc = _merge_pinned(con, run, t, pr, base, method, res)
        if (proc.returncode != 0 and method != "rebase" and NOT_MERGEABLE.search(proc.stderr + proc.stdout)
                and _github_conflicting(run, pr["number"])):
            # GitHub's rebase merge replays the branch's own commits, so a merge commit pushed to it would change nothing.
            pr = _recover_conflicting(con, run, t, pr, base, res,
                                      f"merged so far: {', '.join(merged) or 'none'}; {base} was {before[:12]}")
            new_head = pr["recovered"]["commit"]
            _await_head(run, pr["number"], new_head)
            _wait_checks(run, pr["number"])
            # Pinned: a push to the branch after the proof must not be merged on its strength.
            unset = _post_approval(con, run, t, pr, new_head, base, res)
            _record_premerge(con, run, repo, base)
            proc = _merge_head(run, t, pr, method, new_head, unset, base)
        if proc.returncode != 0:
            raise Refused("merge-failed", f"#{pr['number']} ({t['id']}) did not merge: "
                          f"{(proc.stderr or proc.stdout).strip()[:200]}", preserved=f"merged so far: "
                          f"{', '.join(merged) or 'none'}; {base} was {before[:12]}",
                          next_step="resolve it on GitHub, then office land again (merged PRs are skipped)")
        with db.transaction(con, run["id"]):
            state.update_task(con, run["id"], t["id"], pr={**pr, "merged": True, "base": base, "method": method})
            state.emit(con, run, "pr.merged", f"{t['id']} #{pr['number']} merged into {base} ({method})",
                       task_id=t["id"])
        res.add(f"{t['id']} #{pr['number']} merged ({method})")
        merged.append(t["id"])
        cover_members(con, run, t["id"], base, res)
    return before


# ------------------------------------------------------------------ lane PR (#1719)

def prove_lane_prs(con, run: dict, *, method: str, base: str, integrated: str | None) -> None:
    """Before any merge: every repaired lane can land as its one PR, carrying what the lane review approved.

    `integrated` is the reviewed integration commit that a default branch holding a member merged by hand is
    compared against; a batch passes None, because its suite validates its own composition. A refusal merges
    nothing."""
    for repair in lane_repair.repairs(con, run):
        rid, pr = repair["id"], repair.get("pr") or {}
        members = [state.get_task(con, run["id"], m) for m in lane_repair.members(con, run, repair)]
        head = _accepted_commit(con, repair)
        for task in members:
            commit = _accepted_commit(con, task)
            if not gates._is_ancestor(run, commit, head):
                raise Refused("repair-misses-member", f"{task['id']}'s accepted commit {commit[:12]} is not in "
                              f"{rid}'s accepted commit {head[:12]}, so the lane PR would drop it; nothing merged",
                              preserved="no merge by this step", next_step="office status")
        merged, remote = pr.get("merged"), None
        if not merged:
            _require_lane_review(con, run, rid, head)
            if not pr.get("number"):
                raise Refused("no-pr", f"{rid} has no PR; nothing merged", preserved="no merge by this step",
                              next_step="office status (a pr.error notice names why)")
            remote = _view_pr(run, pr["number"])
            if remote is None:
                raise _unreadable_pr(rid, pr["number"])
            merged = remote["state"] == "MERGED"  # adopted by the merge loop, never merged again
        if not merged:
            if remote["state"] != "OPEN":
                raise Refused("lane-pr-closed", f"#{pr['number']} ({rid}) is {remote['state'] or 'unreadable'}, not "
                              "open; nothing merged", preserved="no merge by this step",
                              next_step=f"reopen #{pr['number']} on GitHub, then office land again")
            if method == "rebase":
                raise Refused("lane-pr-rebase", f"#{pr['number']} ({rid}) lands a repaired lane as one PR whose branch "
                              "holds merge commits, which a rebase merge cannot replay, and rebase is the run's only "
                              "merge method; nothing merged", preserved="no merge by this step",
                              next_step="allow merge commits or squash merging on the repository, merge "
                                        f"#{pr['number']} that way, then office land (it adopts the merge)")
            _require_lane_head(con, run, repair, remote["head"], base)
        by_hand = [f"{tid} #{number}" for tid, number in merged_by_hand(con, run, members, pr, base)]
        if by_hand and integrated and not merged:
            _require_reviewed_tree(con, run, base, integrated, by_hand)


def merged_by_hand(con, run: dict, members: list[dict], lane_pr: dict, base: str) -> list[tuple[str, int]]:
    """(task id, PR number) of the members somebody merged into `base` outside Office. One that cannot be read, or was
    merged at a head Office did not review, refuses, also when the lane PR is already merged."""
    found = []
    for task in members:
        pr = task.get("pr") or {}
        number = pr.get("number")
        if not number or pr.get("merged"):
            continue
        seen = _view_pr(run, number)
        if seen is None:
            raise _unreadable_pr(task["id"], number)
        if seen["state"] != "MERGED" or seen["base"] != base:
            continue
        if not _reviewed_head(con, run, task, seen["head"], base):
            raise Refused("member-merged-unreviewed", f"#{number} ({task['id']}) was merged into {base} at head "
                          f"{seen['head'][:12]}, which is not the accepted revision; {base} holds unreviewed work, so "
                          "nothing more is merged", preserved="no merge by this step",
                          next_step=f"check what #{number} added to {base}; to land anyway, merge "
                                    f"#{lane_pr.get('number')} by hand, then office close --landed-externally "
                                    f"{lane_pr.get('url')} --quote \"<words>\"")
        found.append((task["id"], number))
    return found


def _unreadable_pr(task_id: str, number: int) -> Refused:
    return Refused("pr-head-unknown", f"could not read #{number} ({task_id}); nothing merged",
                   preserved="no merge by this step", next_step="office land again once gh pr view works")


def _require_lane_review(con, run: dict, rid: str, head: str) -> None:
    """The lane's own review approved a composition that holds the repair's accepted commit."""
    from office import convergence
    lane = next(s["id"] for s in convergence.lanes(con, run) if rid in s["tasks"])
    gate = _approving_review(con, run, rid)
    commit = convergence.scope_state(state.get_run(con, run["id"]), lane).get("commit")
    if gate is not None and gate["scope"] == lane and commit and gates._is_ancestor(run, head, commit):
        return
    if scope_id := _waived_without_review(con, run, rid):
        raise _no_review_refusal(rid, scope_id)
    raise Refused("lane-review-missing", f"lane {lane} has no approving review of a composition that holds {rid}'s "
                  f"accepted commit {head[:12]}; nothing merged", preserved="no merge by this step",
                  next_step="office status (the lane review must approve it), then office land again")


def _view_pr(run: dict, number: int) -> dict | None:
    """The PR's state, base branch and head as GitHub reports them, or None when it does not answer."""
    try:
        proc = _gh(run, "pr", "view", str(number), "--json", "state,baseRefName,headRefOid")
        info = json.loads(proc.stdout or "{}") if proc.returncode == 0 else None
        return {"state": (info.get("state") or "").upper(), "base": info.get("baseRefName"),
                "head": info.get("headRefOid") or ""} if info else None
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return None


def _reviewed_head(con, run: dict, task: dict, head: str, base: str) -> bool:
    """`head` is a commit Office reviewed or pushed for this task, or update-branch's clean merge of `base` into one."""
    reviewed = _office_heads(con, task, task.get("pr") or {})
    if head in reviewed:
        return True
    repo = Path(run["repo_root"])
    branch = state.get_dispatch(con, task["current_dispatch_id"])["branch"]
    _git(repo, "fetch", "-q", "origin", base)
    _git(repo, "fetch", "-q", "origin", branch)  # apart: a deleted branch must not leave the base stale
    while head not in reviewed:
        parents = _git(repo, "rev-list", "--parents", "-n", "1", head).stdout.split()[1:]
        if len(parents) != 2 or not paths.is_ancestor(repo, parents[1], f"origin/{base}"):
            return False
        try:
            tree, conflicts = _merge_tree(repo, *parents)
        except Refused:
            return False
        if conflicts is not None or tree != _tree(repo, head):
            return False
        head = parents[0]
    return True


def _require_lane_head(con, run: dict, repair: dict, head: str, base: str) -> None:
    if not _reviewed_head(con, run, repair, head, base):
        number = repair["pr"]["number"]
        raise Refused("lane-pr-head", f"#{number} ({repair['id']}) is at {head[:12]}, not the reviewed repair commit "
                      f"{_accepted_commit(con, repair)[:12]}; not merging", preserved="no merge by this step",
                      next_step=f"find out who pushed to the branch of #{number}, restore the reviewed commit, then "
                                "office land again")


def _require_reviewed_tree(con, run: dict, base: str, integrated: str, by_hand: list[str]) -> None:
    """A member merged by hand moved the default branch outside this land: merging the open PRs onto it must
    still give the reviewed integration tree."""
    repo = Path(run["repo_root"])
    _git(repo, "fetch", "-q", "origin", base)
    default = paths.git(repo, "rev-parse", f"origin/{base}")
    covered = lane_repair.covered(con, run)
    heads = [(t["id"], _accepted_commit(con, t)) for t in integration._topo(integration.accepted_set(con, run) or [])
             if t["id"] not in covered and prs.has_pr(t) and not (t.get("pr") or {}).get("merged")]
    trees, conflict = _fold(repo, run, default, heads)
    if conflict is None and trees[-1] == _tree(repo, integrated):
        return
    why = (f"{conflict[0]} conflicts with it on {', '.join(conflict[1]) or 'files'}" if conflict
           else f"merging the open PRs onto it gives tree {trees[-1][:12]}, not the reviewed integration tree "
                f"{_tree(repo, integrated)[:12]}")
    raise Refused("lane-pr-tree", f"{', '.join(by_hand)} was merged by hand into {base} {default[:12]} and {why}; "
                  "nothing was merged by this land", preserved="no merge by this step",
                  next_step=COMPOSE_BY_HAND.format(base=base))


def cover_members(con, run: dict, repair_id: str, base: str, res: Result) -> None:
    """Record the members of a merged lane PR as landed through it and close their open PRs. Does nothing for
    any other task, and nothing twice. A PR that does not close is a notice, never a failed land."""
    repair = state.get_task(con, run["id"], repair_id) if contract.has_lane_repair(run) else None
    if not lane_repair.is_repair(repair):
        return
    number = (repair.get("pr") or {}).get("number")
    for tid in lane_repair.members(con, run, repair):
        pr = state.get_task(con, run["id"], tid).get("pr") or {}
        if not pr.get("number") or pr.get("landed_by") == repair_id:
            continue
        seen = _view_pr(run, pr["number"])
        how, failed = "closed", ""
        if seen and seen["state"] == "MERGED":
            how = "already merged; adopted"
        elif not (seen and seen["state"] == "CLOSED"):
            try:
                proc = _gh(run, "pr", "close", str(pr["number"]), "--comment",
                           f"office: {tid} landed through lane PR #{number} ({repair_id}) into {base}; closing this PR.")
                failed = "" if proc.returncode == 0 else (proc.stderr or proc.stdout).strip()[:160]
            except (OSError, subprocess.SubprocessError) as exc:
                failed = str(exc)[:160]
        if failed:
            how = "left open"
            res.notices.append(f"{tid} #{pr['number']} was not closed ({failed}); close it by hand: its work is in "
                               f"#{number}")
        with db.transaction(con, run["id"]):
            state.update_task(con, run["id"], tid, pr={**pr, "merged": True, "base": base, "landed_by": repair_id})
            state.emit(con, run, "pr.merged", f"{tid} #{pr['number']} landed through lane PR #{number} ({repair_id})"
                       + (f"; not closed: {failed}" if failed else ""), task_id=tid)
        res.add(f"{tid} #{pr['number']} landed through #{number} ({how})")


def _update_branch(con, run: dict, task: dict, pr: dict, tries: int = 10) -> dict:
    """update-branch for a run whose new head must be proven. The PR record is marked first, so a land stopped
    here still proves that head on its next run."""
    import time
    number = pr["number"]
    old = _required_head(run, task, number)
    pr = {**pr, "update_branch": True}
    with db.transaction(con, run["id"]):
        state.update_task(con, run["id"], task["id"], pr=pr)
    proc = _gh(run, "pr", "update-branch", str(number))
    if proc.returncode != 0:
        raise Refused("update-branch-failed", f"#{number} ({task['id']}) is behind and could not be updated: "
                      f"{(proc.stderr or proc.stdout).strip()[:200]}", preserved="nothing merged by this step",
                      next_step="office land --rebase")
    for attempt in range(tries):  # GitHub applies the update after it answers
        if _pr_head(run, number) != old:
            break
        if attempt + 1 < tries:
            time.sleep(2.0)
    return pr


def _restack(con, run: dict, task: dict, up: dict, base: str) -> dict:
    """Squash/rebase merges rewrite the parent, so rebase the child's own
    commits onto the new base and force-push with lease. Returns the task's PR
    record, which now names the pushed head and the base it was restacked onto:
    a retry must not rebase the rebased branch again, and a recovery must
    recognise the head this push left on the remote."""
    d = state.get_dispatch(con, task["current_dispatch_id"])
    wt = Path(d["worktree"])
    old_parent = _accepted_commit(con, up)
    accepted = _accepted_commit(con, task)
    _git(wt, "fetch", "-q", "origin", base)
    remote = _remote_head(wt, d["branch"])
    if remote and remote != accepted and _resolved_by_hand(wt, remote, accepted, base):
        # #676: the user followed the restack-conflict next: line. Replaying the
        # recorded revision again would conflict again, so adopt the pushed head.
        pr = {**(task.get("pr") or {}), "restacked": {"commit": remote, "base": base, "adopted": True}}
        with db.transaction(con, run["id"]):
            state.update_task(con, run["id"], task["id"], pr=pr)
            state.emit(con, run, "pr.restack_adopted",
                       f"{task['id']} adopted hand-restacked head {remote[:12]} on {base}", task_id=task["id"])
        return pr
    lease = _restack_lease(d["branch"], accepted, remote, wt)
    proc = _git(wt, "rebase", "--onto", f"origin/{base}", old_parent)
    if proc.returncode != 0:
        _git(wt, "rebase", "--abort")
        raise Refused("restack-conflict", f"{task['id']} does not rebase cleanly onto {base} after {up['id']} merged",
                      preserved=f"{task['id']} branch unchanged",
                      next_step=f"push to {d['branch']} a head that contains origin/{base} and whose tree is "
                                f"{accepted[:12]} merged with origin/{base}, then office land; or merge the PRs "
                                f"by hand, then office close --landed-externally <PR>")
    ok, err = prs.push(run, d, force=True, expected=lease)
    if not ok:
        raise Refused("restack-push-failed", f"force-push of {d['branch']} leased to {lease[:12]} failed: {err[:160]}")
    pr = {**(task.get("pr") or {}), "restacked": {"commit": paths.git(wt, "rev-parse", "HEAD"), "base": base}}
    with db.transaction(con, run["id"]):
        state.update_task(con, run["id"], task["id"], pr=pr)
    return pr


def _remote_head(wt: Path, branch: str) -> str:
    """The task branch's head on origin, fetched so it can be inspected; "" when unreadable."""
    got = _git(wt, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    remote = got.stdout.split()[0] if got.returncode == 0 and got.stdout.strip() else ""
    if remote and _git(wt, "fetch", "-q", "origin", f"refs/heads/{branch}").returncode != 0:
        return ""
    return remote


def _resolved_by_hand(wt: Path, remote: str, accepted: str, base: str) -> bool:
    """A pushed head already restacked onto `base` that carries the reviewed work:
    it contains origin/`base`, and its tree is the accepted tree with `base`'s
    changes merged in cleanly. A bare accepted-tree match is not enough: it would
    revert anything `base` gained that the accepted revision lacks."""
    if _git(wt, "merge-base", "--is-ancestor", f"origin/{base}", remote).returncode != 0:
        return False
    try:
        merged, conflicts = _merge_tree(wt, paths.git(wt, "rev-parse", f"origin/{base}"), accepted)
    except Refused:
        return False
    return conflicts is None and paths.git(wt, "rev-parse", f"{remote}^{{tree}}") == merged


def _restack_lease(branch: str, accepted: str, remote: str, wt: Path) -> str:
    """The remote head the restack force-push is leased to (#538).

    Normally the accepted revision. When that revision's own push never reached
    the remote, the branch still holds an ancestor of it: leasing to that head
    loses nothing, because the accepted commit already contains it. Any other
    head is someone else's work, so refuse before rebasing, naming both shas."""
    if not remote or remote == accepted:
        return accepted
    if _git(wt, "merge-base", "--is-ancestor", remote, accepted).returncode == 0:
        return remote
    raise Refused("restack-push-failed",
                  f"{branch} on origin is {remote[:12]}, not the accepted revision {accepted[:12]} "
                  f"or an ancestor of it; Office will not overwrite it",
                  preserved=f"{branch} unchanged on origin and locally",
                  next_step=f"inspect {branch} on origin; if that head is not wanted, push {accepted[:12]} "
                            f"to it, then office land")


def _merge_tree(repo: Path, ours: str, theirs: str) -> tuple[str, list[str] | None]:
    """`git merge-tree --write-tree`: the merged tree and None, or the conflicted files."""
    proc = _git(repo, "merge-tree", "--write-tree", "--name-only", ours, theirs)
    lines = proc.stdout.splitlines()
    if proc.returncode == 0 and lines:
        return lines[0], None
    if proc.returncode == 1 and lines:
        return lines[0], lines[1:lines.index("")] if "" in lines else lines[1:]
    raise Refused("recovery-failed", f"git merge-tree {ours[:12]} {theirs[:12]} failed (it needs git >= 2.38): "
                  f"{(proc.stderr or proc.stdout).strip()[:160]}", next_step=COMPOSE_BY_HAND.format(base="the default branch"))


def _merge_bases(repo: Path, default: str, head: str) -> list[str]:
    """Every best common ancestor: multiple bases identify criss-cross ancestry (#562).

    `merge-base` (without `--all`) hides this history and can make a GitHub
    CONFLICTING verdict look inexplicable beside a locally clean merge-tree.
    """
    proc = _git(repo, "merge-base", "--all", default, head)
    if proc.returncode != 0:
        raise Refused("merge-base-failed", f"cannot establish the common ancestry of {default[:12]} "
                      f"and {head[:12]}: {(proc.stderr or proc.stdout).strip()[:160]}",
                      next_step="inspect both branches by hand; do not rewrite or land them")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _commit_tree(repo: Path, run: dict, tree: str, parents: tuple[str, str], message: str) -> str:
    env = dict(os.environ, **paths.commit_identity_env(repo))
    proc = _git(repo, "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", parents[0], "-p", parents[1], "-m",
                message, env=env)
    if proc.returncode != 0:
        raise Refused("recovery-failed", f"git commit-tree failed: {proc.stderr.strip()[:160]}",
                      preserved="nothing was pushed or merged")
    return proc.stdout.strip()


def _fold(repo: Path, run: dict, onto: str, heads: list[tuple[str, str]]) -> tuple[list[str], tuple[str, list[str]] | None]:
    """Each (task, commit) merged onto `onto` in turn, as scratch commits that are never pushed: the tree after
    each one, and (task, files) of the first conflict."""
    cur, trees = onto, []
    for uid, commit in heads:
        tree, files = _merge_tree(repo, cur, commit)
        if files is not None:
            return trees, (uid, files)
        cur = _commit_tree(repo, run, tree, (cur, commit), f"office land: fold {uid}")
        trees.append(tree)
    return trees, None


def _recover_conflicting(con, run: dict, task: dict, pr: dict, base: str, res: Result, merged_so_far: str) -> dict:
    """GitHub says the PR cannot be merged, though the reviewed work may still
    compose cleanly (a squash or rebase of the parent leaves the child's
    ancestry conflicting). Prove it before touching the branch: the remote head
    is the recorded one, the PR merges with `base` without conflicts, and
    folding every remaining open task onto `base` reproduces the reviewed
    integration tree. Then push one merge commit of `base` into the branch,
    leased to the head just read, and return the updated PR record."""
    repo, tid, number = Path(run["repo_root"]), task["id"], pr["number"]
    branch = pr.get("branch") or state.get_dispatch(con, task["current_dispatch_id"])["branch"]
    by_hand = COMPOSE_BY_HAND.format(base=base)
    untouched = f"recovery pushed nothing; {merged_so_far}"
    ns = f"refs/office/land/{short(run['id'])}"
    base_ref = f"{ns}/_base"  # a task id is never "_base"
    if _git(repo, "fetch", "-q", "origin", f"+refs/heads/{base}:{base_ref}",
            f"+refs/heads/{branch}:{ns}/{tid}").returncode != 0:
        raise Refused("fetch-failed", f"could not fetch origin/{base} and {branch}", preserved=untouched,
                      next_step="office land again")
    default, head = paths.git(repo, "rev-parse", base_ref), paths.git(repo, "rev-parse", f"{ns}/{tid}")
    bases = _merge_bases(repo, default, head)
    ancestry = (f"criss-cross ancestry: {len(bases)} merge bases "
                f"({', '.join(b[:12] for b in bases[:4])})" if len(bases) > 1 else "")
    if ancestry:
        # The same reviewed-tree proof below applies, regardless of how many
        # ancestors Git finds. Never substitute a clean merge-tree for that proof.
        res.add(f"{tid} #{number} is CONFLICTING on GitHub; {ancestry}; verifying the merge result against the reviewed integration")
    accepted = _accepted_commit(con, task)
    if head not in _office_heads(con, task, pr):
        raise Refused("branch-moved", f"{branch} on origin is {head[:12]}, not a head Office reviewed or pushed "
                      f"({accepted[:12]})", preserved=untouched,
                      next_step=f"find out who pushed to {branch}; then office land again, or " + by_hand)
    pushed = {(pr.get(k) or {}).get("commit") for k in ("recovering", "recovered")}
    if head in pushed and _git(repo, "merge-base", "--is-ancestor", default, head).returncode == 0:
        # A second recovery would only stack another empty merge on the first.
        raise Refused("not-mergeable", f"#{number} ({tid}) already contains {base} {default[:12]} from an earlier "
                      "recovery, yet GitHub reports it unmergeable", preserved=untouched,
                      next_step="wait for GitHub to recompute the PR, then office land again; if it stays, " + by_hand)
    open_ids = [u["id"] for u in integration._topo(_landing_tasks(con, run))
                if u["id"] != tid and prs.has_pr(u)
                and not (state.get_task(con, run["id"], u["id"]).get("pr") or {}).get("merged")]
    heads = [(tid, head)] + [(uid, _accepted_commit(con, state.get_task(con, run["id"], uid))) for uid in open_ids]
    trees, conflict = _fold(repo, run, default, heads)
    if conflict:
        uid, files = conflict
        reason = f"; {ancestry}" if ancestry else ""
        raise Refused("merge-conflict", f"{uid} conflicts with {base} {default[:12]} on {', '.join(files) or 'files'}{reason}",
                      preserved=untouched, next_step=by_hand)
    integrated = integration.final_commit(con, run)
    if not integrated:
        raise Refused("recovery-failed", "there is no accepted integration to compare the merge against",
                      preserved=untouched, next_step="office status")
    reviewed = _tree(repo, integrated)
    if trees[-1] != reviewed:
        # A criss-cross merge may appear clean while re-introducing code that
        # was not in the reviewed tree. List concrete differing paths before
        # refusing; do not write the merge result to the remote branch.
        diff = _git(repo, "diff", "--name-only", reviewed, trees[-1])
        paths_differ = (diff.stdout.splitlines() if diff.returncode == 0 else [])
        files = f"; changed files: {', '.join(paths_differ[:6])}" if paths_differ else ""
        reason = (f" ({ancestry}; a clean merge may duplicate changes)" if ancestry else "")
        raise Refused("recovery-tree-mismatch", f"merging the open PRs onto {base} {default[:12]} gives tree {trees[-1][:12]}, "
                      f"not the reviewed integration tree {reviewed[:12]}{reason}{files}", preserved=untouched,
                      next_step=(f"inspect the mismatching files and remove unreviewed duplicates; " + by_hand)
                      if ancestry else by_hand)
    new = _commit_tree(repo, run, trees[0], (head, default), f"Merge {base} into {branch}\n\nOffice land recovery: "
                       f"GitHub reported #{number} not mergeable.\n\n{paths.office_trailer(run['id'])}")
    with db.transaction(con, run["id"]):  # before the push: a land killed after it still knows the head is Office's
        state.update_task(con, run["id"], tid, pr={**pr, "recovering": {"from": head, "commit": new}})
    wt = Path((state.get_dispatch(con, task["current_dispatch_id"]) or {}).get("worktree") or repo)
    ok, err = prs.push(run, {"worktree": str(wt if wt.is_dir() else repo), "branch": branch}, commit=new, force=True,
                       expected=head)
    if not ok:
        if err.startswith("push timed out"):
            # The push may have reached origin before the timeout: never claim it pushed nothing.
            raise Refused("recovery-push-failed", f"push of {branch} failed: {err[:160]}",
                          preserved=f"the push timed out, so origin may already hold the recovery merge {new[:12]} on {branch} "
                                    f"(recorded as recovering, was {head[:12]}); {merged_so_far}",
                          next_step=f"check {branch} on origin, then office land again (Office recognises its own recovery "
                                    "head), or " + by_hand)
        raise Refused("recovery-push-failed", f"push of {branch} failed: {err[:160]}", preserved=untouched,
                      next_step="office land again, or " + by_hand)
    pr = {**{k: v for k, v in pr.items() if k != "recovering"},
          "recovered": {"from": head, "commit": new, "tree": trees[0], "at": now_iso()}}
    with db.transaction(con, run["id"]):
        state.update_task(con, run["id"], tid, pr=pr)
        state.emit(con, run, "pr.recovered", f"{tid} #{number} recovered: {base} {default[:12]} merged into {branch} "
                   f"({head[:12]} -> {new[:12]})", task_id=tid, payload={**pr["recovered"], "base": default})
    res.add(f"{tid} #{number} was not mergeable; merged {base} {default[:12]} into {branch} ({new[:12]}), tree matches the reviewed integration"
            + (f" despite {len(bases)} merge bases" if ancestry else ""))
    return pr


def _await_head(run: dict, number: int, sha: str, tries: int = 30) -> None:
    """Wait for GitHub to show the pushed head: checks read before that belong to the old head."""
    import time
    for attempt in range(tries):
        proc = _gh(run, "pr", "view", str(number), "--json", "headRefOid")
        if proc.returncode == 0 and (json.loads(proc.stdout or "{}").get("headRefOid") == sha):
            return
        if attempt + 1 < tries:
            time.sleep(2.0)
    raise Refused("head-not-synced", f"GitHub still shows another head on #{number}, not the recovered {sha[:12]}",
                  next_step="office land again once the PR shows the new head")


def _wait_checks(run: dict, number: int) -> None:
    try:
        proc = _gh(run, "pr", "checks", str(number), "--required", "--watch", "--fail-fast", timeout=CHECKS_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Refused("checks-timeout", f"required checks on #{number} did not finish in {CHECKS_TIMEOUT}s",
                      next_step="office land again once they finish")
    out = (proc.stdout + proc.stderr).lower()
    if proc.returncode != 0 and "no required checks" not in out and "no checks reported" not in out:
        # stderr only: a failing check's own name or description on stdout may say "timeout" or "HTTP 503".
        if CHECKS_LOOKUP_FAILED.search(proc.stderr.lower()) and "fail" not in proc.stdout.lower():
            # #772: GitHub did not answer; nothing on the task branch is wrong, so never point at a rerun.
            raise Refused("checks-unavailable",
                          f"could not read required checks on #{number}: {(proc.stderr or proc.stdout).strip()[:200]}",
                          preserved="nothing merged by this lookup; the task stays accepted",
                          next_step="office land again once GitHub answers; if `gh api rate_limit` shows quota left, "
                                    "a stale gh response cache under ~/.cache/gh may be replaying the error")
        raise Refused("checks-failed", f"required checks failed on #{number}: {(proc.stdout or proc.stderr).strip()[:200]}",
                      next_step="fix it on the task branch (office rerun), then office land")


def _settle_main_failures(con, run: dict, main: str, base_branch: str, results: list[dict], res: Result) -> None:
    """A run check that fails on the merged default branch blocks, unless it is proven to fail the same way on the
    commit the run's first merge landed on (#1517). The proof is integration's own (gates.preexisting_failures), run
    now against that commit, and as there at least one run check must pass. What it proves is recorded and shown as
    pre-existing, not green; it is never a pass."""
    failed = [r for r in results if r["exit"] != 0]
    if not failed:
        if (run.get("landing") or {}).get("main_preexisting"):
            _record(con, run, main_preexisting=None)  # it was about an earlier check of main
        return
    base, proven = None, []
    if len(failed) < len(results):
        base = _proven_base(con, run)
    if base and all(Path(r["log"]).read_text(encoding="utf-8").strip() for r in failed):
        try:
            proven = gates.preexisting_failures(
                con, run, {"id": f"main-{main[:12]}", "commit_sha": main, "base_commit": base},
                {"id": f"land-{main[:12]}", "task_id": None}, {"verdict": "CHANGES_REQUIRED", "results": results})
        except Exception:  # no proof: block, never guess that it is pre-existing
            proven = []
    unproven = [r["command"] for i, r in enumerate(results, 1) if r["exit"] != 0 and f"C{i}" not in {p["code"] for p in proven}]
    if unproven:
        why = (f"every run check fails, so nothing verifies {base_branch}" if len(failed) == len(results) else
               f"not proven to fail the same way on {base[:12]}, {base_branch} before the first merge" if base else
               f"the commit of {base_branch} before the first merge is not proven")
        raise Refused("main-checks-failed", f"{', '.join(f'`{c}`' for c in unproven)} fails on merged {base_branch} "
                      f"{main[:12]}; {why}", preserved=f"the merges; nothing was deployed; output: {Path(failed[0]['log']).parent}",
                      next_step="fix forward on a new task, or revert the merges")
    record = {"commit": main, "base": base, "checks": [{k: p[k] for k in ("command", "exit", "log")} for p in proven]}
    _record(con, run, main_preexisting=record)
    line = preexisting_line(record, base_branch)
    res.add(line)
    with db.transaction(con, run["id"]):
        state.emit(con, run, "land.preexisting", line, payload=record)
    if failed_post := post_preexisting(con, run, base_branch):
        res.add(failed_post)


def post_preexisting(con, run: dict, base_branch: str) -> str | None:
    """Say on the run's last merged PR what failed as before the run, once. Returns a line when it could not be posted;
    the next land or the close tries again."""
    record = (state.get_run(con, run["id"]).get("landing") or {}).get("main_preexisting")
    merged = [t["pr"]["number"] for t in integration.accepted_set(con, run) or [] if (t.get("pr") or {}).get("merged")]
    if not record or record.get("posted") or not merged:
        return None
    number = max(merged)
    try:
        posted = _gh(run, "pr", "comment", str(number), "--body",
                     f"Merged into {base_branch}. {preexisting_line(record, base_branch)}").returncode == 0
    except (OSError, subprocess.SubprocessError):
        posted = False
    if not posted:
        return f"#{number}: the pre-existing check failure could not be posted; office land or office close tries again"
    _record(con, run, main_preexisting={**record, "posted": number})
    return None


def preexisting_line(record: dict, base_branch: str = "the default branch") -> str:
    """The run checks that fail on the landed commit exactly as before the run. Shown by land, status, close and the PR."""
    commands = "; ".join(f"`{c['command']}`" for c in record["checks"])
    return (f"pre-existing, not green: {commands} fails on merged "
            f"{base_branch} {record['commit'][:12]} exactly as on {record['base'][:12]} before the run's first merge")


def _verify_main(con, run: dict, integrated: str, res: Result) -> str:
    s = prs.settings(con, run)
    repo = Path(run["repo_root"])
    _git(repo, "fetch", "-q", "origin", s["base_branch"])
    main = paths.git(repo, "rev-parse", f"origin/{s['base_branch']}")
    if paths.git(repo, "rev-parse", f"{main}^{{tree}}") == paths.git(repo, "rev-parse", f"{integrated}^{{tree}}"):
        res.add(f"{s['base_branch']} {main[:12]} matches the reviewed integration tree")
        if (run.get("landing") or {}).get("main_preexisting"):
            _record(con, run, main_preexisting=None)  # it was about another commit
        return main
    checks = list((run.get("landing") or {}).get("run_checks") or [])
    res.add(f"{s['base_branch']} moved beyond the reviewed integration; "
            + ("re-running the run checks on it" if checks else "no run checks to re-run"))
    if checks:
        cfgv = state.pinned_config(run).get("verification") or {}
        logs = paths.run_dir(run["id"]) / "evidence" / "integration" / f"main-{main[:12]}"
        logs.mkdir(parents=True, exist_ok=True)
        results = []
        checkout = gates.detached_checkout(run, main, "land-verify", purpose="check")
        try:
            for i, cmd in enumerate(checks, 1):
                from office import shell_safety
                if shell_safety.unsafe_manual_push(cmd):
                    raise Refused("unsafe-check-command", "unowned manual Git push in main verification",
                                  preserved="no verification command was executed",
                                  next_step="amend the plan and run integration checks again")
                timeout, setting = gates.check_timeout(cfgv, cmd)
                code, out = gates._run_check(cmd, checkout, timeout, gates._check_env(run))
                killed = isinstance(out, gates._TimedOut)
                loaded = gates.host_overloaded() if code == 124 or (code != 0 and gates.runner_timeout(out)) else None
                missing = code == 127 or (code != 0 and ("command not found" in out[-400:] or gates._missing_runner(cmd, out)))
                if killed or loaded or missing:
                    if missing:
                        why = "could not run: a program or test runner it needs is missing"
                    elif killed:
                        why = f"timed out after {timeout}s (the run's verification.{setting})"
                    elif code == 124:
                        why = "exited 124"
                    else:
                        why = "hit a test-runner timeout"
                    detail = (f"main verification UNAVAILABLE: `{cmd}` {why} on merged {s['base_branch']} {main[:12]}"
                              + (f"; {loaded}" if loaded else ""))
                    raise Refused("main-checks-unavailable", detail,
                                  preserved="the merges; nothing was deployed",
                                  next_step="office land again to re-run main verification (merged PRs are skipped)"
                                            + (f"; to allow longer first: raise verification.{setting} in the config, then "
                                               f"office config --run {short(run['id'])} --apply-verification --quote "
                                               "\"<user's words>\"" if killed else ""))
                log = logs / f"C{i}.log"
                log.write_text(out, encoding="utf-8")
                results.append({"command": cmd, "exit": code, "log": str(log), "cwd": str(checkout)})
            _settle_main_failures(con, run, main, s["base_branch"], results, res)
        finally:
            gates.remove_checkout(run, checkout)
    return main


# ------------------------------------------------------------------ deploy

def _deploy(con, run: dict, target: str, deploy: dict, cwd: Path, res: Result, rollback: str | None = None, *,
            commit: str, tree: str) -> None:
    """Every event names the commit, tree and cwd checked out. `land.deploy.start`
    goes first, so a land killed mid-deploy leaves a start with no result,
    which `_require_deploy_proof` treats as unknown rather than not deployed."""
    _require_executable_deploy("preview" if target == "preview" else "e2e", deploy)
    link = Path(run["repo_root"]) / ".vercel"
    if link.is_dir() and not (cwd / ".vercel").exists():
        shutil.copytree(link, cwd / ".vercel")  # the local project link is untracked
    copied = copy_env_files(Path(run["repo_root"]), cwd, env_files(state.pinned_config(run)))
    if copied:
        res.add(f"{target} deploy checkout {cwd}: copied deploy.env_files {', '.join(copied)} (never committed)")
    log_dir = paths.run_dir(run["id"]) / "deploys"
    log_dir.mkdir(parents=True, exist_ok=True)
    ident = {"target": target, "commit": commit, "tree": tree, "cwd": str(cwd)}
    for step, cmd in (("deploy", deploy.get(target)), ("verify", deploy.get("verify"))):
        if not cmd:
            continue
        if step == "deploy":
            with db.transaction(con, run["id"]):
                state.emit(con, run, "land.deploy.start", f"{target} deploy of {commit[:12]} started in {cwd}",
                           payload=ident, audience="runtime")
        from office import shell_safety
        if shell_safety.unsafe_manual_push(cmd):
            raise Refused("unsafe-deploy-command", "unowned manual Git push in deploy command",
                          preserved="no deploy/verify command was executed",
                          next_step="amend the plan to use an authorized deploy command")
        proc = subprocess.run(**portable.shell_run_args(cmd), cwd=cwd, capture_output=True, text=True, timeout=3600)
        header = f"# office land {target} {step}\n# cwd: {cwd}\n# commit: {commit}\n# command: {cmd}\n\n"
        (log_dir / f"{target}-{step}.log").write_text(header + proc.stdout + proc.stderr, encoding="utf-8")
        with db.transaction(con, run["id"]):
            state.emit(con, run, f"land.{step}", f"{target} {step} `{cmd}` exit {proc.returncode}",
                       payload={**ident, "exit": proc.returncode})
        if proc.returncode != 0:
            raise Refused(f"{step}-failed", f"{target} {step} failed (exit {proc.returncode}) in {cwd}: `{cmd}`",
                          preserved=(f"merges are done; rollback target {rollback[:12]}" if rollback else "the PRs"),
                          next_step=f"see {log_dir / f'{target}-{step}.log'}; fix or roll back, then office land again")
        res.add(f"{target} {step} ok: `{cmd}` (cwd {cwd})")


# ------------------------------------------------- deploy environment files

def env_files(config: dict) -> list[str]:
    """The `deploy.env_files` entries of a config: repo-relative paths of ignored files a deploy needs."""
    listed = (config.get("deploy") or {}).get("env_files") or []
    return [str(e) for e in (listed if isinstance(listed, list) else [listed])]


def copy_env_files(repo: Path, checkout: Path, entries: list[str]) -> list[str]:
    """Copy each listed file from the repo into the deploy checkout, mode preserved. The
    checkout is a throwaway worktree: nothing is staged or committed, and a tracked file
    the checkout already holds is left alone. Returns the entries copied."""
    root, dest_root = repo.resolve(), checkout.resolve()

    def refuse(entry: str, why: str) -> Refused:
        return Refused("deploy-env-file-invalid", f"deploy.env_files entry {entry!r} {why}", preserved="nothing was deployed",
                       next_step="fix deploy.env_files in the config, then office land again")

    copied = []
    for entry in entries:
        rel = Path(entry)
        if not entry.strip() or rel.is_absolute() or rel.anchor or ".." in rel.parts:  # anchor: Windows "/x", "C:x"
            raise refuse(entry, "must be a path inside the repo")
        src, dest = root / rel, dest_root / rel
        if not src.is_file():
            continue
        if not src.resolve().is_relative_to(root):
            raise refuse(entry, "is a link to a file outside the repo")
        if dest.exists() or dest.is_symlink():
            continue  # tracked: the checkout already holds the committed file
        anchor = dest.parent
        while not anchor.exists():
            anchor = anchor.parent
        if not anchor.resolve().is_relative_to(dest_root):
            raise refuse(entry, "resolves outside the deploy checkout")
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | portable.O_BINARY, 0o600)  # private until the mode is applied
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
        shutil.copymode(src, dest)
        copied.append(entry)
    return copied


def _command_paths(cmd: str) -> list[str]:
    """Path-like words of a shell command: arguments, `--flag=value` values and `VAR=value`
    values, with operators dropped. Variable expansions, globs and URLs are not paths."""
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        words = cmd.split()
    found = []
    for word in words:
        if re.search(r"\s", word):  # a quoted script, as in `sh -c '. ./.env && deploy'`
            found += _command_paths(word)
            continue
        value = word.partition("=")[2] if word.startswith("-") else word.partition("=")[2] or word
        if not value or value.startswith("-") or re.search(r"[$*?`;&|<>()~]|://", value):
            continue
        found.append(value)
    return found


def deploy_path_warnings(repo: Path, commands: dict[str, str], listed: list[str] | None = None) -> list[str]:
    """Warnings for deploy commands that name an existing repo path a fresh checkout lacks
    (gitignored or untracked, e.g. `.env`, or `myaccount/.env` passed to a sourced script).
    Paths listed in `deploy.env_files` are copied in, so they are not reported. `commands`
    maps a label (deploy_prod, deploy_verify, ...) to its shell command."""
    root = repo.resolve()
    covered = {Path(e).as_posix() for e in listed or []}
    warnings: list[str] = []
    for label, cmd in commands.items():
        seen: set[str] = set()
        for word in _command_paths(cmd or ""):
            try:
                rel = (root / word).resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            if rel in seen or rel in covered or rel == "." or rel.split("/")[0] in (".git", ".vercel") \
                    or not (root / rel).exists():
                continue
            seen.add(rel)
            if _git(root, "ls-files", "--", rel).stdout.strip():
                continue
            kind = "gitignored" if _git(root, "check-ignore", "-q", "--", rel).returncode == 0 else "untracked"
            warnings.append(f"{label} references {rel}, which is {kind} and absent from the fresh checkout the deploy "
                            f"runs in; list it under deploy.env_files in the config to copy it in")
    return warnings


def _close_issue(con, run: dict, main: str, res: Result) -> None:
    landing = state.get_run(con, run["id"]).get("landing") or {}
    issue = landing.get("issue")
    if not issue or landing.get("issue_closed"):
        return
    number = str(issue).rstrip("/").rsplit("/", 1)[-1]
    proc = _gh(run, "issue", "close", number, "--comment", f"Landed by Office run {short(run['id'])} at {main[:12]}.")
    res.add(f"issue #{number} closed" if proc.returncode == 0 else f"issue #{number} not closed: {proc.stderr.strip()[:120]}")
    if proc.returncode == 0:
        _record(con, run, issue_closed=main)


def _record(con, run: dict, **fields) -> None:
    with db.transaction(con, run["id"], rules=(storage_rules.REPOSITORY,)):
        landing = dict(state.get_run(con, run["id"]).get("landing") or {})
        landing.update(fields)
        state.update_run(con, run["id"], landing=landing)


# ------------------------------------------------------------------ detection

def detect_deploy(repo: Path) -> Result:
    """Propose deploy commands for the user to confirm at intake."""
    lines, proposals = [], {}
    if (repo / "vercel.json").exists() or (repo / ".vercel").exists():
        proposals = {"deploy_preview": "vercel deploy", "deploy_prod": "vercel deploy --prod"}
        lines.append("vercel project: preview and prod deploys through the vercel CLI")
    pkg = repo / "package.json"
    scripts, deploy_scripts = {}, []
    if pkg.exists():
        scripts = (json.loads(pkg.read_text() or "{}").get("scripts") or {})
        deploy_scripts = [n for n in scripts if n.startswith("deploy")]
        for name in scripts:
            if name in ("deploy:preview", "deploy-preview"):
                proposals["deploy_preview"] = f"pnpm run {name}"
            elif name in ("deploy", "deploy:prod", "deploy-prod"):
                proposals.setdefault("deploy_prod", f"pnpm run {name}")
        if deploy_scripts:
            lines.append("package.json deploy scripts: " + ", ".join(deploy_scripts))
    wf = repo / ".github" / "workflows"
    ci = sorted(p.name for p in wf.glob("*.y*ml") if re.search(r"deploy|release|publish", p.read_text(errors="ignore"), re.I)) \
        if wf.is_dir() else []
    if ci:
        lines.append(f"CI workflows that deploy: {', '.join(ci)} (merging may deploy by itself)")
    skills = sorted(p.parent.name for p in (repo / ".claude" / "skills").glob("*deploy*/SKILL.md")) \
        if (repo / ".claude" / "skills").is_dir() else []
    if skills:
        lines.append(f"repo deploy skills: {', '.join(skills)}")
    if not lines:
        lines.append("no deploy route detected; ask the user for the commands, or offer ask/merge only")
    if proposals:
        lines += ["", "proposed PLAN.md requirements (confirm with the user first):",
                  *[f"{k}: {v}" for k, v in proposals.items()], "deploy_verify: <command that exits 0 when healthy>"]
    listed = env_files(config_for(repo))
    warnings = deploy_path_warnings(repo, {**proposals, **{f"package.json script {n}": scripts[n] for n in deploy_scripts}},
                                    listed)
    lines += [f"warning: {w}" for w in warnings]
    return Result(lines=lines, data={"proposals": proposals, "ci": ci, "skills": skills, "warnings": warnings})


def config_for(repo: Path) -> dict:
    """The effective config for `repo` (shipped defaults, user and repo files), {} when it is invalid."""
    from office import config as cfg
    try:
        return cfg.resolve(repo)[0]
    except ValueError:
        return {}
