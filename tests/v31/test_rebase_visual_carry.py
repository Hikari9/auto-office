"""#1719: on a pinned run whose base moved, the lanes' approved screens are captured again. Screens that match need no
reviewer; only the differing ones are reviewed, each beside its approved one.

The page capture and the reviewers are fakes: the captures are real PNG files, the moves and lands are real commands.
"""
from __future__ import annotations

import json
import struct
import subprocess
import zlib
from pathlib import Path

import pytest

from office import paths, state, visual
from test_land import SCRIPT, SQUASH_ONLY, _plan
from test_rebase_carry import (APPROVE, _approvals, _behind_once, _events, _landing, _move_main, _rebase, _s_rebase,
                               _sql, rebase_carry)
from test_rebase_delta_review import CONFLICT, GOOD_ADD, PADDING, _repair
from test_rebase_delta_review import _move_main as _move_files, _run as _run_delta
from test_task_prs import PLAN_STACKED, gh, github
from conftest import PLAN_TWO, start_inline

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


def _visual_plan(plan: str, tasks: tuple = ("T1", "T2")) -> str:
    head, one, two = plan.partition("### T2:")
    block = "visual:\n  url: http://localhost:3999/\n  viewports: "
    parts = [part.replace("visual: none", block + VIEWPORTS[tid]) if tid in tasks else part
             for tid, part in (("T1", head), ("T2", two))]
    return parts[0] + one + parts[1]


def _chunk(tag: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))


def _png(colour: tuple, size: tuple = (8, 6), *, filtered: bool = False) -> bytes:
    """An RGB PNG of one colour. `filtered` encodes the same pixels with the Sub filter."""
    width, height = size
    if filtered:
        line = b"\x01" + bytes(colour) + b"\x00\x00\x00" * (width - 1)
    else:
        line = b"\x00" + bytes(colour) * width

    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(line * height)) + _chunk(b"IEND", b""))


def _encoded_png(ctype: int, row: bytes, *, plte: bytes = b"", trns: bytes = b"", kind: int = 0) -> bytes:
    """A 4x4 PNG of colour type `ctype` whose every scanline is `row` behind filter type `kind`."""
    extra = (_chunk(b"PLTE", plte) if plte else b"") + (_chunk(b"tRNS", trns) if trns else b"")
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, ctype, 0, 0, 0))
            + extra + _chunk(b"IDAT", zlib.compress((bytes([kind]) + row) * 4)) + _chunk(b"IEND", b""))


def _palette_png(colour: bytes) -> bytes:
    return _encoded_png(3, b"\0" * 4, plte=colour)


class Captures:
    """The fake page capture: one PNG per viewport and state. `after` changes what later captures show."""

    def __init__(self, monkeypatch):
        self.calls: list[str] = []
        self.shots = 0  # never reused: a later capture must not overwrite an approved screenshot
        self.colours: dict[tuple, tuple] = {}
        self.blocked: dict | None = None
        self.drop: set = set()
        self.fail: set = set()
        self.measured: set = set()
        self.references: dict[str, bytes] = {}  # task -> the bytes of its reference screenshot
        self.product_failures: list = []
        self.trees: list[tuple] = []  # per capture: (the revision's commit, the checkout's head, the move is in it)
        self.during = None
        monkeypatch.setattr(visual, "capture_all", self)
        monkeypatch.setattr(visual, "preflight", lambda tasks: ([], []))

    def __call__(self, con, run, task, rev, gate, worktree):
        self.calls.append(task["id"])
        head = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        self.trees.append((rev["commit_sha"], head, (Path(worktree) / "NOTES.md").exists()))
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
                if key in self.measured:
                    frame["failures"] = [{"summary": "clipped"}]
                if task["id"] in self.references:
                    reference = folder / f"ref-{name}-{st['name']}.png"
                    reference.write_bytes(self.references[task["id"]])
                    frame["reference_screenshot"] = str(reference)
                frames.append(frame)
        receipt = folder / "receipt.json"
        receipt.write_text(json.dumps({"reference": None, "frames": frames}))
        return {"evidence_status": "COMPARABLE", "cause": None, "receipt_path": str(receipt),
                "product_failures": list(self.product_failures),
                "receipt_digest": "x"}


