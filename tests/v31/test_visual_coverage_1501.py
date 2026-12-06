"""#1501: a visual reviewer that describes only part of a large screenshot set.

A complete verdict that leaves screenshots undescribed moves the review to the next reviewer route instead of
re-dispatching the same route with the same images, and a harness whose vision profile caps the images one reviewer
reads (`max_images`) is skipped for a bigger set. Reviewers are scripted fake harnesses; no real agent runs.
"""
from __future__ import annotations

import json

from conftest import GOOD_ADD
from test_convergence_contract import APPROVED, PLAN_VISUAL, _fake_capture, _q, _scope, _start

from office import adapters, gates, review_parse

FULL = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | the page renders its content\n" + APPROVED
PARTIAL = "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-other.png | a different screen\n" + APPROVED


def test_a_reply_whose_only_fault_is_undescribed_screenshots_is_a_coverage_miss():
    shots = ["a.png", "b.png", "c.png"]
    partial = review_parse.parse("EVIDENCE_STATUS: COMPARABLE\nOBSERVATION a.png | x\nVERDICT: APPROVED\nNEXT go",
                                 visual=True, contract="convergence-v1", screenshots=shots)
    assert not partial.valid and partial.coverage_only and partial.missing_observations == ["b.png", "c.png"]
    bare = review_parse.parse("EVIDENCE_STATUS: COMPARABLE\nVERDICT: APPROVED\nNEXT go", visual=True,
                              contract="convergence-v1", screenshots=shots)
    assert bare.coverage_only and bare.missing_observations == shots
    no_next = review_parse.parse("EVIDENCE_STATUS: COMPARABLE\nOBSERVATION a.png | x\nVERDICT: APPROVED",
                                 visual=True, contract="convergence-v1", screenshots=shots)
    assert not no_next.coverage_only, no_next.errors  # another fault: the reply is invalid, not just partial
    full = review_parse.parse("EVIDENCE_STATUS: COMPARABLE\n" + "".join(f"OBSERVATION {s} | x\n" for s in shots)
                              + "VERDICT: APPROVED\nNEXT go", visual=True, contract="convergence-v1", screenshots=shots)
    assert full.valid and not full.coverage_only and full.missing_observations == []


def test_a_vision_profile_max_images_skips_its_harness_only_above_the_cap():
    cap = adapters.profile(adapters.load_all()["agy"], "vision")["max_images"]
    assert cap == 120
    assert "harness:agy" in gates.image_cap_exclusions("vision", cap + 1)
    assert "harness:agy" not in gates.image_cap_exclusions("vision", cap)
    assert "harness:agy" not in gates.image_cap_exclusions("reviewer", 10_000)  # the code reviewer profile has no cap
    assert gates.image_cap_exclusions("vision", 0) == set()


def test_a_pinned_visual_reviewer_whose_harness_is_capped_is_routed_away(env, monkeypatch, tmp_path):
    """A --review-as pin is not handed more screenshots than its harness's max_images (#1501 review F1): the review
    moves to the next eligible route with a notice, as a cooled or reserve-blocked pin does."""
    _fake_capture(monkeypatch, tmp_path)
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"exit": 1}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    pin = "claude/claude-opus-5-5@high"
    monkeypatch.setattr(gates, "image_cap_exclusions", lambda kind, count: {"harness:claude"} if count else set())
    env.script(visual_reviewer=[{"reply": FULL}])
    env.office("review", "L-T1:visual", "--as", pin, check=0)
    last = _q(env, "SELECT harness, triple FROM dispatches WHERE role='visual_reviewer' AND kind='reviewer' "
                   "ORDER BY started_at DESC LIMIT 1")[0]
    assert last["harness"] != "claude", last["triple"]
    assert _q(env, "SELECT 1 FROM events WHERE summary LIKE '%cannot take 1 screenshots%'")


def test_a_visual_coverage_miss_runs_the_next_route_not_the_same_one_again(env, monkeypatch, tmp_path):
    _fake_capture(monkeypatch, tmp_path)
    _start(env, plan=PLAN_VISUAL, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"reply": PARTIAL}, {"reply": FULL}],
           probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    rows = _q(env, "SELECT triple, route_json FROM dispatches WHERE role='visual_reviewer' AND kind='reviewer' "
                   "ORDER BY started_at")
    assert len(rows) == 2 and rows[0]["triple"] != rows[1]["triple"], [r["triple"] for r in rows]
    failure = json.loads(rows[0]["route_json"])["review_attempt"]["failure"]
    assert failure["class"] == "coverage" and "described 0 of 1 screenshots" in failure["reason"], failure
    assert _q(env, "SELECT 1 FROM events WHERE kind='review.coverage_miss'")
    assert not _q(env, "SELECT 1 FROM events WHERE kind='review.fallback_queued' AND summary LIKE '%redispatch%'")
    assert _scope(env, "L-T1")["status"] == "approved"
