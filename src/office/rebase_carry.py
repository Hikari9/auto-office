"""Carry an approval over a moved default branch (#1719).

When the default branch moves after the run was approved, `office land --rebase` moves the compose base and the
S-rebase scope composes the accepted revisions onto it. A run that pinned `gates.rebase_carry` approves that
composition without a new review when its patch on the new base is identical to the approved one and the checks
pass on the new tree. Everything else keeps the S-rebase review. `office land` applies the same proof to the head
GitHub's update-branch makes.

A patch is the whole change of a composition against its own base: (old mode, old blob, new mode, new blob) per
changed path, never a git patch-id. An identical patch can still be a different change when the run and the
default branch's move both touch one of PATH_CLASSES.

No function here is called with a database transaction open around git or check work.
"""
from __future__ import annotations

import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from office import contract, convergence, db, gates, integration, paths, state, storage_rules, verification_coverage
from office.state import Refused
from office.util import now_iso, sha256_obj

SCOPE = "S-rebase"
WAITING = "carry waiting for checks"
_INDEPENDENT = (contract.INDEPENDENT, contract.INDEPENDENT_ORCHESTRATOR)

_MANIFESTS = frozenset((
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "pnpm-workspace.yaml",
    "bun.lock", "bun.lockb", "deno.json", "deno.lock", "pyproject.toml", "poetry.lock", "uv.lock", "Pipfile",
    "Pipfile.lock", "setup.py", "setup.cfg", "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "go.work", "go.work.sum",
    "Gemfile", "Gemfile.lock", "composer.json", "composer.lock", "pom.xml", "build.gradle", "build.gradle.kts",
    "settings.gradle", "settings.gradle.kts", "gradle.lockfile", "libs.versions.toml", "Package.swift",
    "Package.resolved", "Podfile", "Podfile.lock", "mix.exs", "mix.lock", "pubspec.yaml", "pubspec.lock",
    "packages.lock.json", "Directory.Packages.props", "conanfile.txt", "vcpkg.json",
))


def _manifest(parts: list[str]) -> str | None:
    name = parts[-1]
    listed = name in _MANIFESTS or name.endswith(".csproj") or (name.startswith("requirements") and name.endswith(".txt"))
    return "" if listed else None  # one key: any manifest or lockfile meets any other


def _generated_tree(parts: list[str]) -> str | None:
    for i, part in enumerate(parts[:-1]):
        if part in ("dist", "build", "generated", "__generated__", "plugin-dist"):
            return "/".join(parts[:i + 1])
    return None


def _migrations_dir(parts: list[str]) -> str | None:
    for i, part in enumerate(parts[:-1]):
        if part in ("migrations", "migrate") or (part == "versions" and i and parts[i - 1] == "alembic"):
            return "/".join(parts[:i + 1])
    return None


# (class, key of a path or None, git statuses that count). Both sides changing paths of one class under one key makes
# the patch different, even when the run's own blobs are equal.
PATH_CLASSES = (
    ("dependency manifest or lockfile", _manifest, "AMDT"),
    ("generated tree", _generated_tree, "AMDT"),
    ("migrations directory", _migrations_dir, "AMT"),  # adds or changes: a deletion is no new migration
)


def patch(repo: Path | str, base: str, head: str) -> dict[str, tuple[str, str, str, str, str]]:
    """path -> (status, old mode, old blob, new mode, new blob) of everything `head` changes against `base`."""
    proc = subprocess.run(["git", "-C", str(repo), "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
                           "--full-index", base, head], capture_output=True)
    if proc.returncode != 0:
        raise paths.GitError(("diff-tree", base, head), proc.returncode, proc.stderr.decode(errors="replace").strip())
    fields = proc.stdout.decode("utf-8", "backslashreplace").split("\0")
    out = {}
    for meta, path in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, old, new, status = meta.lstrip(":").split(" ")
        out[path] = (status[0], old_mode, old, new_mode, new)
    return out