def _run(env, monkeypatch, plan: str = PLAN_STACKED, visual_tasks: tuple = ("T1", "T2"),
         references: dict | None = None):
    captures = Captures(monkeypatch)
    captures.references.update(references or {})
    bare = github(env, monkeypatch)
    env.trust()
    observed = ALL_SHOTS + (tuple(f"ref-{s}" for s in ALL_SHOTS) if references else ())
    env.script(**SCRIPT, visual_reviewer=[_ok(*observed)], probe=[{"reply": "auto"}])
    start_inline(env, plan=_visual_plan(plan, visual_tasks), extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    env.office("dispatch", "T1", "T2", "--as", "claude/claude-opus-5-5@medium", check=0)
    code, data = env.ojson("status")
    assert data["data"]["tasks"] == {"T1": "accepted", "T2": "accepted"}, data
    env.script(convergence_reviewer=[APPROVE])
    captures.calls.clear()
    captures.trees.clear()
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
    composed = _s_rebase(env)["commit"]
    assert captures.trees == [(composed, composed, True)] * 2, captures.trees  # the new combined tree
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
    assert code == 0 and captures.calls == [], out  # no head was updated: land captures nothing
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


def test_a_task_with_no_visual_review_is_left_out_of_the_recapture(env, monkeypatch):
    bare, captures = _run(env, monkeypatch, visual_tasks=("T1",))
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    _rebase(env)
    (verdict, _status, _evidence, route, _summary, _reviewer, _gate, members), = _visual_gates(env)
    assert captures.calls == ["T1"] and (verdict, route, json.loads(members)) == ("APPROVED", "screen-carry", ["T1"])
    assert _landing(env)["integration"]["status"] == "accepted"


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
    spec = json.loads(next(env.state.rglob(f"{reviewer}/launch.json")).read_text())
    shown = {Path(p).name: Path(p).read_bytes() for p in spec["images"]}
    assert shown == {"new-T1-mobile-default.png": _png((200, 0, 0)),
                     "approved-T1-mobile-default.png": _png((10, 20, 30))}, spec["images"]
    brief = _brief(env, gate)
    assert f"2 of 3 screen(s) identical to approved visual gate {lane_gate} are unchanged" in brief, brief
    assert "new new-T1-mobile-default.png | approved approved-T1-mobile-default.png" in brief, brief
    assert "desktop-default.png" not in brief and "executor-captured" not in brief, brief
    assert (_s_rebase(env)["status"], _s_rebase(env)["basis"]) == ("approved", "carried")
    assert not _sql(env, "SELECT 1 FROM gates WHERE scope='S-rebase' AND kind='convergence_review'")

    captures.calls.clear()
    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code == 0, out
    assert f"visual gate {gate} approved the other 1" in _approvals(env)[-1], _approvals(env)[-1]


JPEG = b"\xff\xd8\xff\xe0 a static mock that is not a PNG"


def test_a_changed_design_reference_is_reviewed_though_the_screen_pixels_match(env, monkeypatch):
    bare, captures = _run(env, monkeypatch, references={"T1": _png((9, 9, 9)), "T2": JPEG})
    captures.references["T1"] = _png((200, 0, 0))  # T2's reference is unchanged, so its screen still matches
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    names = [f"{prefix}-T1-{shot}" for shot in ("desktop-default.png", "mobile-default.png")
             for prefix in ("new", "approved")] + [f"reference-T1-ref-{v}-default.png" for v in ("desktop", "mobile")]
    env.script(visual_reviewer=[_ok(*names)])
    _rebase(env)
    (verdict, _status, _evidence, route, _summary, reviewer, gate, _members), = _visual_gates(env)
    assert verdict == "APPROVED" and reviewer and route != "screen-carry", _visual_gates(env)
    brief = _brief(env, gate)
    assert "1 of 3 screen(s) identical" in brief and brief.count("(the design reference changed)") == 2, brief
    spec = json.loads(next(env.state.rglob(f"{reviewer}/launch.json")).read_text())
    shown = {Path(p).name: Path(p).read_bytes() for p in spec["images"]}
    assert sorted(shown) == sorted(names), spec["images"]
    assert shown["reference-T1-ref-mobile-default.png"] == _png((200, 0, 0))  # the new reference, not the approved


def test_what_counts_as_an_unchanged_design_reference(tmp_path):
    def shot(name: str, data: bytes) -> str:
        (tmp_path / name).write_bytes(data)
        return str(tmp_path / name)

    screen = shot("screen.png", _png((1, 2, 3)))
    grey, red = shot("grey.png", _png((9, 9, 9))), shot("red.png", _png((200, 0, 0)))
    encoded = shot("sub.png", _png((9, 9, 9), filtered=True))
    jpeg, copy, other = shot("a.jpg", JPEG), shot("b.jpg", JPEG), shot("c.jpg", JPEG + b"!")
    gone = str(tmp_path / "absent.png")

    def why(new: str | None, approved: str | None):
        return visual_carry._why_differs({"screenshot": screen, "reference_screenshot": new},
                                         {"screenshot": screen, "reference_screenshot": approved})

    for same in ((None, None), (copy, jpeg), (encoded, grey)):
        assert why(*same) is None, same
    for changed in ((red, grey), (other, jpeg), (grey, None), (None, grey), (gone, grey), (grey, gone), (gone, gone)):
        assert why(*changed) == "the design reference changed", changed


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
    ("measured failure", "the new capture of this state failed"),
    ("failed approval", "the approved capture of this state failed"),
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
    elif change == "failed state":
        captures.fail.add(key)
    elif change == "measured failure":
        captures.measured.add(key)
    else:
        for frame in mine:
            frame["failed_step"] = True
        lane_receipt.write_text(json.dumps(receipt))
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
    assert "screens" not in _s_rebase(env) or _s_rebase(env)["screens"] is None
    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code != 0 and "S-rebase" in out and all(p["state"] == "open" for p in gh(env)["prs"]), out


def test_a_measured_failure_on_identical_screens_never_carries(env, monkeypatch):
    bare, captures = _run(env, monkeypatch)
    captures.product_failures = [{"kind": "http", "cause": "http-500", "summary": "the page returned HTTP 500",
                                  "viewport": "desktop 1440x900", "state": "default"}]
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    _rebase(env)
    (verdict, _status, _evidence, route, *_rest), *_later = _visual_gates(env)
    assert (verdict, route) == ("RECHECK", "deterministic-capture"), _visual_gates(env)
    assert _s_rebase(env)["status"] != "approved" and _landing(env)["integration"]["status"] != "accepted"


def test_only_a_pinned_run_captures_the_screens_again(env, monkeypatch):
    bare, captures = _run(env, monkeypatch)
    gates_ = json.loads(_sql(env, "SELECT gates_json FROM runs")[0][0])
    pinned = gates_.pop("rebase_carry")
    _sql(env, "UPDATE runs SET gates_json=?", json.dumps(gates_))  # a run started before this release
    _move_main(env, bare, {"NOTES.md": "one\n"})
    env.script(convergence_reviewer=[APPROVE])
    _rebase(env)
    assert captures.calls == [] and not _visual_gates(env), (captures.calls, _visual_gates(env))
    assert _sql(env, "SELECT COUNT(*) FROM gates WHERE scope='S-rebase' AND kind='convergence_review'")[0][0] == 1
    _sql(env, "UPDATE runs SET gates_json=?", json.dumps({**gates_, "rebase_carry": pinned}))
    _move_main(env, bare, {"NOTES.md": "two\n"})
    _rebase(env)
    assert captures.calls == ["T1", "T2"] and _visual_gates(env)[-1][3] == "screen-carry", captures.calls


@pytest.mark.parametrize("move,says,limit", [
    ({"files": {"NOTES.md": "unrelated\n"}}, "carries the earlier approval", None),
    ({"executable": "calc.py"}, "of only the difference", None),
    ({"executable": "calc.py"}, "the whole change was reviewed again there", -1),  # too large a difference: full review
], ids=["carried", "difference", "full-review"])
def test_a_waived_visual_gate_on_the_moved_base_is_named_on_the_land_comment(env, monkeypatch, move, says, limit):
    bare, captures = _run(env, monkeypatch, _plan("merge"))
    if limit is not None:
        monkeypatch.setattr(rebase_carry, "MAX_DIFFERENCE_LINES", limit)
    captures.blocked = {"evidence_status": "CAPTURE_BLOCKED", "cause": "the preview did not start"}
    _move_main(env, bare, **move)
    _rebase(env)
    env.office("approve", "waive", "S-rebase:visual", "--as", "orchestrator", "--reason", "preview is down", check=0)
    assert _s_rebase(env)["status"] == "waived"
    captures.blocked = None
    code, out = env.office("land")
    assert code == 0, out
    approval = _approvals(env)[-1]
    assert says in approval, approval
    assert "Waived on this composition: S-rebase:visual" in approval, approval
    assert approval.endswith(" The code review above is not waived."), approval


def _names_the_move(env, approval: str) -> bool:
    """The comment names the new base and the identity of the patch that landed on it."""
    base = _landing(env)["rebase"]["onto"]
    landed = rebase_carry.patch(env.repo, base, _landing(env)["convergence"]["S-rebase"]["commit"])
    return f"new base {base}" in approval and f"patch identity {rebase_carry.identity_of(landed)}" in approval


def _lane_review(env, task: str) -> tuple:
    """(approved commit, gate, round, revision) of the review of the lane that holds the task."""
    (lane, approved), = [(sid, st["approved"]) for sid, st in _landing(env)["convergence"].items()
                         if sid.startswith("L-") and task in st["approved"]["tasks"]]
    (gate, round_no, revision), = _sql(env, "SELECT id, round, revision_id FROM gates WHERE scope=? "
                                            "AND kind='convergence_review'", lane)
    return approved["commit"], gate, round_no, revision


@pytest.mark.parametrize("case", ["difference", "degraded-difference", "full-review", "two-lanes", "waived"])
def test_a_reviewed_move_names_the_earlier_approval_and_what_ran_on_the_new_base(env, monkeypatch, case):
    independent = PLAN_TWO.replace("blast_radius: repo\n", "blast_radius: repo\nend_state: merge\n")
    bare, _captures = _run(env, monkeypatch, independent if case == "two-lanes" else _plan("merge"))
    if case in ("full-review", "two-lanes", "waived"):
        monkeypatch.setattr(rebase_carry, "MAX_DIFFERENCE_LINES", -1)
    if case == "waived":
        env.script(convergence_reviewer=[{"reply": "VERDICT: RECHECK\nFINDING P1 | high | blocking | T1 | add has no "
                                                   "contract | add one\nNEXT fix it"}])
    earlier = {t: "approved commit {} (gate {})".format(*_lane_review(env, t)[:2]) for t in ("T1", "T2")}
    _move_main(env, bare, executable="calc.py")
    _rebase(env)
    if case == "waived":
        env.office("waive", "S-rebase", "--reason", "the open finding is a naming note with no effect on behaviour",
                   check=0)
    if case == "degraded-difference":  # the orchestrator fallback whose session could not be told apart
        _sql(env, "UPDATE gates SET independence='degraded-orchestrator' WHERE scope='S-rebase' "
                  "AND kind='convergence_review'")
    code, out = env.office("land")
    assert code == 0, out
    (gate,), = _sql(env, "SELECT id FROM gates WHERE scope='S-rebase' AND kind='convergence_review'")
    approvals = [_approvals(env, index) for index in (0, 1)]
    assert [len(a) for a in approvals] == [1, 1], approvals
    for task, (approval,) in zip(("T1", "T2"), approvals):
        assert _names_the_move(env, approval) and "independent review" not in approval, approval
        assert ("of only the difference" in approval) is case.endswith("difference"), approval
        assert ("reviewed again there" in approval) is (case in ("full-review", "two-lanes")), approval
        assert ("no review approved the change there" in approval) is (case == "waived"), approval
        assert ("Waived on this composition: S-rebase:convergence_review" in approval) is (case == "waived"), approval
        assert "code review above is not waived" not in approval, approval
        if case.endswith("difference"):
            assert earlier["T1"] in approval and earlier["T2"] in approval, approval
        else:
            assert f"earlier approval: {earlier[task]}. The default branch moved: new base " in approval, approval
        if case in ("full-review", "two-lanes"):
            assert f"(S-rebase gate {gate}, round 1)" in approval, approval


def test_an_updated_head_on_a_waived_code_review_carries_no_approval(env, monkeypatch):
    bare, _captures = _run(env, monkeypatch, _plan("merge"))
    monkeypatch.setattr(rebase_carry, "MAX_DIFFERENCE_LINES", -1)
    env.script(convergence_reviewer=[{"reply": "VERDICT: RECHECK\nFINDING P1 | high | blocking | T1 | add has no "
                                               "contract | add one\nNEXT fix it"}])
    _move_main(env, bare, executable="calc.py")
    _rebase(env)
    env.office("waive", "S-rebase", "--reason", "the open finding is a naming note with no effect on behaviour",
               check=0)
    # A reviewer that never answered: the update-branch proof then compares with what the waiver let through.
    _sql(env, "UPDATE gates SET review_status='UNAVAILABLE', verdict=NULL WHERE scope='S-rebase' "
              "AND kind='convergence_review'")
    moved = []
    calls = _behind_once(env, bare, monkeypatch,
                         lambda: moved.append(_move_main(env, bare, {"NOTES.md": "unrelated\n"})))
    code, out = env.office("land")
    assert code == 0, out
    approval = _approvals(env)[-1]
    assert approval.splitlines()[0] == f"REVIEW: APPROVED head {calls[1]}", approval
    assert f"new base {moved[0]}" in approval and "no review approved the change there" in approval, approval
    assert "Waived on this composition: S-rebase:convergence_review" in approval, approval
    assert "carries" not in approval and "code review above is not waived" not in approval, approval


@pytest.mark.parametrize("moved", [False, True], ids=["unmoved", "started-before-this-release"])
def test_the_comment_is_unchanged_on_an_unmoved_run_and_on_one_started_before_this_release(env, monkeypatch, moved):
    bare, _captures = _run(env, monkeypatch, _plan("merge"))
    if moved:
        gates_ = json.loads(_sql(env, "SELECT gates_json FROM runs")[0][0])
        gates_.pop("rebase_carry")
        _sql(env, "UPDATE runs SET gates_json=?", json.dumps(gates_))
        _move_main(env, bare, {"NOTES.md": "unrelated\n"})
        _rebase(env)
    code, out = env.office("land")
    assert code == 0, out
    (rid,), = _sql(env, "SELECT id FROM runs")
    approval = _approvals(env)[0]
    _commit, gate, round_no, revision = _lane_review(env, "T1")
    assert approval == (
        f"{approval.splitlines()[0]}\n\noffice: run {rid[:8]} T1 convergence review APPROVED (gate {gate}, round "
        f"{round_no}) on revision {revision or '-'}; landing on main through office land, merge pinned to this head. "
        "This is the PR's independent review; no separate /review is needed.")


def test_a_waived_gate_is_never_said_to_have_judged_the_differing_screens(env, monkeypatch):
    bare, captures = _run(env, monkeypatch, _plan("merge"))
    captures.colours[("T2", "desktop", "default")] = (200, 0, 0)
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    env.script(visual_reviewer=[{"reply": "EVIDENCE_STATUS: INVALID_COMPARISON\nNEXT recapture"}])
    _rebase(env)
    assert _s_rebase(env)["status"] == "evidence_blocked", _s_rebase(env)
    env.office("approve", "waive", "S-rebase:visual", "--as", "orchestrator", "--reason", "not comparable", check=0)
    code, out = env.office("land")
    assert code == 0, out
    approval = _approvals(env)[-1]
    assert "no reviewer approved the other 1" in approval, approval
    assert "Waived on this composition: S-rebase:visual" in approval, approval


def test_the_approved_screens_are_the_approved_gates_own_capture(env, monkeypatch, tmp_path):
    """A later capture of the same composition that no one approved never stands in for the approved one. An
    orchestrator fallback approval, which captured nothing, stands on the capture of the gate it replaces."""
    _run(env, monkeypatch)
    con = env.con()
    run = state.get_run(con, _sql(env, "SELECT id FROM runs")[0][0])
    lane = dict(con.execute("SELECT * FROM gates WHERE kind='visual'").fetchone())
    path = con.execute("SELECT path FROM evidence WHERE gate_id=? AND kind='capture_receipt' AND task_id IS NULL",
                       (lane["id"],)).fetchone()[0]
    frames = json.loads(Path(path).read_text())["frames"]
    other = tmp_path / "other.png"
    other.write_bytes(_png((200, 0, 0)))
    later = [{**f, "screenshot": str(other)} for f in frames]
    receipt = tmp_path / "later.json"
    receipt.write_text(json.dumps({"frames": later}))

    def gate(gate_id: str, **changes) -> None:
        row = {**lane, "id": gate_id, **changes}
        con.execute(f"INSERT INTO gates({', '.join(row)}) VALUES({', '.join('?' * len(row))})", list(row.values()))

    gate("Gnext", status="running", verdict=None, created_at="9999")
    state.record_evidence(con, run["id"], "capture_receipt", receipt, gate_id="Gnext")
    gate("Grejected", status="done", verdict="RECHECK", created_at="9998")  # newer, captured, and rejected
    state.record_evidence(con, run["id"], "capture_receipt", receipt, gate_id="Grejected")
    found = visual_carry.compare(con, run, ["T1", "T2"], later, exclude="Gnext")
    assert (found.matched, found.approved) == (0, (lane["id"],)), found

    con.execute("UPDATE gates SET verdict=NULL, review_status='UNAVAILABLE' WHERE id=?", (lane["id"],))
    gate("Gfallback", created_at=lane["created_at"] + "1")
    found = visual_carry.compare(con, run, ["T1", "T2"], frames, exclude="Gnext")
    assert (found.differing, found.approved) == ((), ("Gfallback",)), found
    con.commit()
    con.close()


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
    assert all(rev == head and moved for rev, head, moved in captures.trees), captures.trees
    if merges:
        assert code == 0 and "T1 #1 merged" in out, out
        assert any("3 of 3 screen(s)" in s for s in _events(env, "convergence.screens_matched"))
    else:
        assert code == 4 and "approval-not-carried" in out and "1 of 3 screen(s) differ" in out, out
        assert "office land --rebase" in out and [p["state"] for p in gh(env)["prs"]] == ["open", "open"], out


def test_an_updated_head_whose_capture_is_not_comparable_merges_nothing(env, monkeypatch):
    bare, captures = _run(env, monkeypatch, _plan("merge"))
    approved = next(env.state.rglob(f"evidence/lanes/{_lane_gate(env)}.json"))

    def move():
        # Identical screens behind a wall: only the evidence status says they cannot be trusted.
        captures.blocked = {"evidence_status": "INVALID_COMPARISON", "cause": "sign-in wall", "reason": "auth_wall",
                            "receipt_path": str(approved)}
        _move_main(env, bare, {"NOTES.md": "unrelated\n"})

    _behind_once(env, bare, monkeypatch, move)
    code, out = env.office("land")
    assert code == 4 and "approval-not-carried" in out and "screens could not be captured" in out, out
    assert [p["state"] for p in gh(env)["prs"]] == ["open", "open"], out


def test_an_updated_head_whose_design_reference_changed_merges_nothing(env, monkeypatch):
    bare, captures = _run(env, monkeypatch, _plan("merge"), references={"T2": JPEG})

    def move():
        captures.references["T2"] = JPEG + b"!"
        _move_main(env, bare, {"NOTES.md": "unrelated\n"})

    _behind_once(env, bare, monkeypatch, move)
    code, out = env.office("land")
    assert code == 4 and "1 of 3 screen(s) differ" in out and "the design reference changed" in out, out
    assert [p["state"] for p in gh(env)["prs"]] == ["open", "open"], out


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
    short = put("short.png", _png((1, 2, 3), (8, 4)))  # every row it has matches: only the size differs
    assert not visual.png_same_pixels(plain, short) and not visual.png_same_pixels(short, plain)
    assert not visual.png_same_pixels(plain, tmp_path / "absent.png")
    assert not visual.png_same_pixels(put("bad.png", b"not a png"), put("other.png", b"nor this"))
    red, blue = (put(f"{name}.png", _palette_png(colour)) for name, colour in (("red", b"\xff\0\0"),
                                                                              ("blue", b"\0\0\xff")))
    assert not visual.png_same_pixels(red, blue)  # the same indices into different palettes


def test_equivalent_encodings_of_the_same_pixels_match(tmp_path):
    def same(first: bytes, second: bytes) -> bool:
        (tmp_path / "a.png").write_bytes(first)
        (tmp_path / "b.png").write_bytes(second)
        return visual.png_same_pixels(tmp_path / "a.png", tmp_path / "b.png")

    red, blue = b"\xff\0\0", b"\0\0\xff"
    indexed = _encoded_png(3, b"\0\1\0\1", plte=red + blue)
    assert same(indexed, _encoded_png(3, b"\1\0\1\0", plte=blue + red))  # a reordered palette
    assert same(indexed, _encoded_png(2, (red + blue) * 2))
    assert same(indexed, _encoded_png(6, (red + b"\xff" + blue + b"\xff") * 2))
    assert not same(indexed, _encoded_png(3, b"\0\1\0\1", plte=blue + red))
    assert not same(indexed, _encoded_png(3, b"\0\1\0\1", plte=red + blue, trns=b"\x80"))
    grey = _encoded_png(0, b"\7\7\7\7")
    assert same(grey, _encoded_png(2, b"\7" * 12))
    assert not same(_encoded_png(2, b"\7" * 12), _encoded_png(2, b"\7" * 12, trns=b"\0\7" * 3))
    assert same(grey, _encoded_png(4, b"\7\xff" * 4))
    assert not same(grey, _encoded_png(4, b"\7\x80" * 4))
    clear = _encoded_png(6, b"\7\7\7\0" * 4)
    assert same(clear, _encoded_png(2, b"\7" * 12, trns=b"\0\7" * 3))
    assert same(clear, _encoded_png(0, b"\7" * 4, trns=b"\0\7"))
    assert not same(grey, clear)


def test_identical_undecodable_screens_never_match(tmp_path):
    good = _png((1, 2, 3))
    for name, data in {
        "text": b"not a png",
        "cut": good[:45],
        "filter": _encoded_png(2, b"\1" * 12, kind=9),
        "index": _encoded_png(3, b"\5" * 4, plte=b"\1\2\3"),
        "no-palette": _encoded_png(3, b"\0" * 4),
    }.items():
        path = tmp_path / f"{name}.png"
        path.write_bytes(data)
        assert not visual.png_same_pixels(path, path), name
    (tmp_path / "good.png").write_bytes(good)
    assert visual.png_same_pixels(tmp_path / "good.png", tmp_path / "good.png")


def test_a_screen_that_is_not_a_whole_png_matches_nothing(tmp_path):
    lines = (b"\0" + bytes((1, 2, 3)) * 8) * 6
    stream = zlib.compress(lines)
    end = _chunk(b"IEND", b"")

    signature = b"\x89PNG\r\n\x1a\n"

    def ihdr(method: int = 0, filtering: int = 0) -> bytes:
        return _chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 6, 8, 2, method, filtering, 0))

    def png(*idat: bytes, head: bytes = ihdr(), tail: bytes = end) -> bytes:
        return signature + head + b"".join(_chunk(b"IDAT", part) for part in idat) + tail

    def flip(data: bytes, at: int) -> bytes:
        return data[:at] + bytes([data[at] ^ 1]) + data[at + 1:]

    def put(name: str, data: bytes) -> Path:
        (tmp_path / f"{name}.png").write_bytes(data)
        return tmp_path / f"{name}.png"

    good = put("good", png(stream))
    split = put("split", png(stream[:3], stream[3:-4], stream[-4:]))
    assert visual.png_same_pixels(good, good) and visual.png_same_pixels(split, split)
    assert visual.png_same_pixels(good, split)
    text = _chunk(b"tEXt", b"Comment\0captured")
    whole = png(stream)
    last_crc = len(whole) - len(end) - 1  # the last byte of the IDAT checksum
    broken = {
        "no-trailer": png(stream[:-4]),
        "damaged-trailer": png(stream[:-4] + bytes(4)),
        "short-scanlines": png(zlib.compress(lines[:-1])),
        "extra-scanlines": png(zlib.compress(lines + b"\0")),
        "bytes-after-stream": png(stream + b"\0"),
        "cut-idat": whole[:last_crc - 6],
        "cut-iend": whole[:-2],
        "bad-idat-crc": flip(whole, last_crc),
        "bad-ihdr-crc": flip(whole, len(signature + ihdr()) - 1),
        "bad-iend-crc": flip(whole, len(whole) - 1),
        "no-iend": png(stream, tail=b""),
        "bytes-after-iend": whole + b"\0",
        "unknown-compression": png(stream, head=ihdr(method=1)),
        "unknown-filtering": png(stream, head=ihdr(filtering=1)),
        "header-not-first": png(stream, head=text + ihdr()),
        "two-headers": png(stream, head=ihdr() + ihdr()),
        "data-after-iend": signature + ihdr() + end + _chunk(b"IDAT", stream) + end,
        "text-after-iend": png(stream, tail=end + text),
        "broken-idat-run": png(stream[:3], tail=text + _chunk(b"IDAT", stream[3:]) + end),
        "unknown-critical": png(stream, head=ihdr() + _chunk(b"ABCD", b"")),
    }
    for name, data in broken.items():
        path = put(name, data)
        assert not visual.png_same_pixels(path, path), name
        assert not visual.png_same_pixels(good, path) and not visual.png_same_pixels(path, good), name
    # Only the comparison is strict: the blank-page check reads these as before. A flat page this large deflates
    # to under 5%, so the check counts its pixels.
    flat = zlib.compress((b"\0" + bytes((1, 2, 3)) * 80) * 60)
    large = _chunk(b"IHDR", struct.pack(">IIBBBBB", 80, 60, 8, 2, 0, 0, 0))
    for name, data in {"flat": png(flat, head=large), "flat-no-trailer": png(flat[:-4], head=large),
                       "flat-no-iend": png(flat, head=large, tail=b"")}.items():
        assert visual.png_dominant_ratio(put(name, data)) == 1.0, name


