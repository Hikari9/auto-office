"""Carry an approval over a moved default branch (#1719).

When the default branch moves after the run was approved, `office land --rebase` moves the compose base and the
S-rebase scope composes the accepted revisions onto it. A run that pinned `gates.rebase_carry` approves that
composition without a new review when its patch on the new base is identical to the approved one and the checks
pass on the new tree. A patch that differs gets one S-rebase review of only the difference, while the difference
stays small. Everything else keeps the full S-rebase review. `office land` applies the carry proof to the head
GitHub's update-branch makes. A move that conflicts reopens the first task that conflicts, to resolve it.

A patch is the whole change of a composition against its own base: (old mode, old blob, new mode, new blob) per
changed path, never a git patch-id. An identical patch can still be a different change when the run and the
default branch's move both touch one of PATH_CLASSES. Nothing is carried over a change that holds a file name that is
not valid UTF-8, since git cannot be asked for such a path by the name shown.

No function here is called with a database transaction open around git or check work.
"""
from __future__ import annotations

import os
import subprocess
import uuid
import difflib
from dataclasses import dataclass
from pathlib import Path

from office import (contract, convergence, db, gates, integration, lane_repair, paths, state, storage_rules,
                    verification_coverage, version, visual_carry)
from office.state import Refused
from office.util import dumps, now_iso, sha256_obj

SCOPE = "S-rebase"
WAITING = "carry waiting for checks"
DIFFERENCE = "difference review"
CONFLICT = "rebase conflict"
# The difference one focused read can judge; a larger resolution is new design work and gets the full review.
MAX_DIFFERENCE_LINES = 150
MAX_DIFFERENCE_PATHS = 8
NOT_UTF8 = "a compared change holds a file whose name is not valid UTF-8"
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


def _diff_tree(repo: Path | str, base: str, head: str) -> list[bytes]:
    """The raw NUL-separated fields of `base..head`: metadata and name by turns."""
    proc = subprocess.run(["git", "-C", str(repo), "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
                           "--full-index", base, head], capture_output=True)
    if proc.returncode != 0:
        raise paths.GitError(("diff-tree", base, head), proc.returncode, proc.stderr.decode(errors="replace").strip())
    return proc.stdout.split(b"\0")


def _name(raw: bytes) -> str:
    """A file name as text. One that is not valid UTF-8 is escaped behind "//", which no git path starts with, so it
    never reads as a valid name spelled like the escape."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return "//" + raw.replace(b"\\", b"\\\\").decode("utf-8", "backslashreplace")


def patch(repo: Path | str, base: str, head: str) -> dict[str, tuple[str, str, str, str, str]]:
    """path -> (status, old mode, old blob, new mode, new blob) of everything `head` changes against `base`."""
    fields = _diff_tree(repo, base, head)
    out = {}
    for meta, path in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, old, new, status = meta.decode().lstrip(":").split(" ")
        out[_name(path)] = (status[0], old_mode, old, new_mode, new)
    return out


def _not_utf8(repo: Path | str, *spans: tuple[str, str]) -> set[str]:
    """As `patch` shows them, the paths of these (base, head) changes whose real name is not valid UTF-8. git cannot be
    asked for one by the name shown: nothing is carried over them."""
    return {_name(name) for base, head in spans
            for name in _diff_tree(repo, base, head)[1::2] if name.decode("utf-8", "replace").encode() != name}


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

def _passed(gate: dict | None) -> bool:
    return bool(gate and gate["status"] == "done" and gate["verdict"] == "APPROVED"
                and gate.get("review_status") == contract.COMPLETED)


def _approves(gate: dict | None) -> bool:
    return _passed(gate) and gate.get("independence") in _INDEPENDENT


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
    if _not_utf8(repo, (reference["base"], reference["commit"]), (new_base, composed["commit"]),
                 (reference["base"], new_base)):
        return Decision(NOT_UTF8)
    found = compare(approved, new, {**approved, **new}, patch(repo, reference["base"], new_base))
    return Decision(found.why, reference, found.identity, found.differing)


# ------------------------------------------------------------------ the difference review

def _unchanged_contract(con, run: dict, scope: dict, approved: dict) -> bool:
    """No member contract, acceptance or requirements version changed since this approval. The accepted revisions
    may have: a conflict repair is the difference under review."""
    return (approved.get("versions") == convergence._contract_versions(con, run, scope)
            and approved.get("requirements") == state.get_run(con, run["id"])["requirements_version"])


def _approved_composition(con, run: dict, scope: dict) -> tuple[dict | None, str | None]:
    """The latest approved composition a difference can build on: {commit, base, approved: [...]}, else why none. An
    earlier carried or approved S-rebase, else the lanes' approved commits combined on their base."""
    st = convergence.scope_state(state.get_run(con, run["id"]), SCOPE)
    record, carried = st.get("approved") or {}, st.get("carry")
    if record.get("base") and _unchanged_contract(con, run, scope, record):
        if carried and carried["commit"] == record.get("commit"):
            return {"commit": carried["commit"], "base": carried["new_base"], "approved": carried["approved"]}, None
        gate = convergence._latest(con, run, SCOPE, record["commit"]).get("convergence_review")
        if _approves(gate):
            return {"commit": record["commit"], "base": record["base"],
                    "approved": [{"scope": SCOPE, "tasks": scope["tasks"], "commit": record["commit"],
                                  "gate": gate["id"]}]}, None
    approvals, bases, heads, shared = [], [], [], {}
    for lane in convergence.lanes(con, run):
        sid = lane["id"]
        st = convergence.scope_state(state.get_run(con, run["id"]), sid)
        record = st.get("approved") or {}
        gate = convergence._latest(con, run, sid, record["commit"]).get("convergence_review") \
            if record.get("commit") else None
        if st.get("status") != "approved" or record.get("tasks") != lane["tasks"] or not _approves(gate) \
                or not _unchanged_contract(con, run, lane, record):
            return None, f"lane {sid} has no independent approval of its current contract and requirements"
        approvals.append({"scope": sid, "tasks": lane["tasks"], "commit": record["commit"], "gate": gate["id"]})
        bases.append(record.get("base") or run["base_sha"])
        heads.append((sid, record["commit"]))
        shared[sid] = {p for tid in lane["tasks"]
                       for p in integration.shared_paths(state.get_task(con, run["id"], tid))}
    base = bases[0]
    for other in bases[1:]:  # every base is a commit of the default branch, which only moves forward
        base = other if gates._is_ancestor(run, base, other) else base
    try:
        commit = integration.combine(run, [("base", base), *heads], shared=shared)
    except integration.CombineConflict as exc:
        return None, f"the approved lanes cannot be composed again: {str(exc)[:200]}"
    return {"commit": commit, "base": base, "approved": approvals}, None


def _diff(repo: Path | str, base: str, head: str, path: str, *options: str) -> str:
    return paths.git(repo, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", *options,
                     base, head, "--", f":(literal){path}")


def _signed_lines(repo: Path | str, base: str, head: str, path: str) -> list[str] | None:
    """The added and removed lines of one path in file order, else None for a file git cannot show as text."""
    header, mark, body = _diff(repo, base, head, path, "-U0").partition("\n@@")
    if not mark and "Binary files " in header:
        return None
    return [line for line in (mark + body).splitlines() if line[:1] in ("+", "-")]


def _difference_lines(repo: Path | str, record: dict) -> int | None:
    """What is new since the approval on the differing paths: the default branch's changed lines, plus the lines by
    which the run's own patch changed. None when a path cannot be read as text."""
    total = 0
    for path in record["paths"]:
        old = _signed_lines(repo, record["reference_base"], record["reference"], path)
        new = _signed_lines(repo, record["base"], record["commit"], path)
        move = _signed_lines(repo, record["reference_base"], record["base"], path)
        if old is None or new is None or move is None:
            return None
        # In order, so a resolution that only moves the run's lines around is counted too.
        changed = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
        total += sum(i2 - i1 + j2 - j1 for tag, i1, i2, j1, j2 in changed if tag != "equal") + len(move)
    return total