def identity_of(change: dict) -> str:
    return sha256_obj([[path, *change[path]] for path in sorted(change)])


def class_hits(run_change: dict, move: dict) -> dict[str, list[str]]:
    """class name -> the paths of it that both the run and the default branch's move changed."""
    out = {}
    for name, key_of, statuses in PATH_CLASSES:
        sides = []
        for change in (run_change, move):
            found: dict[str, list[str]] = {}
            for path, entry in change.items():
                key = key_of(path.split("/")) if entry[0] in statuses else None
                if key is not None:
                    found.setdefault(key, []).append(path)
            sides.append(found)
        both = sides[0].keys() & sides[1].keys()
        if both:
            out[name] = sorted({p for side in sides for key in both for p in side[key]})
    return out


@dataclass(frozen=True)
class Decision:
    """Whether one composition carries the approval: the reference composition it was compared with, the patch
    identity when identical, else the differing paths and why."""
    why: str | None = None          # why there is no carry; None means it carries
    reference: dict | None = None   # {commit, base, approved: [{scope, tasks, commit, gate}]}
    identity: str | None = None
    differing: tuple[str, ...] = ()


def compare(approved: dict, new: dict, run_change: dict, move: dict) -> Decision:
    """Compare the approved patch with the patch on the new base."""
    differing = sorted(p for p in approved.keys() | new.keys() if approved.get(p) != new.get(p))
    hits = class_hits(run_change, move)
    if not differing and not hits:
        return Decision(identity=identity_of(new))
    why = [f"the patch differs on {', '.join(differing[:6])}"] if differing else []
    why += [f"both the run and the default branch changed a {name} ({', '.join(found[:4])})"
            for name, found in hits.items()]
    return Decision("; ".join(why), differing=tuple(sorted({*differing, *(p for f in hits.values() for p in f)})))


# ------------------------------------------------------------------ the approvals a carry stands on

def _approves(gate: dict | None) -> bool:
    return bool(gate and gate["status"] == "done" and gate["verdict"] == "APPROVED"
                and gate.get("review_status") == contract.COMPLETED and gate.get("independence") in _INDEPENDENT)


def _current(con, run: dict, scope: dict, approved: dict) -> bool:
    """An approval record still speaks for the scope's accepted revisions, contract versions and requirements."""
    return (approved.get("revisions") == convergence._revisions(con, run, scope)
            and approved.get("versions") == convergence._contract_versions(con, run, scope)
            and approved.get("requirements") == state.get_run(con, run["id"])["requirements_version"])


def _lane_approvals(con, run: dict, scope: dict) -> tuple[list[dict], str | None]:
    """Every member lane's completed, independent convergence approval of what is accepted now, or why not."""
    out = []
    for lane in convergence.lanes(con, run):
        sid = lane["id"]
        if sid not in scope["lanes"]:
            continue
        st = convergence.scope_state(run, sid)
        approved = st.get("approved") or {}
        gate = convergence._latest(con, run, sid, st["commit"]).get("convergence_review") if st.get("commit") else None
        if st.get("status") != "approved" or st.get("key") != convergence._key(con, run, lane) \
                or approved.get("key") != st.get("key") or not _current(con, run, lane, approved) or not _approves(gate):
            return [], (f"lane {sid} has no completed independent approval of its current revisions, contract and "
                        "requirements")
        out.append({"scope": sid, "tasks": lane["tasks"], "commit": st["commit"], "gate": gate["id"]})
    return out, None


def _reviewed(con, run: dict, scope: dict) -> tuple[dict, dict] | None:
    """The S-rebase approval record and its passing review gate, when it still speaks for what is accepted now."""
    approved = convergence.scope_state(state.get_run(con, run["id"]), SCOPE).get("approved") or {}
    if not approved.get("base") or not _current(con, run, scope, approved):
        return None
    gate = convergence._latest(con, run, SCOPE, approved["commit"]).get("convergence_review")
    return (approved, gate) if _approves(gate) else None


