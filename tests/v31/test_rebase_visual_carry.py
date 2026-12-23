"""#1719: on a pinned run whose base moved, the lanes' approved screens are captured again. Screens that match need no
reviewer; only the differing ones are reviewed, each beside its approved one.

The page capture and the reviewers are fakes: the captures are real PNG files, the moves and lands are real commands.
"""
from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from office import paths, visual
from test_land import SCRIPT, SQUASH_ONLY, _plan
from test_rebase_carry import (APPROVE, _approvals, _behind_once, _events, _landing, _move_main, _rebase, _s_rebase,
                               _sql, rebase_carry)
from test_task_prs import PLAN_STACKED, gh, github
from conftest import start_inline

try:
    from office import visual_carry
except ImportError:  # without the module each test that needs it fails, rather than the file failing to collect
    visual_carry = None

VIEWPORTS = {"T1": "desktop, mobile", "T2": "desktop"}
ALL_SHOTS = ("desktop-default.png", "mobile-default.png")
OK = "EVIDENCE_STATUS: COMPARABLE\n" + "".join(f"OBSERVATION {s} | renders\n" for s in ALL_SHOTS) + (
    "VERDICT: APPROVED\nNEXT proceed")


def _ok(*names: str, verdict: str = "VERDICT: APPROVED\nNEXT proceed") -> dict:
    return {"reply": "EVIDENCE_STATUS: COMPARABLE\n" + "".join(f"OBSERVATION {n} | renders\n" for n in names) + verdict}


def _visual_plan(plan: str) -> str:
    head, one, two = plan.partition("### T2:")
    block = "visual:\n  url: http://localhost:3999/\n  viewports: "
    return (head.replace("visual: none", block + VIEWPORTS["T1"]) + one
            + two.replace("visual: none", block + VIEWPORTS["T2"]))


def _png(colour: tuple, size: tuple = (8, 6), *, filtered: bool = False) -> bytes:
    """An RGB PNG of one colour. `filtered` encodes the same pixels with the Sub filter."""
    width, height = size
    if filtered:
        line = b"\x01" + bytes(colour) + b"\x00\x00\x00" * (width - 1)
    else:
        line = b"\x00" + bytes(colour) * width

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(line * height)) + chunk(b"IEND", b""))


class Captures:
    """The fake page capture: one PNG per viewport and state. `after` changes what later captures show."""

    def __init__(self, monkeypatch):
        self.calls: list[str] = []
        self.shots = 0  # never reused: a later capture must not overwrite an approved screenshot
        self.colours: dict[tuple, tuple] = {}
        self.blocked: dict | None = None
        self.drop: set = set()
        self.fail: set = set()
        self.during = None
        monkeypatch.setattr(visual, "capture_all", self)
        monkeypatch.setattr(visual, "preflight", lambda tasks: ([], []))

    def __call__(self, con, run, task, rev, gate, worktree):
        self.calls.append(task["id"])
        if self.during:
            self.during(con, run)
        if self.blocked:
            return {"product_failures": [], **self.blocked}
        self.shots += 1
        folder = paths.run_dir(run["id"]) / "evidence" / task["id"] / f"shots-{self.shots}"
        folder.mkdir(parents=True, exist_ok=True)
        frames = []
        for name, w, h in visual.viewports(task["visual"]):
            for st in visual.states(task["visual"]):
                key = (task["id"], name, st["name"])
                if key in self.drop:
                    continue
                shot = folder / f"{name}-{st['name']}.png"
                shot.write_bytes(_png(self.colours.get(key, (10, 20, 30))))
                frame = {"viewport": f"{name} {w}x{h}", "state": st["name"], "screenshot": str(shot), "failures": []}
                if key in self.fail:
                    frame["failed_step"] = True
                frames.append(frame)
        receipt = folder / "receipt.json"
        receipt.write_text(json.dumps({"reference": None, "frames": frames}))
        return {"evidence_status": "COMPARABLE", "cause": None, "product_failures": [], "receipt_path": str(receipt),
                "receipt_digest": "x"}