def difference(con, run: dict, scope: dict, composed: dict) -> tuple[dict | None, str | None]:
    """(what the S-rebase review of only the difference covers, None), else (None, why the full review runs)."""
    reference, why = _approved_composition(con, run, scope)
    if why:
        return None, why
    repo = run["repo_root"]
    new_base = integration.compose_base(run)
    approved = patch(repo, reference["base"], reference["commit"])
    new = patch(repo, new_base, composed["commit"])
    found = compare(approved, new, {**approved, **new}, patch(repo, reference["base"], new_base))
    # git cannot be asked for such a path by the name `patch` shows, so its diffs would read as unchanged.
    raw = _not_utf8(repo, (reference["base"], reference["commit"]), (new_base, composed["commit"]),
                    (reference["base"], new_base))
    if raw:
        return None, ("the difference includes a file whose name is not valid UTF-8"
                      if raw & set(found.differing) else NOT_UTF8)
    if not found.differing:
        return None, None
    if len(found.differing) > MAX_DIFFERENCE_PATHS:
        return None, (f"the difference spans {len(found.differing)} paths, past the {MAX_DIFFERENCE_PATHS} a "
                      "difference review covers")
    record = {"commit": composed["commit"], "tree": composed["tree"], "base": new_base,
              "reference": reference["commit"], "reference_base": reference["base"],
              "approved": reference["approved"], "paths": list(found.differing),
              "unchanged": sorted(set(new) - set(found.differing)), "why": found.why,
              "versions": convergence._contract_versions(con, run, scope),
              "requirements": state.get_run(con, run["id"])["requirements_version"]}
    lines = _difference_lines(repo, record)
    if lines is None:
        return None, "the difference includes a file git cannot show as text"
    if lines > MAX_DIFFERENCE_LINES:
        return None, (f"the difference is {lines} changed lines, past the {MAX_DIFFERENCE_LINES} a difference "
                      "review covers")
    record["lines"] = lines
    if len(difference_text(run, record)) > gates.MAX_DIFF_CHARS:  # the line limit does not bound the patches
        return None, "the difference's patches are too large to show whole in one brief"
    paths.git(repo, "update-ref", f"refs/office/{run['id'][:8]}/carry/{reference['commit']}", reference["commit"])
    return record, None


def kept_difference(con, run: dict, scope: dict, st: dict, composed: dict) -> dict | None:
    """The scope's recorded difference when it still describes this composition."""
    prior = st.get("difference")
    if prior and prior["tree"] == composed["tree"] and _unchanged_contract(con, run, scope, prior):
        return prior
    return None


def built_on(record: dict) -> str:
    """"approved commit <sha> (gate <id>)" of each approval a difference review builds on."""
    return ", ".join(f"approved commit {a['commit']} (gate {a['gate']}{a.get('degraded', '')})" for a in record["approved"])


def degraded_note(gate: dict) -> str:
    """What a land comment adds to the gate of a review that was not independent."""
    return ", a degraded, non-independent orchestrator fallback" if gate.get("independence") == contract.DEGRADED else ""


def difference_text(run: dict, record: dict) -> str:
    """The part of the S-rebase review brief that replaces the full diff."""
    repo = run["repo_root"]
    old_base, old, base, commit = (record[k] for k in ("reference_base", "reference", "base", "commit"))
    out = [f"DIFFERENCE REVIEW: the run's change was approved earlier and now lands on a newer default branch. It builds "
           f"on {built_on(record)}. Review ONLY the difference below, {len(record['paths'])} path(s) and "
           f"{record['lines']} changed line(s): does the change still hold on the new default branch, and is every "
           "resolution right.",
           f"WHY IT DIFFERS: {record['why']}",
           "UNCHANGED: the rest of the change was approved earlier and is unchanged: "
           + (", ".join(record["unchanged"]) or "no other path"),
           f"The full checkout stays readable. Approved composition {old} on base {old_base}; new composition "
           f"{commit} on base {base}."]
    for path in record["paths"]:
        out.append(f"\nPATH {path}")
        for title, a, b in (("APPROVED PATCH", old_base, old), ("NEW PATCH", base, commit),
                            ("DEFAULT BRANCH CHANGE", old_base, base)):
            out += [f"{title} (git diff {a[:12]} {b[:12]}):", _diff(repo, a, b, path) or "(no change)"]
    return "\n".join(out)  # never cut: `difference` refuses one too large to show whole


def _s_rebase_approval(con, run: dict) -> tuple[dict, dict, dict] | None:
    """(run, scope state, scope) when S-rebase holds an approval of what is accepted now on the compose base. A
    "waived" scope counts too: its callers check the code approval, and the land comment names the waiver."""
    run = state.get_run(con, run["id"])
    st = convergence.scope_state(run, SCOPE)
    scope = convergence.find_scope(con, run, SCOPE)
    approved = st.get("approved") or {}
    if scope is None or st.get("status") not in ("approved", "waived") \
            or st.get("key") != convergence._key(con, run, scope) or approved.get("base") != integration.compose_base(run) or not _current(con, run, scope, approved):
        return None  # a repair accepted since was never compared with it
    return run, st, scope


def difference_for(con, run: dict, task_id: str) -> dict | None:
    """What the land comment of `task_id` states when a difference review approved the current S-rebase
    composition: {gate, round, built_on, new_base, identity}."""
    found = _s_rebase_approval(con, run)
    if not found:
        return None
    run, st, scope = found
    record = st.get("difference")
    if not record or st.get("carry") or record["tree"] != st.get("tree") or task_id not in scope["tasks"]:
        return None
    gate = convergence._latest(con, run, SCOPE, st["commit"]).get("convergence_review")
    return {"gate": gate["id"], "round": gate["round"], "degraded": degraded_note(gate), "built_on": built_on(record),
            **_landed_patch(run, st["commit"])} if _passed(gate) else None


def _landed_patch(run: dict, commit: str) -> dict:
    """The new base and the identity of the patch that `commit` lands on it."""
    base = integration.compose_base(run)
    return {"new_base": base, "identity": identity_of(patch(run["repo_root"], base, commit))}


def moved_for(con, run: dict, task_id: str) -> dict | None:
    """What the land comment of `task_id` states on a moved run with neither a carry nor a difference review:
    {earlier, gate, round, degraded, covering, waiver, new_base, identity}, else None on an unmoved run. `gate` is
    the full review that approved the moved composition: S-rebase's own, else that of the `covering` lane, whose
    review judged this exact tree. `waiver` is the S-rebase code review waiver, when that let it land."""
    run = state.get_run(con, run["id"])
    if integration.compose_base(run) == run["base_sha"]:
        return None
    st = convergence.scope_state(run, SCOPE)
    commit = st["commit"]
    gate = convergence._latest(con, run, SCOPE, commit).get("convergence_review")
    waiver = None if _passed(gate) else convergence.waiver_for(con, run, SCOPE, "convergence_review", commit)
    covering = None
    if not _passed(gate) and not waiver and st.get("covered_by"):
        covered = convergence.scope_state(run, st["covered_by"])
        found = convergence._latest(con, run, st["covered_by"], covered["commit"]).get("convergence_review")
        if covered.get("tree") == st.get("tree") and _passed(found):
            covering, gate = st["covered_by"], found
    passed = _passed(gate)
    earlier = []
    for lane in convergence.lanes(con, run):
        if task_id not in lane["tasks"]:
            continue
        approved = (convergence.scope_state(run, lane["id"]).get("approved") or {}).get("commit")
        lane_gate = convergence._latest(con, run, lane["id"], approved).get("convergence_review") if approved else None
        if covering:  # the lane's latest review is the one named as running there: the earlier one precedes it
            before = [g for g in convergence.scope_gates(con, run, lane["id"])
                      if g["kind"] == "convergence_review" and _passed(g) and g["id"] != gate["id"]]
            lane_gate = before[-1] if before else None
            approved = lane_gate and lane_gate["input_key"].split(":", 1)[1]
        if _passed(lane_gate):
            earlier.append({"commit": approved, "gate": lane_gate["id"], "degraded": degraded_note(lane_gate)})
    return {"earlier": built_on({"approved": earlier}) if earlier else None,
            "gate": gate["id"] if passed else None, "round": gate["round"] if passed else None,
            "degraded": degraded_note(gate) if passed else "", "covering": covering, "waiver": waiver,
            **_landed_patch(run, commit)}