_RGB, _ENTRY = b"\1\2\3", b"\x07\x08\x09"
# Every chunk but IHDR, PLTE, tRNS, IDAT and IEND, whether or not a viewer would let it change a pixel.
_EXTRA_CHUNKS = ("gAMA", "cHRM", "sRGB", "iCCP", "cICP", "sBIT", "bKGD", "acTL", "tEXt", "zTXt", "iTXt", "tIME",
                 "pHYs", "eXIf", "prVt", "ABCD")
_NOTE = (b"tEXt", b"Comment\0captured")
# name: (colour type, chunks before IDAT, chunks after it, bytes added to IHDR[, other _chunked_png arguments])
MALFORMED_PNGS = {
    **{f"extra-{tag}": (2, ((tag.encode(), b"\0"),), (), b"") for tag in _EXTRA_CHUNKS},
    "extra-after-idat": (2, (), (_NOTE,), b""),
    "extra-before-ihdr": (2, (), (), b"", {"head": _chunk(*_NOTE)}),
    "idat-run-broken": (2, (), (_NOTE, (b"IDAT", b"")), b""),
    "ihdr-repeated": (2, ((b"IHDR", struct.pack(">IIBBBBB", 80, 60, 8, 2, 0, 0, 0)),), (), b""),
    "ihdr-compression": (2, (), (), b"", {"methods": b"\1\0\0"}),
    "ihdr-filtering": (2, (), (), b"", {"methods": b"\0\1\0"}),
    "ihdr-interlace": (2, (), (), b"", {"methods": b"\0\0\1"}),
    "iend-payload": (2, (), (), b"", {"iend": b"\0"}),
    "iend-repeated": (2, (), (), b"", {"tail": _chunk(b"IEND", b"")}),
    "chunk-after-iend": (2, (), (), b"", {"tail": _chunk(*_NOTE)}),
    "idat-after-iend": (2, (), (), b"", {"tail": _chunk(b"IDAT", b"") + _chunk(b"IEND", b"")}),
    "bytes-after-iend": (2, (), (), b"", {"tail": b"\0"}),
    "trns-grey-length": (0, ((b"tRNS", b"\0"),), (), b""),
    "trns-rgb-length": (2, ((b"tRNS", b"\0\1"),), (), b""),
    "trns-grey-high-byte": (0, ((b"tRNS", b"\1\0"),), (), b""),
    "trns-rgb-high-byte": (2, ((b"tRNS", b"\1\0" * 3),), (), b""),
    "trns-indexed-without-plte": (3, ((b"tRNS", b"\x80"),), (), b""),
    "trns-indexed-empty": (3, ((b"PLTE", _RGB), (b"tRNS", b"")), (), b""),
    "trns-longer-than-palette": (3, ((b"PLTE", _RGB), (b"tRNS", b"\x80\x80")), (), b""),
    "trns-on-grey-alpha": (4, ((b"tRNS", b"\0\1"),), (), b""),
    "trns-on-rgba": (6, ((b"tRNS", b"\0\1" * 3),), (), b""),
    "trns-repeated": (2, ((b"tRNS", b"\0\1" * 3),) * 2, (), b""),
    "trns-before-plte-indexed": (3, ((b"tRNS", b"\x80"), (b"PLTE", _RGB)), (), b""),
    "trns-before-plte-rgb": (2, ((b"tRNS", b"\0\1" * 3), (b"PLTE", _ENTRY)), (), b""),
    "trns-after-idat": (2, (), ((b"tRNS", b"\0\1" * 3),), b""),
    "plte-missing": (3, (), (), b""),
    "plte-repeated": (3, ((b"PLTE", _RGB),) * 2, (), b""),
    "plte-after-idat": (3, (), ((b"PLTE", _RGB),), b""),
    "plte-after-idat-rgb": (2, (), ((b"PLTE", _ENTRY),), b""),
    "plte-on-grey": (0, ((b"PLTE", _ENTRY),), (), b""),
    "plte-on-grey-alpha": (4, ((b"PLTE", _ENTRY),), (), b""),
    "plte-empty": (2, ((b"PLTE", b""),), (), b""),
    "plte-over-256-entries": (2, ((b"PLTE", _RGB * 257),), (), b""),
    "plte-not-threes": (3, ((b"PLTE", _RGB + b"\0"),), (), b""),
    "ihdr-too-long": (2, (), (), b"\0"),
    "ihdr-too-short": (2, (), (), None),
}