def _reference(con, run: dict, scope: dict) -> tuple[dict | None, str | None]:
    """The approved composition to compare with: an earlier approved or carried S-rebase of the same revisions,
    else the lanes' approvals (`commit` None: compose the accepted revisions on the run base)."""
    lanes, why = _lane_approvals(con, run, scope)
    if why:
        return None, why
    reviews = [g for g in convergence.scope_gates(con, run, SCOPE) if g["kind"] == "convergence_review"
               and g["status"] == "done" and g.get("review_status") == contract.COMPLETED]
    last = reviews[-1] if reviews else None
    if last and not _approves(last):
        return None, f"the last {SCOPE} review did not approve (gate {last['id']})"
    st = convergence.scope_state(run, SCOPE)
    approved, carried = st.get("approved") or {}, st.get("carry")
    if carried and carried["commit"] == approved.get("commit") and _current(con, run, scope, approved):
        return {"commit": carried["commit"], "base": carried["new_base"], "approved": carried["approved"]}, None
    reviewed = _reviewed(con, run, scope)
    if reviewed:
        approved, gate = reviewed
        return {"commit": approved["commit"], "base": approved["base"],
                "approved": [{"scope": SCOPE, "tasks": scope["tasks"], "commit": approved["commit"],
                              "gate": gate["id"]}]}, None
    return {"commit": None, "base": run["base_sha"], "approved": lanes}, None


def decide(con, run: dict, scope: dict, composed: dict) -> Decision:
    """Whether `composed` (the accepted revisions on the current compose base) carries the earlier approval."""
    reference, why = _reference(con, run, scope)
    if why:
        return Decision(why)
    repo = run["repo_root"]
    if reference["commit"] is None:
        old = convergence._compose(con, run, scope, base=reference["base"], detached="S-rebase-reference")
        if old["status"] != "composed":
            return Decision(f"the approved composition on {reference['base'][:12]} cannot be rebuilt: {old['detail']}")
        reference = {**reference, "commit": old["commit"]}
    new_base = integration.compose_base(run)
    approved = patch(repo, reference["base"], reference["commit"])
    new = patch(repo, new_base, composed["commit"])
    found = compare(approved, new, {**approved, **new}, patch(repo, reference["base"], new_base))
    return Decision(found.why, reference, found.identity, found.differing)


# ------------------------------------------------------------------ checks on the combined tree

def _declared_checks(con, run: dict, task_ids: list[str]) -> tuple[list[str], list[str]]:
    """(run-level checks, else the member tasks' declared checks), read from the database only."""
    run_checks = list((state.get_run(con, run["id"]).get("landing") or {}).get("run_checks") or [])
    if run_checks:
        return run_checks, []
    return [], list(dict.fromkeys(c for tid in task_ids for c in state.get_task(con, run["id"], tid)["checks"] or []))


def _commands(run: dict, commit: str, declared: tuple[list[str], list[str]]) -> list[str]:
    """What a carry runs on `commit`. Empty means nothing can be carried."""
    run_checks, task_checks = declared
    if run_checks:
        return run_checks + verification_coverage.supplemental_checks(Path(run["repo_root"]), commit, run_checks)
    return task_checks


def check_failure(con, run: dict, commit: str, commands: list[str]) -> str | None:
    """Run `commands` on a checkout of exactly `commit`; the failing check, else None. A failure that the new base
    shares still counts: a pre-existing failure never completes a carry."""
    checkout = None
    try:
        checkout = gates.detached_checkout(run, commit, f"carry-{uuid.uuid4().hex[:8]}", purpose="check",
                                           require_setup=True)
        outcome = gates.run_commands(con, run, commands, checkout, convergence._rev("carry", commit),
                                     {"id": None, "task_id": None}, check_tree=False)
    except (paths.GitError, Refused, OSError) as exc:
        return f"the checks could not run: {str(exc)[:200]}"
    finally:
        if checkout:
            gates.remove_checkout(run, checkout)
    if outcome["verdict"] == "PASS":
        return None
    failed = next((r for r in outcome.get("results") or [] if r["exit"] != 0), None)
    return (f"check `{failed['command']}` failed (exit {failed['exit']}, log {failed['log']})" if failed
            else str(outcome.get("summary"))[:300])