def visual_waivers(con, run: dict, task_id: str) -> list[dict]:
    """A waiver of S-rebase's own visual gate on the current composition, which no lane gate carries. It is named
    however S-rebase's code was settled: carried, reviewed as a difference, or reviewed in full."""
    found = _s_rebase_approval(con, run)
    if not found or task_id not in found[2]["tasks"]:
        return []
    waiver = convergence.waiver_for(con, found[0], SCOPE, "visual", found[1]["commit"])
    return [waiver] if waiver else []


# ------------------------------------------------------------------ a conflicting move

def conflict_on(con, run: dict, found: dict, base: str) -> dict:
    """The conflict `convergence._compose` reported on `base`, with the commit its task has to merge. That is the base,
    unless the base alone conflicts elsewhere or not at all (the task carries, or collides with, an earlier task's
    work): then it is the base with the earlier tasks composed on it. Runs git, so call it outside a transaction."""
    task = state.get_task(con, run["id"], found["task"])
    commit = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (task["accepted_revision_id"],)).fetchone()[0]
    alone = integration._merge_tree(run["repo_root"], base, commit)[1]
    merge = base if alone and set(alone) <= set(found["files"]) else found["before"]
    paths.git(run["repo_root"], "update-ref", f"refs/office/{run['id'][:8]}/carry/{merge}", merge)
    return {**found, "base": base, "merge": merge}


def reopen_conflict(con, run: dict, found: dict) -> None:
    """Reopen the first task that conflicts on the moved base, for its executor to resolve. Other accepted tasks reopen
    only through the stale-dependency rule. Caller holds the transaction."""
    run = state.get_run(con, run["id"])
    tid, files = found["task"], ", ".join(found["files"]) or "files"
    task = state.get_task(con, run["id"], tid)
    base, merge = found["base"], found["merge"]
    landing = dict(run.get("landing") or {})
    landing["rebase"] = {**(landing.get("rebase") or {}), "repair": {"task": tid, "merge": merge,
                                                                    "files": found["files"]}}
    state.update_run(con, run["id"], landing=landing)
    reason = f"{CONFLICT}: {tid} conflicts with base {base[:12]} on {files}"
    state.update_task(con, run["id"], tid, status="changes_required", pause_reason=reason)
    state.emit(con, run, "task.rebase_conflict", f"{reason}; its rerun gets the conflict to resolve", task_id=tid)
    did = task.get("current_dispatch_id")
    if gates.worker_live(con, did):
        from office import dispatch
        dispatch.relet_released_lease(con, run, task)
        # The live session submits against the new base, so the default branch's files are not counted as its own.
        con.execute("UPDATE dispatches SET base_commit=? WHERE id=?", (merge, did))
        state.enqueue(con, run, "notify_worker", {"dispatch_id": did, "task_id": tid, "text":
                      f"{reason}. Run `git merge {merge}`, resolve the conflicts, commit the merge, run your checks, "
                      "then office submit."}, dedup_key=f"notify:rebase:{tid}:{merge}", max_attempts=1)


def outstanding_repair(con, run: dict, task_id: str) -> str | None:
    """The commit `task_id` has to merge to resolve its recorded rebase conflict, else None. The record is never
    cleared, so it is judged here: it is over once the task's accepted revision contains its commit. When a task composed
    into that commit has another accepted revision since, or is cancelled, the composition is made again from the current
    ones, without the cancelled task and without a task that still holds its work."""
    repair = ((run.get("landing") or {}).get("rebase") or {}).get("repair") or {}
    if repair.get("task") != task_id:
        return None
    merge, base = repair["merge"], integration.compose_base(run)
    try:
        gone, live = _gone(con, run), _live_commits(con, run)
    except paths.GitError:
        return None  # the bare base, which holds no removed work
    taken_out = _removal_record(con, run)["taken"]
    composed, replaced = [("rebased default branch", base)], False
    for task in state.tasks(con, run["id"]):
        commits = {r["id"]: r["commit_sha"] for r in con.execute(
            "SELECT id, commit_sha FROM revisions WHERE run_id=? AND task_id=?", (run["id"], task["id"]))}
        accepted = commits.get(task["accepted_revision_id"])
        if task["id"] == task_id:
            if accepted and gates._is_ancestor(run, merge, accepted):
                return None  # the repair is accepted
            continue
        cancelled = task["status"] == "cancelled"
        current = not cancelled and bool(accepted) and gates._is_ancestor(run, accepted, merge)
        if not current and not any(gates._is_ancestor(run, c, merge) and not gates._is_ancestor(run, c, base)
                                   for c in commits.values()):
            continue  # this task is not part of `merge`
        replaced = replaced or not current
        try:
            holds = accepted and not cancelled and (
                _removed_work(run, accepted, gone, live, taken_out) or {}).get("paths")
        except paths.GitError:
            return None
        replaced = replaced or bool(holds)
        if accepted and not cancelled and not holds:
            composed.append((task["id"], accepted))
    if not replaced:
        return merge
    try:
        return integration.combine(run, composed, shared={
            t["id"]: integration.shared_paths(t) for t in state.tasks(con, run["id"])})
    except (integration.CombineConflict, paths.GitError):
        return None  # the bare base: the rerun hands its executor that conflict


# ------------------------------------------------------------------ a removed task's work
#
# The run's landing keeps under REMOVED: `checked` (commit -> the removed tasks it was judged against and those it
# still holds), `taken` (removed task -> its work and the commits that took it out), `notes` (what a brief says) and
# `waiting` (a live repair not yet told to take work out: another task's live lease holds one of the files).
# Git runs outside transactions, so a transaction reads only the recorded verdict.

REMOVED = "removed_work"


def _removal_record(con, run: dict) -> dict:
    found = (state.get_run(con, run["id"]).get("landing") or {}).get(REMOVED) or {}
    return {key: dict(found.get(key) or {}) for key in ("checked", "taken", "notes", "waiting")}


def _save_removal(con, run: dict, record: dict) -> None:
    landing = dict(state.get_run(con, run["id"]).get("landing") or {})
    state.update_run(con, run["id"], landing={**landing, REMOVED: record})


def _judges_removal(con, run: dict) -> bool:
    """A run that carries approvals, and a run with a lane repair: both build on commits of other tasks, so neither may
    keep a removed task's work (#1719)."""
    return contract.has_rebase_carry(run) or (contract.has_lane_repair(run) and any(
        lane_repair.is_repair(t) for t in state.tasks(con, run["id"])))


def _removed_tasks(con, run: dict) -> list[str]:
    """The removed tasks that have a commit, in a run that judges removed work."""
    if not _judges_removal(con, run):
        return []
    return [r[0] for r in con.execute(
        "SELECT DISTINCT t.id FROM tasks t JOIN revisions r ON r.run_id=t.run_id AND r.task_id=t.id "
        "WHERE t.run_id=? AND t.status='cancelled' ORDER BY t.id", (run["id"],))]


def holds_removals(con, run: dict) -> bool:
    """Some task with a commit is removed, so a worktree built before that may hold its work. Reads the database only."""
    return bool(_removed_tasks(con, run))


def removal_verdict(con, run: dict, commit: str) -> str:
    """"clean", "held" (it holds removed work) or "unchecked". Reads the database only."""
    removed = _removed_tasks(con, run)
    if not removed:
        return "clean"
    seen = _removal_record(con, run)["checked"].get(commit)
    if seen is None or not set(removed) <= set(seen["removed"]):
        return "unchecked"
    return "held" if set(seen["held"]) & set(removed) else "clean"