def _chunked_png(ctype: int, before: tuple = (), after: tuple = (), extra: bytes | None = b"", *, head: bytes = b"",
                 methods: bytes = b"\0\0\0", iend: bytes = b"", tail: bytes = b"") -> bytes:
    """An 80x60 PNG of zero samples with these chunks around IDAT, large enough for the blank-page check to count
    its pixels. `extra` None cuts IHDR one byte short."""
    ihdr = struct.pack(">IIBB", 80, 60, 8, ctype) + methods
    row = bytes(80 * {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype])
    return (b"\x89PNG\r\n\x1a\n" + head + _chunk(b"IHDR", ihdr[:-1] if extra is None else ihdr + extra)
            + b"".join(_chunk(*c) for c in before) + _chunk(b"IDAT", zlib.compress((b"\0" + row) * 60))
            + b"".join(_chunk(*c) for c in after) + _chunk(b"IEND", iend) + tail)


@pytest.mark.parametrize("name", MALFORMED_PNGS)
def test_a_png_with_a_malformed_or_extra_chunk_matches_nothing(tmp_path, name):
    ctype, before, after, extra, *options = MALFORMED_PNGS[name]
    bad, twin = tmp_path / "bad.png", tmp_path / "twin.png"
    bad.write_bytes(_chunked_png(ctype, before, after, extra, **(options[0] if options else {})))
    # The clean twin has the same colour type and only the chunks that type needs.
    twin.write_bytes(_chunked_png(ctype, ((b"PLTE", _RGB),) if ctype == 3 else ()))
    assert visual.png_same_pixels(twin, twin)
    assert not visual.png_same_pixels(bad, bad)
    assert not visual.png_same_pixels(bad, twin) and not visual.png_same_pixels(twin, bad)
    # Only the comparison is strict. A short or interlaced header cannot be read at all.
    assert visual.png_dominant_ratio(bad) == (None if name in ("ihdr-too-short", "ihdr-interlace") else 1.0)