# ------------------------------------------------------------------ the S-rebase compose job

def attempt(con, run: dict, scope: dict, composed: dict, key: str) -> tuple[dict | None, str | None]:
    """Try to carry the approval onto `composed`. (job result, None) when the job is done here: carried, or
    discarded because something moved. (None, why) when the S-rebase review runs as before. Called by
    `convergence.job_converge` outside any transaction."""
    run = state.get_run(con, run["id"])
    st = convergence.scope_state(run, SCOPE)
    if convergence._defect_reports(con, run, scope):
        return None, None  # the job holds the scope for the disposition
    if st.get("carry_from") and st.get("tree") == composed["tree"] and not st.get("carry"):
        return None, None  # the same tree as an earlier S-rebase review: that review carries over (#452)
    try:
        # Anchored: a later compose moves the S-rebase branch, and this commit may be the next move's reference.
        paths.git(run["repo_root"], "update-ref", f"refs/office/{run['id'][:8]}/carry/{composed['commit']}",
                  composed["commit"])
        decision = decide(con, run, scope, composed)
    except paths.GitError as exc:
        return None, f"the patch could not be compared: {str(exc)[:200]}"
    if decision.why:
        return None, decision.why
    commit, sid = composed["commit"], scope["id"]
    declared = _declared_checks(con, run, scope["tasks"])
    commands = _commands(run, commit, declared)
    if not commands:
        return None, "there are no run-level or task checks to run on the new tree"
    with db.transaction(con, run["id"]):
        if convergence._key(con, state.get_run(con, run["id"]), scope) != key:
            return {"skipped": "scope changed while composing"}, None
        convergence._set_scope(con, run, sid, status="pending", key=key, carry_waiting=True,
                               detail=f"{WAITING} on composed {commit[:10]}")
        state.emit(con, run, "convergence.carry_waiting", f"{sid}: the patch is identical on the moved base; "
                   f"{WAITING} on composed {commit[:10]}", audience="runtime")
    failure = check_failure(con, run, commit, commands)
    if failure:
        return None, failure
    moved = integration.moved_base(con, state.get_run(con, run["id"]))
    with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
        run = state.get_run(con, run["id"])
        scope = convergence.find_scope(con, run, sid)
        if scope is None or convergence._key(con, run, scope) != key:
            return {"skipped": "scope changed while the carry checks ran"}, None
        if moved:
            queued = state.enqueue(con, run, "auto_rebase", {"onto": moved},
                                   dedup_key=f"auto_rebase:{run['id']}:{moved}", max_attempts=1)
            detail = (f"the default branch moved to {moved[:12]} while the carry checks ran: "
                      + ("rebasing onto it and deciding again" if queued else "office land --rebase decides it again"))
            convergence._set_scope(con, run, sid, status="pending" if queued else "blocked", carry_waiting=None,
                                   detail=detail)
            state.emit(con, run, "convergence.carry_discarded", f"{sid}: carry discarded: {detail}")
            return {"status": "discarded", "moved": moved}, None
        if convergence._defect_reports(con, run, scope):
            convergence._set_scope(con, run, sid, status="pending", key=None, carry_waiting=None,
                                   detail="executor defect disposition pending")
            return {"skipped": "executor defect disposition pending"}, None
        if _reference(con, run, scope)[1] or _declared_checks(con, run, scope["tasks"]) != declared:
            convergence._requeue(con, run, scope, "approvals or checks changed while the carry checks ran")
            return {"status": "discarded"}, None
        record = {"approved": decision.reference["approved"], "reference": decision.reference["commit"],
                  "commit": commit, "tree": composed["tree"], "old_base": decision.reference["base"],
                  "new_base": integration.compose_base(run), "identity": decision.identity, "checks": commands,
                  "at": now_iso()}
        convergence._set_scope(con, run, sid, commit=commit, tree=composed["tree"], branch=composed["branch"],
                               key=key, base=record["new_base"], carry=record, carry_waiting=None, carry_from=None,
                               hold_key=None, fallback_available=False, fallback_kind=None,
                               reviewed_versions=convergence._contract_versions(con, run, scope),
                               reviewed_requirements=run["requirements_version"])
        state.emit(con, run, "convergence.carry_approved", f"{sid}: approval carried onto {record['new_base'][:12]} "
                   f"over an identical patch (composed {commit[:10]}, patch identity {record['identity']})",
                   payload=record, audience="runtime")
        convergence._converge_scope(con, run, scope, basis="carried",
                                    detail=f"carried the earlier approval over an identical patch onto "
                                           f"{record['new_base'][:12]}")
    return {"status": "carried", "tree": composed["tree"]}, None