def _run(env, monkeypatch, plan: str = PLAN_STACKED, visual_reply=None, **gh_state):
    captures = Captures(monkeypatch)
    bare = github(env, monkeypatch, **gh_state)
    env.trust()
    env.script(**SCRIPT, visual_reviewer=[visual_reply or {"reply": OK}], probe=[{"reply": "auto"}])
    start_inline(env, plan=_visual_plan(plan), extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    env.office("dispatch", "T1", "T2", "--as", "claude/claude-opus-5-5@medium", check=0)
    code, data = env.ojson("status")
    assert data["data"]["tasks"] == {"T1": "accepted", "T2": "accepted"}, data
    env.script(convergence_reviewer=[APPROVE])
    captures.calls.clear()
    return bare, captures


def _lane_gate(env) -> str:
    return _sql(env, "SELECT id FROM gates WHERE kind='visual' AND scope LIKE 'L-%'")[0][0]


def _visual_gates(env) -> list:
    return _sql(env, "SELECT verdict, review_status, evidence_status, route, summary, reviewer_dispatch_id, id, "
                     "members_json FROM gates WHERE kind='visual' AND scope='S-rebase' ORDER BY created_at")


def _visual_reviewers(env) -> int:
    return _sql(env, "SELECT COUNT(*) FROM dispatches WHERE role='visual_reviewer'")[0][0]


def _brief(env, gate_id: str) -> str:
    did = _sql(env, "SELECT reviewer_dispatch_id FROM gates WHERE id=?", gate_id)[0][0]
    return next(env.state.rglob(f"{did}/brief.md")).read_text()


# ------------------------------------------------------------------ all screens match

def test_matching_screens_carry_without_a_visual_reviewer_and_the_record_names_the_approval(env, monkeypatch):
    bare, captures = _run(env, monkeypatch)
    lane_gate, reviewers = _lane_gate(env), _visual_reviewers(env)
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    seen = {}

    def during(con, run):
        from office import integration
        seen["status"] = integration.status(con, run)["status"]

    captures.during = during
    _rebase(env)
    assert captures.calls == ["T1", "T2"] and seen["status"] == "converging", seen
    assert _visual_reviewers(env) == reviewers
    (verdict, status, evidence, route, summary, reviewer, gate, members), = _visual_gates(env)
    assert (verdict, status, evidence, route, reviewer) == ("APPROVED", "COMPLETED", "COMPARABLE", "screen-carry", None)
    assert f"3 of 3 screen(s) identical to approved visual gate {lane_gate}" in summary, summary
    assert json.loads(members) == ["T1", "T2"]
    scope = _s_rebase(env)
    assert (scope["status"], scope["basis"]) == ("approved", "carried"), scope
    assert scope["screens"] == {"gate": gate, "matched": 3, "total": 3, "approved": [lane_gate], "differing": []}
    assert _landing(env)["integration"]["status"] == "accepted"
    assert "3 of 3 screen(s)" in env.office("inspect", "convergence")[1]

    captures.calls.clear()
    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code == 0 and captures.calls == [], out  # the reviewed tree lands: nothing to capture again
    approval = _approvals(env)[-1]
    assert f"3 of 3 screen(s) identical to approved visual gate {lane_gate}" in approval, approval
    assert "No new code review ran" in approval and "judged" not in approval, approval


def test_a_run_with_no_visual_review_captures_nothing(env, monkeypatch):
    captures = Captures(monkeypatch)
    bare = github(env, monkeypatch)
    env.trust()
    env.script(**SCRIPT)
    start_inline(env, plan=PLAN_STACKED, extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    env.office("dispatch", "T1", "T2", check=0)
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    _rebase(env)
    assert captures.calls == [] and not _visual_gates(env) and _s_rebase(env)["basis"] == "carried"


# ------------------------------------------------------------------ some differ

def test_only_the_differing_screens_are_reviewed_beside_their_approved_ones(env, monkeypatch):
    bare, captures = _run(env, monkeypatch)
    lane_gate = _lane_gate(env)
    captures.colours[("T1", "mobile", "default")] = (200, 0, 0)
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    env.script(visual_reviewer=[_ok("new-T1-mobile-default.png", "approved-T1-mobile-default.png")])
    _rebase(env)
    (verdict, _status, _evidence, route, _summary, reviewer, gate, _members), = _visual_gates(env)
    assert verdict == "APPROVED" and reviewer and route != "screen-carry", _visual_gates(env)
    brief = _brief(env, gate)
    assert f"2 of 3 screen(s) identical to approved visual gate {lane_gate} are unchanged" in brief, brief
    assert "new new-T1-mobile-default.png | approved approved-T1-mobile-default.png" in brief, brief
    assert "desktop-default.png" not in brief and "executor-captured" not in brief, brief
    assert (_s_rebase(env)["status"], _s_rebase(env)["basis"]) == ("approved", "carried")
    assert not _sql(env, "SELECT 1 FROM gates WHERE scope='S-rebase' AND kind='convergence_review'")

    captures.calls.clear()
    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code == 0, out
    assert f"visual gate {gate} judged the other 1" in _approvals(env)[-1], _approvals(env)[-1]


def test_a_rejected_screen_uses_the_visual_round_and_reopens_its_task(env, monkeypatch):
    bare, captures = _run(env, monkeypatch)
    captures.colours[("T2", "desktop", "default")] = (200, 0, 0)
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    env.script(visual_reviewer=[_ok(
        "new-T2-desktop-default.png", "approved-T2-desktop-default.png",
        verdict="VERDICT: RECHECK\nFINDING U1 | high | blocking | header @ desktop/default | it moved | move it back | "
                "owner: T2\nNEXT repair")])
    _rebase(env)
    scope = _s_rebase(env)
    assert (scope["status"], scope["round"]) == ("recheck", 2), scope
    assert _sql(env, "SELECT status FROM tasks WHERE id='T2'")[0][0] == "changes_required"
    assert _landing(env)["integration"]["status"] != "accepted"


def test_a_difference_review_and_the_screens_are_settled_together(env, monkeypatch):
    bare, captures = _run(env, monkeypatch)
    lane_gate, reviewers = _lane_gate(env), _visual_reviewers(env)
    _move_main(env, bare, executable="calc.py")  # the patch differs: the code is reviewed again
    _rebase(env)
    assert not _s_rebase(env).get("carry") and captures.calls == ["T1", "T2"]
    assert _sql(env, "SELECT COUNT(*) FROM gates WHERE scope='S-rebase' AND kind='convergence_review'")[0][0] == 1
    assert _visual_gates(env)[0][3] == "screen-carry" and _visual_reviewers(env) == reviewers
    assert f"identical to approved visual gate {lane_gate}" in _visual_gates(env)[0][4]
    assert _s_rebase(env)["status"] == "approved" and _landing(env)["integration"]["status"] == "accepted"


def test_a_second_move_compares_with_the_screens_the_first_one_approved(env, monkeypatch):
    bare, captures = _run(env, monkeypatch)
    captures.colours[("T2", "desktop", "default")] = (200, 0, 0)
    _move_main(env, bare, {"NOTES.md": "one\n"})
    env.script(visual_reviewer=[_ok("new-T2-desktop-default.png", "approved-T2-desktop-default.png")])
    _rebase(env)
    first, reviewers = _visual_gates(env)[0][6], _visual_reviewers(env)
    _move_main(env, bare, {"NOTES.md": "two\n"})
    _rebase(env)
    assert _visual_reviewers(env) == reviewers  # the new colour is the approved one now
    assert f"3 of 3 screen(s) identical to approved visual gate {first}" in _visual_gates(env)[-1][4]


@pytest.mark.parametrize("change,why", [
    ("missing file", "the approved screenshot file is missing"),
    ("missing state", "no new capture of this state"),
    ("new state", "no approved screenshot of this state"),
    ("failed state", "the new capture of this state failed"),
])
def test_a_screen_without_a_sound_counterpart_counts_as_differing(env, monkeypatch, change, why):
    bare, captures = _run(env, monkeypatch)
    key = ("T1", "mobile", "default")
    shots = ["new-T1-mobile-default.png", "approved-T1-mobile-default.png"]
    lane_receipt = next(env.state.rglob(f"evidence/lanes/{_lane_gate(env)}.json"))
    receipt = json.loads(lane_receipt.read_text())
    mine = [f for f in receipt["frames"] if f["task"] == "T1" and f["viewport"].startswith("mobile")]
    if change == "missing file":
        Path(mine[0]["screenshot"]).unlink()
        shots = shots[:1]
    elif change == "missing state":
        captures.drop.add(key)
        shots = shots[1:]
    elif change == "new state":
        receipt["frames"] = [f for f in receipt["frames"] if f not in mine]
        lane_receipt.write_text(json.dumps(receipt))
        shots = shots[:1]
    else:
        captures.fail.add(key)
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    env.script(visual_reviewer=[_ok(*shots)])
    _rebase(env)
    screens = _s_rebase(env)["screens"]
    assert (screens["matched"], screens["total"]) == (2, 3), screens
    assert screens["differing"] == [["T1", "mobile 390x844", "default", why]], screens
    (verdict, *_rest, gate, _members), = _visual_gates(env)
    assert verdict == "APPROVED" and why in _brief(env, gate)


@pytest.mark.parametrize("blocked,state_", [
    ({"evidence_status": "CAPTURE_BLOCKED", "cause": "the preview did not start"}, "evidence_blocked"),
    ({"evidence_status": "INVALID_COMPARISON", "cause": "sign-in wall", "reason": "auth_wall"}, "evidence_blocked"),
])
def test_a_blocked_or_walled_capture_never_carries(env, monkeypatch, blocked, state_):
    bare, captures = _run(env, monkeypatch)
    reviewers = _visual_reviewers(env)
    captures.blocked = blocked
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    _rebase(env)
    assert _s_rebase(env)["status"] == state_, _s_rebase(env)
    assert _visual_reviewers(env) == reviewers
    assert _visual_gates(env)[0][1:3] == ("EVIDENCE_BLOCKED", blocked["evidence_status"])
    assert _landing(env)["integration"]["status"] != "accepted"
    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code != 0 and all(p["state"] == "open" for p in gh(env)["prs"]), out

    code, out = env.office("approve", "waive", "S-rebase:visual", "--as", "orchestrator", "--reason",
                           "the preview is down")
    assert code != 0 or _s_rebase(env)["status"] == "waived", out


def test_a_waived_visual_gate_on_the_moved_base_is_named_on_the_land_comment(env, monkeypatch):
    bare, captures = _run(env, monkeypatch, _plan("merge"))
    captures.blocked = {"evidence_status": "CAPTURE_BLOCKED", "cause": "the preview did not start"}
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    _rebase(env)
    env.office("approve", "waive", "S-rebase:visual", "--as", "orchestrator", "--reason", "preview is down", check=0)
    assert _s_rebase(env)["status"] == "waived"
    captures.blocked = None
    code, out = env.office("land")
    assert code == 0, out
    approval = _approvals(env)[-1]
    assert "carries the earlier approval" in approval, approval
    assert "Waived on this composition: S-rebase:visual" in approval, approval


def test_a_lane_whose_visual_review_was_waived_is_not_captured_again(env, monkeypatch):
    captures = Captures(monkeypatch)
    captures.blocked = {"evidence_status": "CAPTURE_BLOCKED", "cause": "the preview did not start"}
    bare = github(env, monkeypatch)
    env.trust()
    env.script(**SCRIPT, probe=[{"reply": "auto"}])
    start_inline(env, plan=_visual_plan(_plan("merge")), extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    env.office("dispatch", "T1", "T2", "--as", "claude/claude-opus-5-5@medium", check=0)
    lane = next(s for s in _landing(env)["convergence"] if s.startswith("L-"))
    env.office("approve", "waive", f"{lane}:visual", "--as", "orchestrator", "--reason", "no preview here", check=0)
    env.script(convergence_reviewer=[APPROVE])
    captures.blocked = None
    captures.calls.clear()
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    _rebase(env)
    assert captures.calls == [] and not _visual_gates(env), captures.calls
    code, out = env.office("land")
    assert code == 0, out
    assert f"Waived on this composition: {lane}:visual" in _approvals(env)[-1], _approvals(env)[-1]


# ------------------------------------------------------------------ update-branch at land

@pytest.mark.parametrize("colour,merges", [((10, 20, 30), True), ((200, 0, 0), False)])
def test_an_updated_head_merges_only_when_its_screens_still_match(env, monkeypatch, colour, merges):
    bare, captures = _run(env, monkeypatch, _plan("merge"))
    calls = _behind_once(env, bare, monkeypatch, lambda: _move_main(env, bare, {"NOTES.md": "unrelated\n"}))
    captures.colours[("T2", "desktop", "default")] = colour
    code, out = env.office("land")
    assert len(calls) == 2 and captures.calls[:2] == ["T1", "T2"], (calls, captures.calls)
    if merges:
        assert code == 0 and "T1 #1 merged" in out, out
        assert any("3 of 3 screen(s)" in s for s in _events(env, "convergence.screens_matched"))
    else:
        assert code == 4 and "approval-not-carried" in out and "1 of 3 screen(s) differ" in out, out
        assert "office land --rebase" in out and [p["state"] for p in gh(env)["prs"]] == ["open", "open"], out


# ------------------------------------------------------------------ decoded pixels

def test_screens_compare_by_size_and_decoded_pixels(tmp_path):
    def put(name: str, data: bytes) -> Path:
        (tmp_path / name).write_bytes(data)
        return tmp_path / name

    plain = put("plain.png", _png((1, 2, 3)))
    assert put("sub.png", _png((1, 2, 3), filtered=True)).read_bytes() != plain.read_bytes()
    assert visual.png_same_pixels(plain, tmp_path / "sub.png")
    assert not visual.png_same_pixels(plain, put("pixel.png", _png((1, 2, 4), filtered=True)))
    assert not visual.png_same_pixels(plain, put("size.png", _png((1, 2, 3), (6, 8))))
    assert not visual.png_same_pixels(plain, tmp_path / "absent.png")
    assert not visual.png_same_pixels(put("bad.png", b"not a png"), put("other.png", b"nor this"))
