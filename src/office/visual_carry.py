"""Screens over a moved default branch (#1719).

A pinned run's visual reviews judged its lanes on the old base. When S-rebase settles the moved composition, every
member task of a lane with an approved visual review is captured again on the new tree, with the same viewports and
states. A screen matches only when the same task, viewport and state has an approved screenshot with the same decoded
pixels and size, and its design reference screenshot is unchanged or absent from both captures. Screens that all
match need no reviewer; else one S-rebase visual gate reviews only the screens that differ, each beside its approved
one. A lane whose visual review was waived, or that never had one, is not captured.
`office land` holds the same rule for a head GitHub's update-branch makes (`proof`).

No function here is called with a database transaction open around git or capture work.
"""
from __future__ import annotations

import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from office import contract, convergence, db, gates, paths, review_parse, state, storage_rules, visual


def recaptures(run: dict, scope: dict) -> bool:
    """The scope whose visual gate captures the lanes' approved screens again: S-rebase of a pinned run."""
    return scope["id"] == "S-rebase" and contract.has_rebase_carry(run) and convergence._rebased(run)


def passed(gate: dict | None) -> bool:
    return bool(gate and gate["status"] == "done" and gate["verdict"] == "APPROVED"
                and gate.get("review_status") == contract.COMPLETED)


def lane_targets(con, run: dict, lane_ids) -> list[tuple[dict, dict]]:
    """(task, applicability) of each member task of the `lane_ids` whose lane has an approved visual review."""
    run = state.get_run(con, run["id"])
    out = []
    for lane in convergence.lanes(con, run):
        if lane["id"] not in lane_ids:
            continue
        commit = (convergence.scope_state(run, lane["id"]).get("approved") or {}).get("commit")
        if commit and passed(convergence._latest(con, run, lane["id"], commit).get("visual")):
            out += convergence.visual_tasks(con, run, lane)
    return out


def targets(con, run: dict, scope: dict) -> list[tuple[dict, dict]]:
    return lane_targets(con, run, scope["lanes"]) if recaptures(run, scope) else []


def gate_tasks(con, run: dict, scope: dict, kind: str) -> list[str]:
    """The member tasks a gate of `scope` judges. A recapture covers only the tasks it captures, so a lane whose
    visual review was waived stays disclosed as such."""
    ids = [t["id"] for t, _ in targets(con, run, scope)] if kind == "visual" and recaptures(run, scope) \
        else scope["tasks"]
    return sorted(ids, key=convergence._tid_key)


# ------------------------------------------------------------------ comparison

@dataclass(frozen=True)
class Screens:
    total: int
    matched: int
    differing: tuple[dict, ...]     # {task, viewport, state, why, new, approved}: frames, either may be None
    approved: tuple[str, ...]       # the approved visual gates compared with

    def record(self, gate_id: str) -> dict:
        return {"gate": gate_id, "matched": self.matched, "total": self.total, "approved": list(self.approved),
                "differing": [[d["task"], d["viewport"], d["state"], d["why"]] for d in self.differing]}


def counted(record: dict) -> str:
    return (f"{record['matched']} of {record['total']} screen(s) identical to approved visual gate "
            f"{', '.join(record['approved']) or 'none'}")


