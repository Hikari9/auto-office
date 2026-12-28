"""#1719: the review after a lane repair reads the change since the last reviewed commit.

The same reviewer continues, so it gets the diff from the commit it judged to the new composed commit instead of the
lane's whole diff. Its verdict still covers the whole lane at the new commit. Any doubt means the lane's whole diff:
`offer` makes nothing when the earlier review cannot be built on, and `gates.run_reviewer` writes the short brief only
for a session it really resumes. Only a lane of a run that pinned `review.repair_mode: lane` records or offers anything.

The scope state keeps one entry per lane code-review gate in `reviews`: the members' contract versions and the
requirements version it judged, the base its commit was composed on, and `since` and `full` when a short brief was
offered to it.

`offer` runs git, so it is never called with a database transaction open. The others only read, or run in the
caller's transaction.
"""
from __future__ import annotations

from pathlib import Path

from office import contract, db, gates, lane_repair, paths, state


def _tracked(run: dict, scope: dict) -> bool:
    return contract.has_lane_repair(run) and not scope.get("shared")


def _reviews(con, run: dict, scope_id: str) -> dict:
    from office import convergence
    return dict(convergence.scope_state(state.get_run(con, run["id"]), scope_id).get("reviews") or {})


def _record(con, run: dict, scope_id: str, gate_id: str, entry: dict) -> None:
    from office import convergence
    convergence._set_scope(con, run, scope_id, reviews={**_reviews(con, run, scope_id), gate_id: entry})


def _judged(con, run: dict, scope: dict) -> dict:
    """The contract a review of `scope` judges now: its members', never the repair's own, which follows theirs."""
    from office import convergence
    run = state.get_run(con, run["id"])
    versions = convergence._contract_versions(con, run, scope)
    return {"versions": {t: versions[t] for t in lane_repair.producers(con, run, scope["tasks"])},
            "requirements": run["requirements_version"]}


def composed(con, run: dict, scope: dict, gate_id: str) -> None:
    """Keep what the review of a new lane composition judges, and the base it was composed on. Caller holds tx."""
    from office import convergence
    if _tracked(run, scope):
        base = convergence.scope_state(state.get_run(con, run["id"]), scope["id"]).get("base")
        _record(con, run, scope["id"], gate_id, {**_judged(con, run, scope), "base": base})


def _last_review(con, run: dict, scope_id: str, gate_id: str) -> dict | None:
    """The lane's latest code review before `gate_id` that a reviewer or a result ever reached."""
    from office import convergence
    found = [g for g in convergence.scope_gates(con, run, scope_id)
             if g["kind"] == "convergence_review" and g["id"] != gate_id and g["status"] != "cancelled"
             and (g["review_status"] or g["reviewer_dispatch_id"])]
    return found[-1] if found else None


def offer(con, run: dict, scope: dict, gate: dict, commit: str) -> dict | None:
    """What a short brief of `gate` builds on: {parent, since, gate, full, diff}, else None and the reviewer reads the
    lane's whole diff. The earlier review must be a completed independent verdict on another commit, of the same
    member contracts and requirements, composed on the same base, and the lane must have been repaired."""
    run = state.get_run(con, run["id"])
    if not _tracked(run, scope):
        return None
    repair = lane_repair.repair_in(con, run, scope)
    last = _last_review(con, run, scope["id"], gate["id"])
    if not (repair and repair["accepted_revision_id"] and last and last["status"] == "done" and last["verdict"]
            and last["review_status"] == contract.COMPLETED and last["independence"] == contract.INDEPENDENT
            and last["reviewer_dispatch_id"]):
        return None
    since = last["input_key"].partition(":")[2]
    reviews = _reviews(con, run, scope["id"])
    judged, now = reviews.get(last["id"]) or {}, _judged(con, run, scope)
    if since == commit or {k: judged.get(k) for k in now} != now:
        return None
    # After a base move the diff between the two commits would carry the default branch's changes too.
    if not judged.get("base") or judged.get("base") != (reviews.get(gate["id"]) or {}).get("base"):
        return None
    from office import integration
    tip = integration.default_tip(con, run)  # the repair may have merged a newer default branch itself (#1751)
    held = [(integration.merged_default(con, run, judged["base"], c, tip) or {}).get("onto") for c in (since, commit)]
    if held[0] != held[1]:
        return None
    # A commit git no longer holds gives no output, and a diff that is not UTF-8 cannot be read: no short brief.
    try:
        diff = paths.git(Path(run["repo_root"]), "diff", since, commit, check=False)
    except (OSError, ValueError):
        return None
    if not diff.strip():
        return None
    earlier = reviewed_since(con, run, last)
    full = earlier["full"] if earlier else last["id"]
    with db.transaction(con, run["id"]):
        _record(con, run, scope["id"], gate["id"], {**_reviews(con, run, scope["id"])[gate["id"]],
                                                    "since": since, "full": full})
    return {"parent": last["reviewer_dispatch_id"], "since": since, "gate": last["id"], "full": full,
            "diff": gates.cap_diff(diff)}


def text(found: dict, commit: str) -> str:
    """The part of the lane review brief that replaces the lane's whole diff."""
    return "\n".join([
        f"CHANGE REVIEW: you reviewed commit {found['since']} of this lane (gate {found['gate']}). A lane repair made "
        f"commit {commit}. Only the change between those two commits is shown below.",
        f"Your verdict covers the whole lane at {commit}, not only the change: the whole lane stays readable in the "
        "checkout, and a regression the repair causes anywhere in the lane counts. Recheck each OPEN FINDING.",
        f"DIFF (last reviewed {found['since']} -> composed revision {commit}):",
        found["diff"]])


def reviewed_since(con, run: dict, gate: dict) -> dict | None:
    """{since, full} when the review of `gate` read only the change: it is a completed independent review whose earlier
    session was really resumed on the short brief. A resume that started a fresh session was told to read the whole
    lane, so it is a full review."""
    if not (gate.get("scope") and gate.get("review_status") == contract.COMPLETED
            and gate.get("independence") == contract.INDEPENDENT):
        return None
    entry = _reviews(con, run, gate["scope"]).get(gate["id"]) or {}
    dispatch_id = gate.get("reviewer_dispatch_id")
    if not (entry.get("since") and dispatch_id and gates.read_short_brief(con, run, dispatch_id)):
        return None
    return {"since": entry["since"], "full": entry["full"]}


def note(found: dict) -> str:
    """How evidence and the land comment name a change review."""
    return f"reviewed the change since {found['since']}, after the full lane review at gate {found['full']}"