@pytest.mark.parametrize("ctype, chunks", [
    (0, ((b"tRNS", b"\0\1"),)),
    (2, ((b"PLTE", _RGB * 256), (b"tRNS", b"\0\1" * 3))),
    (3, ((b"PLTE", _RGB * 256), (b"tRNS", b"\x80" * 256))),
    (3, ((b"PLTE", _RGB * 2), (b"tRNS", b"\x80"))),
    (6, ((b"PLTE", _ENTRY),)),
    (2, ((b"IDAT", b""),)),  # how the stream is split over IDAT chunks changes nothing
])
def test_a_png_with_allowed_pixel_chunks_matches_itself(tmp_path, ctype, chunks):
    path = tmp_path / "good.png"
    path.write_bytes(_chunked_png(ctype, chunks))
    assert visual.png_same_pixels(path, path)


# ------------------------------------------------------------------ every outcome, with and without update-branch

# Unreachable, because update-branch's proof refuses before a comment is posted: a degraded review with an updated
# head (only an independent review counts, so those rows assert the refusal), and likewise a code review waived after
# a review that rejected (the waived rows use one that never completed). An unmoved composition has no S-rebase
# review, so there the proof's own carry text is all that runs.
@pytest.mark.parametrize("head", ["pushed", "updated-same-base", "updated-newer-base"])
@pytest.mark.parametrize("outcome", ["carry", "difference", "full-review", "degraded", "waived-code", "waived-visual"])
def test_the_land_comment_says_what_ran_whatever_made_the_head(env, monkeypatch, outcome, head):
    bare, captures = _run(env, monkeypatch, _plan("merge"))
    reviewed = outcome in ("full-review", "degraded", "waived-code")
    if reviewed:
        monkeypatch.setattr(rebase_carry, "MAX_DIFFERENCE_LINES", -1)
    if outcome == "waived-code":
        env.script(convergence_reviewer=[{"reply": "VERDICT: RECHECK\nFINDING P1 | high | blocking | T1 | add has no "
                                                   "contract | add one\nNEXT fix it"}])
    if outcome == "waived-visual":
        captures.blocked = {"evidence_status": "CAPTURE_BLOCKED", "cause": "the preview did not start"}
    commit, lane_gate, _round, _revision = _lane_review(env, "T1")
    identical = outcome in ("carry", "waived-visual")
    _move_main(env, bare, {"NOTES.md": "one\n"} if identical else None, executable=None if identical else "calc.py")
    _rebase(env)
    if outcome == "waived-visual":
        env.office("approve", "waive", "S-rebase:visual", "--as", "orchestrator", "--reason", "preview is down",
                   check=0)
        captures.blocked = None
    if outcome == "waived-code":
        env.office("waive", "S-rebase", "--reason", "the open finding is a naming note with no effect on behaviour",
                   check=0)
        _sql(env, "UPDATE gates SET review_status='UNAVAILABLE', verdict=NULL WHERE scope='S-rebase' "
                  "AND kind='convergence_review'")
    if outcome == "degraded":  # the orchestrator fallback whose session could not be told apart
        _sql(env, "UPDATE gates SET independence='degraded-orchestrator' WHERE kind='convergence_review'")
    base = _landing(env)["rebase"]["onto"]
    identity = rebase_carry.identity_of(rebase_carry.patch(env.repo, base,
                                                           _landing(env)["convergence"]["S-rebase"]["commit"]))
    newest, calls = [], []
    if head != "pushed":
        move = (lambda: newest.append(_move_main(env, bare, {"OTHER.md": "two\n"}))) \
            if head == "updated-newer-base" else (lambda: None)
        calls = _behind_once(env, bare, monkeypatch, move)
    code, out = env.office("land")
    if outcome == "degraded" and head != "pushed":
        assert code == 4 and "approval-not-carried" in out, out
        assert not any(calls[1] in a for a in _approvals(env)), _approvals(env)  # only the head before the update
        return
    assert code == 0, out
    approval = _approvals(env)[-1 if calls else 0]  # the first one names the head before update-branch
    if calls:
        assert approval.splitlines()[0] == f"REVIEW: APPROVED head {calls[1]}", approval
    assert f"new base {base}" in approval and f"patch identity {identity}" in approval, approval
    assert "independent review" not in approval, approval

    lane = f"approved commit {commit} (gate {lane_gate}"
    s_gates = _sql(env, "SELECT id FROM gates WHERE scope='S-rebase' AND kind='convergence_review'")
    if identical:
        assert f"approved commit {commit} (convergence review gate {lane_gate})" in approval, approval
        assert ("No new review ran" if outcome == "waived-visual" else "No new code review ran. Screens") in approval
    elif outcome == "difference":
        assert f"(S-rebase gate {s_gates[0][0]}, round 1) of only the difference" in approval, approval
        assert f"building on {lane})" in approval, approval
    elif outcome == "full-review":
        assert f"earlier approval: {lane})." in approval, approval
        assert f"reviewed again there: convergence review APPROVED (S-rebase gate {s_gates[0][0]}, round 1)." in approval
    elif outcome == "degraded":
        note = "a degraded, non-independent orchestrator fallback"
        assert f"earlier approval: {lane}, {note})." in approval, approval
        assert f"(S-rebase gate {s_gates[0][0]}, round 1, {note})." in approval, approval
    else:
        assert f"earlier approval: {lane})." in approval and "no review approved the change there" in approval
    waived = {"waived-code": "S-rebase:convergence_review", "waived-visual": "S-rebase:visual"}.get(outcome)
    assert (f"Waived on this composition: {waived}" in approval) if waived else "Waived" not in approval, approval

    if head == "updated-newer-base":
        assert (f"The default branch moved again after base {base}: this head is on new base {newest[0]}, patch "
                f"identity {identity}. No new review ran on it") in approval, approval
    else:
        assert "moved again" not in approval, approval
        if reviewed or outcome == "difference":
            assert "No new review ran" not in approval and "no new review ran" not in approval, approval