def removal_pending(con, run: dict) -> bool:
    """An accepted revision has no clean verdict yet, so nothing composes the accepted revisions."""
    if not _removed_tasks(con, run):
        return False
    return any(removal_verdict(con, run, r[0]) != "clean" for r in con.execute(
        "SELECT r.commit_sha FROM tasks t JOIN revisions r ON r.id=t.accepted_revision_id "
        "WHERE t.run_id=? AND t.status='accepted'", (run["id"],)).fetchall())


def queue_removal_check(con, run: dict, commit: str = "", *, retry: bool = False) -> None:
    """Queue `check_removed`, if a task with commits is removed; `retry` queues it again after it failed for good.
    Caller holds the transaction."""
    removed = _removed_tasks(con, run)
    if removed:
        again = f":retry:{uuid.uuid4().hex[:6]}" if retry else ""
        state.enqueue(con, run, "converge", {"removal": commit}, max_attempts=2,
                      dedup_key=f"removal:{run['id']}:p{run['plan_version']}:{','.join(removed)}:{commit}{again}")


def unjudged(con, run: dict) -> list[str]:
    """The submitted or accepted tasks whose latest commit has no verdict yet. Reads the database only."""
    if not _removed_tasks(con, run):
        return []
    return [tid for tid, commit in con.execute(
        "SELECT t.id, r.commit_sha FROM tasks t JOIN revisions r ON r.id=t.current_revision_id "
        "WHERE t.run_id=? AND t.status IN ('submitted','accepted') ORDER BY t.id", (run["id"],)).fetchall()
        if removal_verdict(con, run, commit) == "unchecked"]


def removal_stuck(con, run: dict) -> str | None:
    """Why the removed-work check left tasks unjudged for good, else None. A task whose revision still has a gate to run
    is not stuck (that gate's job judges it), and only the newest check job says whether checking failed. Reads the
    database only."""
    waiting = [tid for tid in unjudged(con, run) if not con.execute(
        "SELECT 1 FROM gates g JOIN tasks t ON t.run_id=g.run_id AND t.id=g.task_id "
        "AND t.current_revision_id=g.revision_id WHERE g.run_id=? AND g.task_id=? "
        "AND g.status IN ('waiting','queued','running') LIMIT 1", (run["id"], tid)).fetchone()]
    last = con.execute("SELECT status, error FROM outbox WHERE run_id=? AND kind='converge' AND payload_json LIKE ? "
                       "ORDER BY created_at DESC LIMIT 1", (run["id"], '%"removal"%')).fetchone()
    if not waiting or not last or last[0] != "failed":
        return None
    return f"the removed-work check failed for {', '.join(waiting)}: {(last[1] or 'no error recorded')[:160]}"


def _gone(con, run: dict) -> dict[str, str]:
    """commit -> removed task, for each removed revision that changed something the compose base has not."""
    if not _judges_removal(con, run):
        return {}
    base = integration.compose_base(run)
    rows = con.execute("SELECT r.commit_sha, r.base_commit, t.id FROM tasks t JOIN revisions r ON r.run_id=t.run_id "
                       "AND r.task_id=t.id WHERE t.run_id=? AND t.status='cancelled' ORDER BY r.seq",
                       (run["id"],)).fetchall()
    return {commit: tid for commit, started, tid in rows
            if started and patch(run["repo_root"], started, commit) and not gates._is_ancestor(run, commit, base)}


def _live_commits(con, run: dict) -> list[str]:
    return [r[0] for r in con.execute(
        "SELECT r.commit_sha FROM revisions r JOIN tasks t ON t.run_id=r.run_id AND t.id=r.task_id "
        "WHERE r.run_id=? AND t.status!='cancelled' ORDER BY r.seq", (run["id"],)).fetchall()]


def _entries(repo: Path | str, commit: str, names) -> dict[str, str]:
    """path -> "mode type blob" at `commit`, for those of `names` it has. The whole tree is listed, so no path goes on a
    command line, and names read as `patch` reads them, so one that is not UTF-8 is still found."""
    wanted = set(names)
    if not wanted:
        return {}
    proc = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", commit], capture_output=True)
    if proc.returncode != 0:
        raise paths.GitError(("ls-tree", commit), proc.returncode, proc.stderr.decode(errors="replace").strip())
    rows = (row.partition(b"\t") for row in proc.stdout.split(b"\0"))
    return {path: meta.decode() for meta, _, raw in rows if (path := _name(raw)) in wanted}


def _office_commit(run: dict, tree: str, parents: list[str], subject: str) -> str:
    repo = run["repo_root"]
    return paths.git(repo, "commit-tree", tree, *(a for p in parents for a in ("-p", p)), "-m",
                     f"{subject}\n\n{paths.office_trailer(run['id'])}",
                     env={**os.environ, **paths.commit_identity_env(repo)})


def _reaches(run: dict, ancestor: str, commit: str) -> bool:
    """`gates._is_ancestor`, but a git failure raises: it answers False then, which here would read as clean."""
    if gates._is_ancestor(run, ancestor, commit):
        return True
    paths.git(run["repo_root"], "rev-list", "-n", "1", f"{ancestor}..{commit}")
    return False


def _newest(run: dict, commits: list[str]) -> list[str]:
    return [c for c in commits if not any(o != c and _reaches(run, c, o) for o in commits)]


def _span(run: dict, tips: list[str], gone: dict[str, str], live: list[str], done=()) -> tuple[str | None, str | None]:
    """(where the removed work at `tips` started, where it ended), without what `done` already took out.
    (None, None) when git cannot separate it."""
    repo, base = run["repo_root"], integration.compose_base(run)
    # A live revision without removed history is live work, which the removed work is measured from.
    clean = [c for c in live if not any(_reaches(run, g, c) for g in gone)]
    try:
        after = integration.combine(run, [(gone[c], c) for c in tips])
        marks = paths.git(repo, "rev-list", "--boundary", after, f"^{base}",
                          *(f"^{c}" for c in [*clean, *done])).split()
        before = integration.combine(run, [("removed work's start", m[1:]) for m in marks if m.startswith("-")])
    except integration.CombineConflict:
        return None, None
    return before, after


def _left(run: dict, commit: str, before: str, after: str) -> tuple[str, dict[str, str]]:
    """(a commit that reverses before..after, the paths of that change `commit` still has: "present", or "unknown"
    when the same lines changed again)."""
    repo = run["repo_root"]
    work = patch(repo, before, after)
    in_base = _entries(repo, integration.compose_base(run), list(work))
    results = _entries(repo, after, list(work))
    work = [p for p in work if in_base.get(p) != results.get(p)]
    reverse = _office_commit(run, paths.git(repo, "rev-parse", f"{before}^{{tree}}"), [after],
                             "office: the removed work, reversed")
    if not work:
        return reverse, {}
    tree, conflicts = integration._merge_tree(repo, commit, reverse)
    now, without = _entries(repo, commit, work), _entries(repo, tree, work) if tree else {}
    return reverse, {p: "unknown" if p in conflicts or not tree else "present" for p in work
                     if p in conflicts or not tree or now.get(p) != without.get(p)}


def _taken_out(run: dict, removed: str, commit: str, held: list[str], gone: dict[str, str], live: list[str],
               taken: dict) -> bool:
    """Whether the history of `commit` already took the work of `removed` out: a commit recorded as having done so (an
    executor may rewrite the lines instead of deleting them), or one built on it that has none of that work left.
    Lines written after it are the live task's own."""
    if any(_reaches(run, removed, c) and _reaches(run, c, commit)
           for c in (taken.get(gone[removed]) or {}).get("by", [])):
        return True
    before, after = _span(run, [removed], gone, live)
    if before is None:
        return False
    repo = run["repo_root"]
    # What a removed task itself committed later, or anything built on that, says nothing about a take-out.
    skip = set(paths.git(repo, "rev-list", *gone, f"^{removed}").split())
    for newer in held:
        if newer != removed and _reaches(run, removed, newer):
            skip |= set(paths.git(repo, "rev-list", "--ancestry-path", f"{newer}..{commit}").split())
    later = paths.git(repo, "rev-list", "--reverse", "--ancestry-path", f"{removed}..{commit}").split()
    return any(not _left(run, c, before, after)[1] for c in later if c not in skip)