def _approved_frames(con, run: dict, task_id: str, exclude: str | None) -> tuple[str | None, dict]:
    """(gate id, {(viewport, state): frame}) of the newest approved visual gate that covers `task_id`."""
    rows = con.execute("SELECT * FROM gates WHERE run_id=? AND subject='lane' AND kind='visual' AND status='done' "
                       "AND verdict='APPROVED' AND review_status=? ORDER BY created_at DESC, rowid DESC",
                       (run["id"], contract.COMPLETED)).fetchall()
    for gate in map(dict, rows):
        if gate["id"] == exclude or task_id not in (convergence.gate_members(gate) or []):
            continue
        # The approved gate's own capture. An orchestrator fallback gate has none: it approves the capture of the earlier
        # gate it stands in for, which got no verdict. No other capture of the composition was ever approved.
        row = con.execute("SELECT e.path FROM evidence e JOIN gates g ON g.id=e.gate_id WHERE g.run_id=? "
                          "AND g.kind='visual' AND e.kind='capture_receipt' AND e.task_id IS NULL AND (g.id=? OR "
                          "(g.input_key=? AND g.verdict IS NULL AND g.created_at<=?)) "
                          "ORDER BY CASE WHEN g.id=? THEN 0 ELSE 1 END, e.created_at DESC LIMIT 1",
                          (run["id"], gate["id"], gate["input_key"], gate["created_at"], gate["id"])).fetchone()
        path = Path(row["path"]) if row and row["path"] else None
        frames = json.loads(path.read_text()).get("frames") or [] if path and path.is_file() else []
        return gate["id"], {(f["viewport"], f["state"]): f for f in frames if f.get("task") == task_id}
    return None, {}


def _same_reference(new: str | None, approved: str | None) -> bool:
    """Whether two frames' reference screenshots show the same design: both absent, the same file bytes (a static
    reference may be a JPEG or WebP), or the same PNG pixels. One side only, or a missing file, is a change."""
    if not new and not approved:
        return True
    if not (new and approved and Path(new).is_file() and Path(approved).is_file()):
        return False
    return Path(new).read_bytes() == Path(approved).read_bytes() or visual.png_same_pixels(Path(approved), Path(new))


def _failed(frame: dict) -> bool:
    return bool(frame.get("failed_step") or frame.get("failures") or frame.get("invalid")
                or not frame.get("screenshot"))


def _why_differs(new: dict | None, approved: dict | None) -> str | None:
    if new is None:
        return "no new capture of this state"
    if _failed(new):
        return "the new capture of this state failed"
    if approved is None:
        return "no approved screenshot of this state"
    if _failed(approved):
        return "the approved capture of this state failed"
    if not Path(approved["screenshot"]).is_file():
        return "the approved screenshot file is missing"
    if not _same_reference(new.get("reference_screenshot"), approved.get("reference_screenshot")):
        return "the design reference changed"
    if not visual.png_same_pixels(Path(approved["screenshot"]), Path(new["screenshot"])):
        return "pixels differ"
    return None


def compare(con, run: dict, task_ids: list[str], frames: list[dict], *, exclude: str | None = None) -> Screens:
    """Each captured or approved screen of `task_ids`, matched or not. `frames` carry their `task`."""
    new = {(f["task"], f["viewport"], f["state"]): f for f in frames}
    matched, differing, used = 0, [], []
    for tid in task_ids:
        gate_id, approved = _approved_frames(con, run, tid, exclude)
        if gate_id and gate_id not in used:
            used.append(gate_id)
        for key in dict.fromkeys([k for k in new if k[0] == tid] + [(tid, *k) for k in approved]):
            frame, before = new.get(key), approved.get(key[1:])
            why = _why_differs(frame, before)
            if why is None:
                matched += 1
            else:
                differing.append({"task": tid, "viewport": key[1], "state": key[2], "why": why, "new": frame,
                                  "approved": before})
    return Screens(matched + len(differing), matched, tuple(differing), tuple(used))


def review_inputs(found: Screens, folder: Path) -> tuple[list[Path], list[str]]:
    """(images, brief lines) of the differing screens only. Copied under distinct names: a new screenshot and its
    approved one share a file name, and a reviewer describes each image by name."""
    folder.mkdir(parents=True, exist_ok=True)
    images: list[Path] = []

    def add(prefix: str, task: str, path: str | None) -> str:
        if not path or not Path(path).is_file():
            return "none"
        copy = folder / f"{prefix}-{task}-{Path(path).name}"
        shutil.copyfile(path, copy)
        images.append(copy)
        return copy.name

    lines = [f"SCREEN CARRY: the default branch moved. {counted(found.record(''))} are unchanged and not shown. "
             f"Review ONLY the {len(found.differing)} screen(s) below, each new screenshot beside its approved one."]
    for d in found.differing:
        new, approved = d["new"] or {}, d["approved"] or {}
        lines.append(f"{d['task']} {d['viewport']} state {d['state']} ({d['why']}): new "
                     f"{add('new', d['task'], new.get('screenshot'))} | approved "
                     f"{add('approved', d['task'], approved.get('screenshot'))}"
                     + (" (as the failed scripted step left it)" if new.get("failed_step") else ""))
        if new.get("reference_screenshot"):
            lines.append(f"{d['task']} reference {d['viewport']} state {d['state']}: "
                         f"{add('reference', d['task'], new['reference_screenshot'])}")
    return images, lines