def rebase_refused(con, run: dict, detail: str) -> None:
    """The automatic rebase a discarded carry queued was refused: the S-rebase scope says so. Caller holds tx."""
    st = convergence.scope_state(state.get_run(con, run["id"]), SCOPE)
    if contract.has_rebase_carry(run) and st.get("status") == "pending":
        convergence._set_scope(con, run, SCOPE, status="blocked", detail=detail)


# ------------------------------------------------------------------ landing

def carried_for(con, run: dict, task_id: str) -> dict | None:
    """What the land comment of `task_id` states when the current S-rebase composition is a carry, else None."""
    run = state.get_run(con, run["id"])
    st = convergence.scope_state(run, SCOPE)
    record = st.get("carry")
    scope = convergence.find_scope(con, run, SCOPE)
    approved = st.get("approved") or {}
    if not record or scope is None or st.get("status") != "approved" \
            or record["new_base"] != integration.compose_base(run) or st.get("key") != convergence._key(con, run, scope) \
            or record["commit"] != approved.get("commit") or not _current(con, run, scope, approved):
        return None  # a repair accepted since the carry was never compared with it
    entry = next((a for a in record["approved"] if task_id in a["tasks"]), None)
    return entry and {"commit": entry["commit"], "gate": entry["gate"], "new_base": record["new_base"],
                      "identity": record["identity"]}