UNSEPARATED = "(files git cannot separate)"


def _removed_work(run: dict, commit: str, gone: dict[str, str], live: list[str], taken: dict) -> dict | None:
    """The removed work in the history of `commit`, else None: the removed tasks, their newest commits there (`tips`),
    the commit the work started from (`before`) and ended at (`after`), and the `paths` whose change `commit` still has
    (`_left`). No paths once a commit of that history took the work out. A git failure raises."""
    held = [c for c in gone if _reaches(run, c, commit)]
    if not held:
        return None

    def of(tips: list[str]) -> dict:
        return {"tasks": sorted({gone[c] for c in tips}), "tips": tips, "before": None, "after": None,
                "paths": {UNSEPARATED: "unknown"}}

    found = of(_newest(run, held))
    before, after = _span(run, found["tips"], gone, live)
    if before is None:
        if len(found["tips"]) == 1:
            return found
        # git cannot combine the tips: each is judged by itself, so taking one out still reads as taken out.
        apart = {}
        for tip in found["tips"]:
            own = {c: t for c, t in gone.items() if _reaches(run, c, tip)}
            apart.update((_removed_work(run, commit, own, live, taken) or {}).get("paths") or {})
        return {**found, "paths": apart}
    reverse, left = _left(run, commit, before, after)
    if left and (done := [c for c in held if _taken_out(run, c, commit, held, gone, live, taken)]):
        rest = [c for c in held if not any(_reaches(run, c, d) for d in done)]
        left = {}
        if rest:
            found = of(_newest(run, rest))
            before, after = _span(run, found["tips"], gone, live, done)
            if before is None:
                return found
            reverse, left = _left(run, commit, before, after)
    return {**found, "before": before, "after": after, "reverse": reverse, "paths": left}


def _still_held(run: dict, commit: str, found: dict | None, note: dict | None, live: list[str]) -> bool:
    """Whether `commit` holds removed work. A commit made after its executor was told to take that work out holds it
    where the lines are verifiably still there (they read "present" and no commit beside them changed the file).
    Elsewhere the lines may be the task's own, so it holds them only in a file left as it was that no live commit has in
    that form. Removed work the executor was not told about is held."""
    if not found or not found["paths"]:
        return False
    if not note or not note.get("head") or note["head"] == commit:
        return True
    told = note.get("told") or []
    if not all(any(_reaches(run, tip, c) for c in told) for tip in found["tips"]):
        return True
    repo, names = run["repo_root"], list(found["paths"])
    if UNSEPARATED in names:  # no file to look at: only an untouched tree is known to hold the work still
        return paths.git(repo, "rev-parse", f"{commit}^{{tree}}") == paths.git(repo, "rev-parse",
                                                                            f"{note['head']}^{{tree}}")
    if {p for p, how in found["paths"].items() if how == "present"} - _independent(run, commit, found):
        return True
    now, then = _entries(repo, commit, names), _entries(repo, note["head"], names)
    elsewhere = [_entries(repo, c, names) for c in (integration.compose_base(run), *live) if c != commit
                 and not any(gates._is_ancestor(run, tip, c) for tip in found["tips"])]
    result = _entries(repo, found["after"], names) if found["after"] else None
    return any(now.get(p) == then.get(p)
               and not (result is not None and any(e.get(p) == result.get(p) for e in elsewhere)) for p in names)


def _keep_taken(record: dict, task_id: str, work: dict, by: str) -> None:
    """Remember that `by` took the work of a removed task out, for when a later plan brings the task back."""
    entry = record["taken"].get(task_id) or {"by": []}
    record["taken"][task_id] = {"before": work["before"], "after": work["after"],
                                "by": list(dict.fromkeys([*entry["by"], by]))}


def judge_removal(con, run: dict, commit: str) -> None:
    """`check_removed` when `commit` has no verdict yet. Called from a job, outside any transaction."""
    if removal_verdict(con, run, commit) == "unchecked":
        check_removed(con, run)


def check_removed(con, run: dict) -> dict:
    """Judge every live task's latest revisions for removed work and reopen the ones that hold some. Acceptance of
    the others is the next evaluation's, which reads the verdict. Called from a job, outside any transaction."""
    run = state.get_run(con, run["id"])
    removed = _removed_tasks(con, run)
    if not removed:
        return {"removed": []}
    live, recorded = _live_commits(con, run), _removal_record(con, run)
    gone, judged, failed = None, [], {}
    for task in state.tasks(con, run["id"]):
        if task["status"] == "cancelled":
            continue
        for rid in {task.get("current_revision_id"), task.get("accepted_revision_id")} - {None}:
            commit = con.execute("SELECT commit_sha FROM revisions WHERE id=?", (rid,)).fetchone()[0]
            try:
                gone = _gone(con, run) if gone is None else gone
                found = _removed_work(run, commit, gone, live, recorded["taken"])
                held = _still_held(run, commit, found, recorded["notes"].get(task["id"]), live)
                taken = {} if held or not found else {
                    tid: _removed_work(run, commit, {c: t for c, t in gone.items() if t == tid}, live,
                                       recorded["taken"])
                    for tid in found["tasks"]}
            except (paths.GitError, OSError, UnicodeError) as exc:
                failed[task["id"]] = str(exc)[:160]  # no verdict: it is not accepted or composed
                continue
            judged.append((task["id"], rid, commit, found, held, taken))
    reopened = []
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        run = state.get_run(con, run["id"])
        record = _removal_record(con, run)
        for tid, rid, commit, found, held, taken in judged:
            record["checked"][commit] = {"removed": removed, "held": found["tasks"] if held else []}
            for removed_id, work in taken.items():
                if work and work["before"]:
                    _keep_taken(record, removed_id, work, commit)
            task = state.get_task(con, run["id"], tid)
            # Only the latest revision decides: an older accepted one is replaced when the latest is accepted.
            if rid != task["current_revision_id"]:
                continue
            record["waiting"].pop(tid, None)
            if held and tid not in reopened:
                reopened.append(tid)
                if wait := _reopen_holder(con, run, task, found):
                    record["waiting"][tid] = wait
        _save_removal(con, run, record)
        for tid, why in failed.items():
            state.emit(con, run, "task.removal_unchecked", f"{tid}: Office could not check its commit for removed work "
                       f"({why}); fix the cause, then office resume", task_id=tid)
        # A removed task's accepted revision is no other task's parent: a cleaned task's own files are measured
        # without it.
        for task in state.tasks(con, run["id"]):
            if task["status"] == "cancelled" and task["accepted_revision_id"]:
                state.update_task(con, run["id"], task["id"], accepted_revision_id=None)
        integration.maybe_queue(con, state.get_run(con, run["id"]))
    if failed:  # the job is retried, and then reads as failed
        raise paths.GitError(("removed-work check", *failed), 1, "; ".join(f"{t}: {w}" for t, w in failed.items()))
    return {"removed": removed, "reopened": reopened}


def _reopen_holder(con, run: dict, task: dict, found: dict) -> dict | None:
    """Say that `task` needs the removed work taken out. A task with a session in progress keeps its status: its
    launch takes the work out, and acceptance refuses a commit that still holds it. Returns what to keep under
    `waiting` when its live session cannot be told yet."""
    tid, names = task["id"], ", ".join(found["tasks"])
    reason = f"restack: removed work: the plan removed {names}, and {tid}'s commit still holds that work"
    if task["status"] in ("accepted", "submitted", "changes_required"):
        state.update_task(con, run["id"], tid, status="changes_required", pause_reason=reason)
    state.emit(con, run, "task.restack_needed", f"{reason}; its rerun takes it out", task_id=tid)
    did = task.get("current_dispatch_id")
    if not _in_session(con, did):
        return None
    wait = {"dispatch_id": did, "tasks": found["tasks"], "tips": found["tips"], "paths": list(found["paths"])}
    if not (holder := _tell_holder(con, run, task, wait)):
        return None
    state.emit(con, run, "task.removal_waiting", f"{tid} waits to take the removed {names} work out: {holder} holds a "
               "live lease on one of its files; it goes on by itself when that ends", task_id=tid)
    return wait