# ------------------------------------------------------------------ the S-rebase visual gate

def record(con, run: dict, gate: dict, found: Screens) -> None:
    """Keep what was compared on the scope, while the gate still judges its composition."""
    with db.transaction(con, run["id"]):
        st = convergence.scope_state(state.get_run(con, run["id"]), gate["scope"])
        if gate["input_key"] == f"{gate['scope']}:{st.get('commit')}":
            convergence._set_scope(con, run, gate["scope"], screens=found.record(gate["id"]))


def match(con, run: dict, gate: dict, found: Screens) -> dict:
    """Every screen matches: the gate is approved without a reviewer, naming the approval it stands on."""
    summary = f"screen carry: {counted(found.record(gate['id']))}; no visual reviewer launched"
    visual.record_reviewer_launch(con, run, gate, "screens_match", summary)
    outcome = {"status": contract.COMPLETED, "verdict": "APPROVED", "evidence_status": "COMPARABLE",
               "route": "screen-carry", "summary": summary,
               "parsed": review_parse.Parsed(verdict="APPROVED", evidence_status="COMPARABLE",
                                             contract=contract.CONVERGENCE)}
    with db.transaction(con, run["id"], rules=(storage_rules.SESSION_BINDING,)):
        state.emit(con, run, "convergence.screens_matched", f"{gate['scope']} {summary}", audience="runtime")
        convergence.ingest(con, state.get_run(con, run["id"]), gate["id"], outcome)
    return {"verdict": "APPROVED", "screens": found.matched}


# ------------------------------------------------------------------ landing

def proof(con, run: dict, lane_ids, commit: str) -> str | None:
    """Capture the lanes' approved screens on `commit`, the tree a land is about to merge. Why they cannot stand
    there, else None. No reviewer runs here: `office land --rebase` reviews what differs."""
    wanted = lane_targets(con, run, lane_ids)
    if not wanted:
        return None
    name = f"carry-proof-{uuid.uuid4().hex[:8]}"
    checkout = gates.detached_checkout(run, commit, name, purpose="check")
    frames = []
    try:
        for task, _ in wanted:
            spec = task.get("visual")
            if not spec or spec.get("none"):
                return f"{task['id']} declares no visual capture target"
            cap = visual.capture_all(con, run, task, convergence._rev("S-rebase", commit),
                                     {"id": name, "task_id": task["id"], "recaptures": 0}, checkout)
            if cap["evidence_status"] != "COMPARABLE":
                return f"{task['id']} screens could not be captured ({cap['evidence_status']}): {cap['cause']}"
            frames += [{**f, "task": task["id"]} for f in json.loads(Path(cap["receipt_path"]).read_text())["frames"]]
    finally:
        gates.remove_checkout(run, checkout)
    found = compare(con, run, [t["id"] for t, _ in wanted], frames)
    if found.differing:
        first = ", ".join(f"{d['task']} {d['viewport']} {d['state']}: {d['why']}" for d in found.differing[:3])
        return f"{len(found.differing)} of {found.total} screen(s) differ from the approved ones ({first})"
    with db.transaction(con, run["id"]):
        state.emit(con, run, "convergence.screens_matched", f"land: {counted(found.record(name))} on {commit[:10]}",
                   audience="runtime")
    return None