def prove_head(con, run: dict, task: dict, head: str, base: str) -> dict:
    """The head update-branch made on a task PR lands the approved patch on the new default branch, and the checks
    pass on it; returns what the land comment states. Refuses otherwise: nothing is merged."""
    tid, repo = task["id"], run["repo_root"]
    number = (task.get("pr") or {}).get("number")

    def refuse(why: str, next_step: str | None = None) -> Refused:
        if next_step is None:
            next_step = "office land --rebase"
            if any((t.get("pr") or {}).get("merged") for t in state.tasks(con, run["id"])):
                next_step += (f"; it refuses once task PRs are merged, so then merge #{number} by hand and office close "
                              f"--landed-externally {number}")
        return Refused("approval-not-carried", f"{tid} #{number}: the updated head {head[:12]} does not carry the "
                       f"approval: {why}", preserved="nothing merged by this step", next_step=next_step)

    branch = state.get_dispatch(con, task["current_dispatch_id"])["branch"]
    fetched = subprocess.run(["git", "-C", repo, "fetch", "-q", "origin", base, branch], capture_output=True)
    if fetched.returncode != 0:
        raise refuse(f"could not fetch origin/{base} and {branch}", "office land again")
    new_base = paths.git(repo, "rev-parse", f"origin/{base}")
    accepted = integration.accepted_set(con, run) or []
    commits = {t["id"]: con.execute("SELECT commit_sha FROM revisions WHERE id=?",
                                    (t["accepted_revision_id"],)).fetchone()[0] for t in accepted}
    reviewed = integration.final_commit(con, run)
    # A restacked or recovered branch holds the head Office pushed, not the accepted commit itself.
    pushed = [(task.get("pr") or {}).get(k, {}).get("commit") for k in ("recovered", "recovering", "restacked")]
    mine = next((c for c in [*pushed, commits[tid]] if c and gates._is_ancestor(run, c, head)), None)
    if not reviewed or not mine or not gates._is_ancestor(run, new_base, head):
        raise refuse(f"it does not contain both origin/{base} and the branch Office pushed, or there is no accepted "
                     "integration")
    merged = [t["id"] for t in accepted if (state.get_task(con, run["id"], t["id"]).get("pr") or {}).get("merged")]
    ref_base = integration.compose_base(run)

    proof = {"id": "carry-proof", "tasks": list(commits)}

    def compose(task_ids: list[str], onto: str) -> dict:
        if not task_ids:
            return {"commit": onto}
        done = convergence._compose(con, run, {**proof, "tasks": task_ids}, base=onto,
                                    detached=f"carry-proof-{uuid.uuid4().hex[:8]}")
        if done["status"] != "composed":
            raise refuse(done["detail"])
        return done

    try:
        landed = compose(merged, ref_base)["commit"]
        approved = patch(repo, landed, reviewed)
        combined = compose(list(commits), new_base)
        new = patch(repo, new_base, combined["commit"])
        found = compare(approved, new, patch(repo, ref_base, reviewed), patch(repo, landed, new_base))
        if found.why:
            raise refuse(found.why)
        alone = integration._merge_tree(repo, new_base, mine)
        if alone[1] or alone[0] != paths.git(repo, "rev-parse", f"{head}^{{tree}}"):
            raise refuse(f"its tree is not origin/{base} plus the accepted revision")
    except paths.GitError as exc:
        raise refuse(f"the patch could not be compared: {str(exc)[:200]}") from exc
    # The build and the checks run on the new combined tree: one PR head of a stack holds only part of the run.
    built = convergence._check_production_build(con, run, proof, combined, f"carry-{uuid.uuid4().hex[:8]}")
    if built["status"] != "composed":
        raise refuse(built["detail"])
    commands = _commands(run, combined["commit"], _declared_checks(con, run, list(commits)))
    if not commands:
        raise refuse("there are no run-level or task checks to run on the new tree")
    failure = check_failure(con, run, combined["commit"], commands)
    if failure:
        raise refuse(failure)
    refetched = subprocess.run(["git", "-C", repo, "fetch", "-q", "origin", base], capture_output=True)
    if refetched.returncode != 0:
        raise refuse(f"could not fetch origin/{base} again after the checks", "office land again")
    if paths.git(repo, "rev-parse", f"origin/{base}") != new_base:
        raise refuse(f"origin/{base} moved again while the checks ran", "office land again")
    scope = convergence.find_scope(con, run, SCOPE) or {  # an unmoved run has no S-rebase scope
        "id": SCOPE, "tasks": list(commits), "lanes": [s["id"] for s in convergence.lanes(con, run)]}
    reviewed_here = _reviewed(con, run, scope)
    if reviewed_here and reviewed_here[0]["base"] == new_base:  # reviewed on this very base: `office land --rebase`
        reference, why = {"approved": [{"commit": reviewed_here[0]["commit"], "gate": reviewed_here[1]["id"],
                                        "tasks": scope["tasks"]}]}, None
    else:
        reference, why = _reference(con, run, scope)
    entry = None if why else next((a for a in reference["approved"] if tid in a["tasks"]), None)
    if entry is None:
        raise refuse(why or "no approval covers it")
    return {"commit": entry["commit"], "gate": entry["gate"], "new_base": new_base, "identity": found.identity}