def _in_session(con, dispatch_id: str | None) -> bool:
    """A live session that can still submit: a revoked one is left to its relaunch."""
    if not gates.worker_live(con, dispatch_id):
        return False
    d = state.get_dispatch(con, dispatch_id)
    return d["status"] == "running" and not con.execute(
        "SELECT 1 FROM leases WHERE id=? AND revoked_at IS NOT NULL", (d["lease_id"],)).fetchone()


def _widened(task: dict, wait: dict) -> list[str]:
    """A repair's scope with the files it has to delete."""
    return list(dict.fromkeys([*task["scope"], *(p for p in wait["paths"] if p != UNSEPARATED)]))


def _tell_holder(con, run: dict, task: dict, wait: dict) -> str | None:
    """Tell the live session of `task` to take the removed work out. A repair is first given those files: a member's
    accepted revision may still hold them, so deleting them would read as a change outside its scope. The plan's next
    sync takes them out again. While another task's live lease holds one, nothing is widened or said, and that task is
    returned. Caller holds the transaction."""
    from office import dispatch
    tid, did = task["id"], wait["dispatch_id"]
    dispatch.relet_released_lease(con, run, task)  # under its present scope, so it can still submit
    if lane_repair.is_repair(task):
        scope = _widened(task, wait)
        if holder := dispatch.scope_holder(con, run, {**task, "scope": scope}):
            return holder
        state.update_task(con, run["id"], tid, scope=scope)
        con.execute("UPDATE leases SET scope=? WHERE run_id=? AND task_id=? AND released_at IS NULL "
                    "AND revoked_at IS NULL", (dumps(scope), run["id"], tid))
    state.enqueue(con, run, "notify_worker", {"dispatch_id": did, "task_id": tid, "text":
                  f"restack: removed work: the plan removed {', '.join(wait['tasks'])}, and {tid}'s commit still holds "
                  f"that work ({', '.join(wait['tips'])}; files {', '.join(wait['paths'])}). Take that work out in "
                  "a new commit, keep your own, run your checks, then office submit."},
                  # a second removal can leave the same newest commits, so the removed tasks are part of the key
                  dedup_key=f"notify:removed:{tid}:{','.join(wait['tasks'])}:{','.join(wait['tips'])}", max_attempts=1)
    return None


def removal_waits(con, run: dict) -> list[tuple[dict, dict, str | None]]:
    """(repair, its wait, holder) for each live session still to be told to take removed work out; `holder` is None
    once no live lease holds its files. A newer session of the task, or a plan that brings the work back, ends the
    wait. Reads the database only."""
    waits = ((state.get_run(con, run["id"]).get("landing") or {}).get(REMOVED) or {}).get("waiting")
    if not waits:
        return []
    from office import dispatch
    removed, out = set(_removed_tasks(con, run)), []
    for tid, wait in waits.items():
        task = state.get_task(con, run["id"], tid)
        if (task and task["status"] != "cancelled" and task["current_dispatch_id"] == wait["dispatch_id"]
                and set(wait["tasks"]) <= removed and _in_session(con, wait["dispatch_id"])):
            out.append((task, wait, dispatch.scope_holder(con, run, {**task, "scope": _widened(task, wait)})))
    return out


def tell_freed_repairs(con, run: dict) -> None:
    """Tell each waiting session whose files no live lease holds any more. Caller holds the transaction, so the freed
    file cannot be leased again first."""
    free = [(task, wait) for task, wait, holder in removal_waits(con, run) if not holder]
    if not free:
        return
    record = _removal_record(con, run)
    for task, wait in free:
        if not _tell_holder(con, run, task, wait):
            del record["waiting"][task["id"]]
    _save_removal(con, run, record)


def resume_removal_waits(con, run: dict) -> None:
    """`tell_freed_repairs` for a caller that holds no transaction. Takes the write lock only when one can go on."""
    if all(holder for _, _, holder in removal_waits(con, run)):
        return
    from office import jobs
    version.current()  # every event names it; a source checkout asks git the first time, so before the write lock
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        tell_freed_repairs(con, state.get_run(con, run["id"]))
    jobs.kick(con, run["id"])


def removed_note(con, run: dict, task_id: str) -> str | None:
    """What the executor brief of `task_id` says about removed work, until its next revision."""
    note = _judges_removal(con, run) and _removal_record(con, run)["notes"].get(task_id)
    task = note and state.get_task(con, run["id"], task_id)
    return note["text"] if task and note["after"] == task["current_revision_id"] else None


def _independent(run: dict, head: str, work: dict) -> set[str]:
    """Paths of the removed work that a commit beside it, not built on it, also changed. Such a commit may hold the
    same lines as its own work."""
    if work["before"] is None:
        return set()
    repo = run["repo_root"]
    beside = set(paths.git(repo, "rev-list", "--no-merges", head, f"^{work['before']}",
                           *(f"^{tip}" for tip in work["tips"])).split())
    for tip in work["tips"]:
        beside -= set(paths.git(repo, "rev-list", "--ancestry-path", f"{tip}..{head}").split())
    changed = {p for c in beside for p in patch(repo, f"{c}^", c)}
    return changed & set(patch(repo, work["before"], work["after"]))


def _take_out(run: dict, task_id: str, head: str, work: dict, gone: dict, live: list[str],
              taken: dict) -> tuple[str | None, str]:
    """(one commit on `head` without the removed work, ""), else (None, why Office cannot prove it)."""
    repo = run["repo_root"]
    if work["before"] is None:
        return None, "git cannot separate the removed work from live work"
    try:
        if shared := _independent(run, head, work):
            return None, f"other commits also changed {', '.join(sorted(shared))}"
        tree, conflicts = integration._merge_tree(repo, head, work["reverse"])
        if conflicts or not tree:
            return None, f"taking it out conflicts on {', '.join(conflicts) or 'files'}"
        commit = _office_commit(run, tree, [head], f"office: take the removed {', '.join(work['tasks'])} work out of "
                                                    f"{task_id}")
        left = _removed_work(run, commit, gone, live, taken)
    except paths.GitError as exc:
        return None, f"git could not take it out: {str(exc)[:160]}"
    return (commit, "") if not (left or {}).get("paths") else (None, "the removed work would partly remain")


def _bring_back(run: dict, task_id: str, head: str, entry: dict, carriers: list[str]) -> tuple[str | None, str, list[str]]:
    """(one commit on `head` with the returned task's work again, "", the accepted revisions it merges), else
    (None, why, those revisions). A commit of None and no why: `head` already has the work."""
    repo = run["repo_root"]
    missing = [c for c in carriers if not _reaches(run, c, head)]
    merged = head
    for commit in missing:
        tree, conflicts = integration._merge_tree(repo, merged, commit)
        if conflicts or not tree:
            return None, f"merging {commit} conflicts on {', '.join(conflicts) or 'files'}", missing
        merged = _office_commit(run, tree, [merged, commit], "office: merge")
    ours = _office_commit(run, paths.git(repo, "rev-parse", f"{merged}^{{tree}}"), [entry["before"]], "office: ours")
    tree, conflicts = integration._merge_tree(repo, ours, entry["after"])
    if conflicts or not tree:
        return None, f"applying it again conflicts on {', '.join(conflicts) or 'files'}", missing
    if not missing and tree == paths.git(repo, "rev-parse", f"{head}^{{tree}}"):
        return None, "", missing
    return _office_commit(run, tree, [head, *missing], f"office: bring the {task_id} work back"), "", missing