def test_a_degraded_screen_review_is_named_as_such(env, monkeypatch):
    bare, captures = _run(env, monkeypatch, _plan("merge"))
    captures.colours[("T2", "desktop", "default")] = (200, 0, 0)
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    env.script(visual_reviewer=[_ok("new-T2-desktop-default.png", "approved-T2-desktop-default.png")])
    _rebase(env)
    gate = _visual_gates(env)[-1][6]
    _sql(env, "UPDATE gates SET independence='degraded-orchestrator' WHERE id=?", gate)
    code, out = env.office("land")
    assert code == 0, out
    approval = _approvals(env)[-1]
    assert (f"visual gate {gate} (a degraded, non-independent orchestrator fallback) approved the other 1;"
            in approval), approval


def test_a_lane_review_that_covered_the_moved_tree_is_named_as_what_ran_there(env, monkeypatch):
    plan = PLAN_TWO.replace("depends: none", "depends: none\nlane: core").replace(
        "blast_radius: repo\n", "blast_radius: repo\nend_state: merge\n")
    bare = _run_delta(env, monkeypatch, plan)
    landing = _landing(env)
    first = _sql(env, "SELECT id FROM gates WHERE scope='L-core'")[0][0]
    commit = landing["convergence"]["L-core"]["approved"]["commit"]
    landing["convergence"]["L-core"]["status"] = "waived"  # no APPROVED cleanup: the lane is reviewed again
    _sql(env, "UPDATE runs SET landing_json=?", json.dumps(landing))
    _move_files(env, bare, {"calc.py": PADDING + CONFLICT})
    _rebase_conflict(env)
    _repair(env, "T1", PADDING + GOOD_ADD + "\n\n" + CONFLICT, "calc.py")
    assert _s_rebase(env)["covered_by"] == "L-core", _s_rebase(env)
    (again,), = _sql(env, "SELECT id FROM gates WHERE scope='L-core' AND kind='convergence_review' AND id!=?", first)
    code, out = env.office("land")
    assert code == 0, out
    approval = _approvals(env)[0]
    assert f"earlier approval: approved commit {commit} (gate {first})." in approval, approval
    assert (f"reviewed again there: lane L-core convergence review APPROVED (gate {again}, round 1), which judged "
            "this exact tree, so no separate S-rebase review ran.") in approval, approval
    assert "no new review ran" not in approval, approval


def _rebase_conflict(env) -> None:
    code, out = env.office("land", "--rebase")
    assert code == 0 and "conflicts with origin/main" in out, out