def _take_outs(con, run: dict, task_id: str, entry: dict, notes: dict) -> tuple[list[str], list[str]]:
    """For a removed task that is back: (the accepted revisions of other tasks that hold a take-out of its work, the
    tasks with a take-out none of those covers). Only an accepted revision may be merged into the returned task."""
    others = []
    for other in state.tasks(con, run["id"]):
        if other["id"] == task_id or other["status"] == "cancelled":
            continue
        commits = {r[0]: r[1] for r in con.execute("SELECT id, commit_sha FROM revisions WHERE run_id=? AND task_id=?",
                                                   (run["id"], other["id"])).fetchall()}
        latest = [commits.get(other["current_revision_id"])]
        if other.get("current_dispatch_id"):
            branch = state.get_dispatch(con, other["current_dispatch_id"])["branch"]
            latest.append(paths.git(run["repo_root"], "rev-parse", "--verify", "-q", f"refs/heads/{branch}",
                                    check=False))
        others.append((other, commits.get(other["accepted_revision_id"]), [c for c in latest if c]))
    carriers = [a for _, a, _ in others if a and any(_reaches(run, k, a) for k in entry["by"])]
    # A take-out built on one a carrier holds is covered: merging the carrier gives both sides that common commit.
    covered = [k for k in entry["by"] if any(_reaches(run, k, a) for a in carriers)]
    open_ = [k for k in entry["by"] if not any(_reaches(run, c, k) for c in covered)]
    own = [r[0] for r in con.execute("SELECT commit_sha FROM revisions WHERE run_id=? AND task_id=?",
                                     (run["id"], task_id)).fetchall()]
    waiting = []
    for other, _, latest in others:
        note = notes.get(other["id"]) or {}  # told to take it out and not yet accepted since: it still may
        told = other["status"] != "accepted" and any(c in own for c in note.get("told") or [])
        if told or any(_reaches(run, k, c) for k in open_ for c in latest):
            waiting.append(other["id"])
    return carriers, waiting


def _depends_on(con, run: dict, task_id: str, other: str, seen: frozenset = frozenset()) -> bool:
    deps = state.get_task(con, run["id"], task_id)["depends"]
    return other in deps or any(_depends_on(con, run, d, other, seen | {task_id}) for d in deps if d not in seen)


def _record_removal(con, run: dict, task_id: str, taken: list, note: dict | None, *, forget: bool = False) -> None:
    """Keep the take-outs and the note of one rerun; `forget` drops what a returned task has been given back."""
    with db.transaction(con, run["id"]):
        record = _removal_record(con, run)
        if forget:
            record["taken"].pop(task_id, None)
        for removed_id, work, by in taken:
            _keep_taken(record, removed_id, work, by)
        if note:
            record["notes"][task_id] = note
        _save_removal(con, run, record)


def apply_removals(con, run: dict, task: dict, worktree: str | None) -> dict | None:
    """Before a rerun restacks: take removed work out of the task branch, or give a returned task its work again, each
    as one new commit. Changes nothing when that cannot be proven; the brief then tells the executor. Returns
    {line, parents} with the commits the task's base has to include, also on a retry that has nothing left to do, or
    None when neither applies. No history is rewritten. Runs git, so call it outside a transaction."""
    if not worktree or not (Path(worktree) / ".git").exists() or not _judges_removal(con, run):
        return None
    tid, wt = task["id"], Path(worktree)
    record = _removal_record(con, run)
    entry, gone, live = record["taken"].get(tid), _gone(con, run), _live_commits(con, run)
    if tid in gone.values():
        entry = None  # still removed
    head = paths.git(wt, "rev-parse", "HEAD")
    work = _removed_work(run, head, gone, live, record["taken"])
    # What an executor already took out is judged as the check judges it, so it is not reported again.
    if not _still_held(run, head, work, record["notes"].get(tid), live):
        work = None
    note = record["notes"].get(tid)
    # A rerun that failed after the commit below is retried with nothing left to do: its base is still this one.
    before = ({"line": note["text"], "parents": note.get("parents") or []}
              if note and note["after"] == task.get("current_revision_id") else None)
    if not work and not entry:
        return before
    if paths.git(wt, "status", "--porcelain", "--untracked-files=no").strip():
        raise Refused("restack-dirty-worktree", f"{tid} has uncommitted changes", preserved="the task worktree",
                      next_step=f"office rerun {tid} --fresh --stash-wip")
    line, parents, taken, told, unproven, tip = [], [], [], [], None, head
    if entry:
        carriers, waiting = _take_outs(con, run, tid, entry, record["notes"])
        if waiting:
            stuck = [t for t in waiting if _depends_on(con, run, t, tid)]
            raise Refused("restack-held", f"{tid} is back, and the take-out of its work by {', '.join(waiting)} is not "
                          "accepted yet: its work would be lost when the two are combined", scope=tid,
                          preserved="the task worktree",
                          next_step=(f"amend the plan so {', '.join(stuck)} does not depend on {tid} until it is "
                                     "accepted" if stuck else "office wait, then rerun it"))
        commit, why, missing = _bring_back(run, tid, tip, entry, carriers)
        if why:
            line.append(f"REMOVED WORK: an earlier plan removed {tid}, and its work ({entry['after']}) was taken out of "
                        f"the history. Office could not put it back ({why}), so make it again: first git merge "
                        f"{' '.join(carriers)}, then redo the change")
        elif commit:
            tip, parents = commit, missing
            line.append(f"REMOVED WORK: an earlier plan removed {tid} and its work was taken out; commit {commit} puts "
                        "it back in your branch")
        work = _removed_work(run, tip, gone, live, record["taken"])
    if work and work["paths"]:
        removed = {c: gone[c] for c in work["tips"]}
        commit, why = _take_out(run, tid, tip, work, gone, live, record["taken"])
        named = "; ".join(f"{t} (commit {c})" for c, t in removed.items())
        files = ", ".join(work["paths"])
        if commit:
            for removed_id in work["tasks"]:
                own = _removed_work(run, work["tips"][0] if len(work["tasks"]) == 1 else tip,
                                    {c: t for c, t in gone.items() if t == removed_id}, live, record["taken"])
                if own and own["before"]:
                    taken.append((removed_id, own, commit))
            tip = commit
            line.append(f"REMOVED WORK: the plan removed {named}. Commit {commit} takes that work out of your branch "
                        f"({files}); do not add it again")
        else:
            unproven, told = tip, work["tips"]
            line.append(f"REMOVED WORK: the plan removed {named}, and your branch still holds that work in {files}. "
                        f"Office could not take it out ({why}). Take it out yourself in a new commit: keep your own "
                        "work and that of the tasks you build on, and do not rewrite history")
    said = "; ".join(line)
    # Recorded before the branch moves, so a failure in between loses neither the base nor the take-out. The ref keeps
    # what is recorded until then.
    if tip != head:
        paths.git(run["repo_root"], "update-ref", f"refs/office/{run['id'][:8]}/removed/{tip}", tip)
    _record_removal(con, run, tid, taken, said and {"text": said, "after": task.get("current_revision_id"),
                                                    "head": unproven, "told": told, "parents": parents} or None)
    if tip != head:
        done = subprocess.run(["git", "-C", str(wt), "merge", "--ff-only", tip], capture_output=True, text=True,
                              encoding="utf-8", env={**os.environ, **paths.commit_identity_env(wt)})
        if done.returncode != 0:
            raise Refused("restack-publish-failed", f"cannot advance task branch: {done.stderr[:180]}",
                          preserved="task HEAD unchanged", next_step="inspect worktree and retry")
    if entry:
        _record_removal(con, run, tid, [], None, forget=True)
    return {"line": said, "parents": parents} if said else before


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

def attempt(con, run: dict, scope: dict, composed: dict, key: str) -> tuple[dict | None, str | None, dict | None]:
    """Try to carry the approval onto `composed`. (job result, None, None) when the job is done here: carried, or
    discarded because something moved. (None, why, difference) when the S-rebase review runs: of only the difference
    when one is returned, else in full. Called by `convergence.job_converge` outside any transaction."""
    run = state.get_run(con, run["id"])
    st = convergence.scope_state(run, SCOPE)
    if convergence._defect_reports(con, run, scope):
        return None, None, None  # the job holds the scope for the disposition
    if st.get("carry_from") and st.get("tree") == composed["tree"] and not st.get("carry"):
        return None, None, None  # the same tree as an earlier S-rebase review: that review carries over (#452)
    try:
        # Anchored: a later compose moves the S-rebase branch, and this commit may be the next move's reference.
        paths.git(run["repo_root"], "update-ref", f"refs/office/{run['id'][:8]}/carry/{composed['commit']}",
                  composed["commit"])
        decision = decide(con, run, scope, composed)
        if decision.why:
            found, past = difference(con, run, scope, composed)
            return None, "; ".join(x for x in (decision.why, past) if x), found
    except paths.GitError as exc:
        return None, f"the patch could not be compared: {str(exc)[:200]}", None
    commit, sid = composed["commit"], scope["id"]
    declared = _declared_checks(con, run, scope["tasks"])
    commands = _commands(run, commit, declared)
    if not commands:
        return None, "there are no run-level or task checks to run on the new tree", None
    with db.transaction(con, run["id"]):
        if convergence._key(con, state.get_run(con, run["id"]), scope) != key:
            return {"skipped": "scope changed while composing"}, None, None
        convergence._set_scope(con, run, sid, status="pending", key=key, carry_waiting=True,
                               detail=f"{WAITING} on composed {commit[:10]}")
        state.emit(con, run, "convergence.carry_waiting", f"{sid}: the patch is identical on the moved base; "
                   f"{WAITING} on composed {commit[:10]}", audience="runtime")
    failure = check_failure(con, run, commit, commands)
    if failure:
        return None, failure, None
    moved = integration.moved_base(con, state.get_run(con, run["id"]))
    with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
        run = state.get_run(con, run["id"])
        scope = convergence.find_scope(con, run, sid)
        if scope is None or convergence._key(con, run, scope) != key:
            return {"skipped": "scope changed while the carry checks ran"}, None, None
        if moved:
            queued = state.enqueue(con, run, "auto_rebase", {"onto": moved},
                                   dedup_key=f"auto_rebase:{run['id']}:{moved}", max_attempts=1)
            detail = (f"the default branch moved to {moved[:12]} while the carry checks ran: "
                      + ("rebasing onto it and deciding again" if queued else "office land --rebase decides it again"))
            convergence._set_scope(con, run, sid, status="pending" if queued else "blocked", carry_waiting=None,
                                   detail=detail)
            state.emit(con, run, "convergence.carry_discarded", f"{sid}: carry discarded: {detail}")
            return {"status": "discarded", "moved": moved}, None, None
        if convergence._defect_reports(con, run, scope):
            convergence._set_scope(con, run, sid, status="pending", key=None, carry_waiting=None,
                                   detail="executor defect disposition pending")
            return {"skipped": "executor defect disposition pending"}, None, None
        if _reference(con, run, scope)[1] or _declared_checks(con, run, scope["tasks"]) != declared:
            convergence._requeue(con, run, scope, "approvals or checks changed while the carry checks ran")
            return {"status": "discarded"}, None, None
        record = {"approved": decision.reference["approved"], "reference": decision.reference["commit"],
                  "commit": commit, "tree": composed["tree"], "old_base": decision.reference["base"],
                  "new_base": integration.compose_base(run), "identity": decision.identity, "checks": commands,
                  "at": now_iso()}
        convergence._set_scope(con, run, sid, commit=commit, tree=composed["tree"], branch=composed["branch"],
                               key=key, base=record["new_base"], carry=record, carry_waiting=None, carry_from=None,
                               hold_key=None, fallback_available=False, fallback_kind=None, difference=None,
                               screens=None,
                               reviewed_versions=convergence._contract_versions(con, run, scope),
                               reviewed_requirements=run["requirements_version"])
        state.emit(con, run, "convergence.carry_approved", f"{sid}: approval carried onto {record['new_base'][:12]} "
                   f"over an identical patch (composed {commit[:10]}, patch identity {record['identity']})",
                   payload=record, audience="runtime")
        detail = f"carried the earlier approval over an identical patch onto {record['new_base'][:12]}"
        if visual_carry.targets(con, run, scope):  # its screens are captured again before the scope converges
            st = convergence.scope_state(run, sid)
            round_no, cycle = int(st.get("round") or 1), int(st.get("cycle") or 1)
            convergence._set_scope(con, run, sid, status="reviewing", round=round_no, cycle=cycle,
                                   detail=f"{detail}; its screens are being captured again")
            gid, _ = convergence._new_gate(con, run, scope, convergence._rev(sid, commit), "visual", round_no, cycle)
            state.enqueue(con, run, "lane_visual", {"gate_id": gid, "scope": sid}, dedup_key=f"visual:{gid}",
                          max_attempts=2)
        else:
            convergence._converge_scope(con, run, scope, basis="carried", detail=detail)
    return {"status": "carried", "tree": composed["tree"]}, None, None


def rebase_refused(con, run: dict, detail: str) -> None:
    """The automatic rebase a discarded carry queued was refused: the S-rebase scope says so. Caller holds tx."""
    st = convergence.scope_state(state.get_run(con, run["id"]), SCOPE)
    if contract.has_rebase_carry(run) and st.get("status") == "pending":
        convergence._set_scope(con, run, SCOPE, status="blocked", detail=detail)


# ------------------------------------------------------------------ landing

def carried_for(con, run: dict, task_id: str) -> dict | None:
    """What the land comment of `task_id` states when the current S-rebase composition is a carry, else None."""
    found = _s_rebase_approval(con, run)
    if not found:
        return None
    run, st, _ = found
    record = st.get("carry")
    if not record or record["new_base"] != integration.compose_base(run) or record["commit"] != st["approved"]["commit"]:
        return None
    entry = next((a for a in record["approved"] if task_id in a["tasks"]), None)
    screens = st.get("screens")
    if screens:  # a gate that was blocked, then waived, judged none of the differing screens
        judge = convergence._latest(con, run, SCOPE, record["commit"]).get("visual")
        note = judge and degraded_note(judge).removeprefix(", ")
        judged_by = f"{judge['id']} ({note})" if note else judge and judge["id"]
        screens = {**screens, "judged_by": judged_by if visual_carry.passed(judge) else None}
    return entry and {"commit": entry["commit"], "gate": entry["gate"], "new_base": record["new_base"],
                      "identity": record["identity"], "screens": screens}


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
    merged = {t["id"] for t in accepted if (state.get_task(con, run["id"], t["id"]).get("pr") or {}).get("merged")}
    from office import land
    for repair in lane_repair.repairs(con, run):  # a member merged by hand is on the base as well
        members = [state.get_task(con, run["id"], m) for m in lane_repair.members(con, run, repair)]
        merged.update(t for t, _ in land.merged_by_hand(con, run, members, repair.get("pr") or {}, base))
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
        landed = compose([t for t in commits if t in merged], ref_base)["commit"]
        approved = patch(repo, landed, reviewed)
        combined = compose(list(commits), new_base)
        new = patch(repo, new_base, combined["commit"])
        if _not_utf8(repo, (landed, reviewed), (new_base, combined["commit"]), (ref_base, reviewed),
                     (landed, new_base)):
            raise refuse(NOT_UTF8)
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
    # The reviewed tree's screens are settled; another tree's are captured and compared before it merges.
    if paths.git(repo, "rev-parse", f"{combined['commit']}^{{tree}}") \
            != paths.git(repo, "rev-parse", f"{reviewed}^{{tree}}"):
        stale = visual_carry.proof(con, run, [s["id"] for s in convergence.lanes(con, run)], combined["commit"])
        if stale:
            raise refuse(stale)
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
