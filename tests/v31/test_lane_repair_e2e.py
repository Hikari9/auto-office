"""#1719: one lane RECHECK from start to land, in lane repair mode and in task mode.

The same script runs every mode: a three-task stack (calc.py <- mul.py <- sub.py) is judged, the reviewer's finding
is T1's, the command `office status` names does the repair, round 2 approves and `office land` merges. Harnesses and
GitHub are fakes, so the counts are Office's own: they are not GitHub's branch protection, merge queue or how it marks
a member PR, and not the builder time a real restack takes. Two tests check statements of
docs/review-convergence.md against the CLI. Then come the briefs of a resumed reviewer that works from a snapshot,
and the commands Office prints when a repair's session ended on a question.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from conftest import start_inline
from office import adapters, config, db, gates, guide, paths, questions
from test_agent_questions import ENDED_ON_QUESTION
from test_convergence_contract import _events, _gates, _q, _scope, finding
from test_lane_repair_amend import _follow
from test_land import _integration_tree, _main_tree
from test_lane_repair_landing import MEMBERS, MERGE, REPAIRED_ADD, _merges, _plan, _prs, _run, _task
from test_lane_repair_review import CHANGE, NOTICE, _brief_of, _ddir, _full_of, _repaired, _resumable
from test_lane_repair_routing import F1, FIX, OK, STACK, _brief, _lane, _reply, _status
from test_rebase_carry import _move_main, _s_rebase
from test_task_prs import gh, github

# What each mode costs for one finding owned by the first task of the stack.
LANE = {"executor_launches": 4, "restack_events": 0, "review_gates": 2, "merged_prs": 1}
TASK = {"executor_launches": 4, "restack_events": 2, "review_gates": 2, "merged_prs": 3}
REPAIR = {"lane": ("office dispatch X1", ("dispatch", "X1")), "task": ("office rerun T1", ("rerun", "T1", "--fresh"))}


def _repaired_and_approved(env, monkeypatch, mode: str | None, extra: tuple[str, ...] = ()):
    """Start, approve and dispatch the stack; take the first round's RECHECK; run the repair status names."""
    bare = github(env, monkeypatch)
    env.trust()
    env.script(executor=[*STACK, FIX], convergence_reviewer=[_reply(F1), OK])
    pin = ("--set", f"review.repair_mode={mode}") if mode else ()
    start_inline(env, plan=_plan(), extra=(*pin, *extra))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, check=0)
    assert _scope(env, "L-T1")["status"] == "recheck"
    assert {(r["task_id"], r["code"]) for r in _q(env, "SELECT task_id, code FROM findings")} == {("T1", "F1")}

    named, command = REPAIR[mode or "task"]
    assert named in _status(env)["next"], _status(env)["next"]
    env.office(*command, check=0)

    assert set(_status(env)["tasks"].values()) == {"accepted"}, _status(env)
    assert _scope(env, "L-T1")["status"] == "approved"
    return bare


def _counts(env) -> dict:
    return {"executor_launches": [c["role"] for c in env.calls()].count("executor"),
            "restack_events": len(_events(env, "task.restacked")),
            "review_gates": len(_gates(env, "convergence_review")), "merged_prs": len(_merges(env))}


def _merged_without_the_review_status(env) -> list[int]:
    """The approval of the combined version counts for exactly the merged heads that version contains."""
    status = [c[3].rpartition("/")[2] for c in gh(env)["calls"] if c[:3] == ["api", "--method", "POST"]]
    read = _gates(env, "convergence_review")[-1]["revision_id"].rpartition("@")[2]
    merged = {int(c[2]): c[c.index("--match-head-commit") + 1] for c in _merges(env)}
    holds = {sha: paths.is_ancestor(env.repo, sha, read) for sha in merged.values()}
    assert status == [sha for sha in merged.values() if holds[sha]], (status, merged, holds)
    return [number for number, sha in merged.items() if not holds[sha]]


@pytest.mark.parametrize("mode,expected", [("lane", LANE), ("task", TASK), (None, TASK)],
                         ids=["lane", "task", "default"])
def test_a_first_task_finding_from_recheck_to_land(env, monkeypatch, mode, expected):
    bare = _repaired_and_approved(env, monkeypatch, mode)

    code, out = env.office(*MERGE)

    assert code == 0, out
    assert _counts(env) == expected, out
    assert _merged_without_the_review_status(env) == [], out
    assert [(g["round"], g["verdict"]) for g in _gates(env, "convergence_review")] == [(1, "RECHECK"), (2, "APPROVED")]
    assert _main_tree(env, bare) == _integration_tree(env)
    assert "return b + a" in env.git("--git-dir", str(bare), "show", "main:calc.py")
    assert {t: _task(env, t)["pr"]["merged"] for t in MEMBERS} == dict.fromkeys(MEMBERS, True)
    assert ("X1" in _prs(env)) == (mode == "lane")


def test_the_default_repair_mode_stays_task(env):
    assert config.resolve(None)[0]["review"]["repair_mode"] == "task"
    env.office("start", "g", "--planner", "inline", check=0)
    assert "lane_repair" not in _run(env)["gates"]


def test_a_default_branch_moved_after_approval_still_lands_one_pr(env, monkeypatch):
    bare = _repaired_and_approved(env, monkeypatch, "lane", ("--set", "review.rebase_carry=true"))
    assert {"lane_repair", "rebase_carry"} <= set(_run(env)["gates"])
    moved = _move_main(env, bare, {"NOTES.md": "unrelated\n"})

    env.office("land", "--rebase", check=0)
    code, out = env.office(*MERGE)

    assert code == 0, out
    # The approval carries: the moved base costs no executor, no restack and no third review.
    assert _counts(env) == LANE and _merged_without_the_review_status(env) == [], out
    assert _s_rebase(env)["carry"]["new_base"] == moved
    assert not [g for g in _gates(env, "convergence_review") if g["scope"] == "S-rebase"]
    lane = _prs(env)["X1"]
    repair = _q(env, "SELECT commit_sha FROM revisions WHERE id=?", (_task(env, "X1")["accepted_revision_id"],))[0]
    assert [c[2] for c in _merges(env)] == [str(lane["number"])] and lane["merged_head"] == repair["commit_sha"]
    assert env.git("--git-dir", str(bare), "show", "main:NOTES.md") == "unrelated\n"
    assert "return b + a" in env.git("--git-dir", str(bare), "show", "main:calc.py")


# ------------------------------------------------------------------ what the reference says to do

def _reference_says(*sentences: str) -> None:
    text = " ".join((Path(__file__).parents[2] / "docs" / "review-convergence.md").read_text().split())
    for sentence in sentences:
        assert sentence in text, sentence


def test_dismissing_a_cleanup_after_fix_leaves_the_repair_as_the_reference_says(env):
    cleanup = finding("F1", owner="T1", blocking=False, what="the sum should commute")
    env.trust()
    env.script(executor=[*STACK], convergence_reviewer=[{"reply": f"VERDICT: APPROVED\n{cleanup}\nNEXT proceed"}])
    start_inline(env, plan=_plan(), extra=("--set", "review.repair_mode=lane"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, check=0)
    env.office("disposition", "L-T1:F1", "fix", check=0)
    assert _task(env, "X1")["status"] == "planned" and "office dispatch X1" in _status(env)["next"]

    env.office("disposition", "L-T1:F1", "dismissed", "--", "not a problem", check=0)

    assert _task(env, "X1")["status"] == "planned"
    assert any("sum should commute" in line for line in _task(env, "X1")["accept"])
    _reference_says("dismissing that finding afterwards does not recall it, as in task mode",
                    "(`office dispatch X1` for a repair that has not run)")


def test_the_reference_command_for_a_stronger_repair_producer_is_accepted(env):
    env.trust()
    again = {"write": {"calc.py": REPAIRED_ADD + "# again\n"}, "submit": True}
    env.script(executor=[*STACK, FIX, again], convergence_reviewer=[_reply(F1), _reply(F1), OK])
    start_inline(env, plan=_plan(), extra=("--set", "review.repair_mode=lane", "--review-rounds", "2"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, check=0)
    env.office("dispatch", "X1", check=0)
    env.office("decide", "L-T1", "escalate", "--quote", "try a stronger producer", check=0)

    env.office("rerun", "X1", "--fresh", "--reroute", check=0)

    assert len(_q(env, "SELECT 1 FROM dispatches WHERE task_id='X1' AND role='executor'")) == 2
    assert _scope(env, "L-T1")["status"] == "approved", _status(env)
    _reference_says("a lane repair: `office rerun X1 --fresh --reroute`")


# ------------------------------------------------------------------ a resumed reviewer on a snapshot

def test_a_resumed_reviewer_on_a_snapshot_is_never_told_the_shared_checkout(env, monkeypatch):
    """A reviewer with no read-only sandbox reads a snapshot, so neither of its briefs may name the shared checkout."""
    resumed = _resumable(monkeypatch)
    profile, review, checkouts = adapters.profile, gates.run_reviewer, []

    def guarded(adapter, kind):
        found = profile(adapter, kind)
        return found and {**found, "verify_worktree_unchanged": True}

    def recording(con, run, gate, role, brief, **kw):
        checkouts.append(str(kw["cwd"]))
        return review(con, run, gate, role, brief, **kw)

    monkeypatch.setattr(adapters, "profile", guarded)
    monkeypatch.setattr(gates, "run_reviewer", recording)

    first, second = _repaired(env)

    assert resumed == [(second["reviewer_dispatch_id"], first["reviewer_dispatch_id"])]
    brief, full = _brief_of(env, second), _full_of(env, second).read_text()
    assert CHANGE in brief and NOTICE in brief, brief
    snapshot = str(_ddir(env, second) / "snapshot")
    for text in (brief, full):
        assert snapshot in text and checkouts[-1] not in text, text


# ------------------------------------------------------------------ a repair that ended on a question

# The commands Office printed for any task before lane repair knew about them, and still prints for every other one.
ENDED = ('office answer T1 -- "<answer>"; if the answer changes scope or acceptance: office amend T1 --contract -- '
         '"<delta>" instead (else office amend T1 --no-review --reason "answer" -- "<answer>"); then office rerun T1 '
         '--resume|--fresh')
ANSWERED = ("office rerun T1 --resume|--fresh (the new session's brief carries the answer); a scope or acceptance "
            'change needs office amend T1 --contract -- "<delta>"')
ASKED = {"raw": ENDED_ON_QUESTION}


def _blocked_on_the_question(env) -> str:
    (summary,) = [e["summary"] for e in _events(env, "task.blocked") if "ended on a question" in e["summary"]]
    return summary


def _repair_asks(env, monkeypatch) -> list[str | None]:
    """X1's session ends on a question. Returns the write transaction open at each hint Office built meanwhile."""
    _lane(env, [_reply(F1)], ASKED)
    held, hint = [], questions.answer_command

    def recording(d, q):
        held.append(db.in_write_transaction())
        return hint(d, q)

    monkeypatch.setattr(questions, "answer_command", recording)
    env.office("dispatch", "X1")
    assert _task(env, "X1")["status"] == "blocked", _task(env, "X1")
    return held


def _printed(env) -> dict[str, str]:
    """The three places the question's commands are read: the event, `office status` and the answer result."""
    blocked = _blocked_on_the_question(env)
    code, status = env.office("status")
    assert code == 0 and "question: X1" in status, status
    code, answered = env.office("answer", "X1", "--", "keep the public names")
    assert code == 0, answered
    return {"blocked": blocked, "status": next(line for line in status.splitlines() if "question: X1" in line),
            "answered": answered}


def test_a_repair_that_ended_on_a_question_names_amend_commands_office_accepts(env, monkeypatch):
    held = _repair_asks(env, monkeypatch)
    assert any(held), held  # `dispatch` asks for the hint inside its write transaction

    printed = _printed(env)

    for where, text in printed.items():
        assert "office amend X1" not in text, (where, text)
        assert "edit the T1, T2, T3 task entries that change in " in text, (where, text)
        assert "office amend plan --contract -- " in text, (where, text)
    for where, text in printed.items():
        assert "--no-review" not in text and "office rerun X1 --resume|--fresh" in text, (where, text)


@pytest.mark.parametrize("where", ["blocked", "status", "answered"])
def test_the_printed_contract_step_of_a_repairs_question_is_followed(env, monkeypatch, where):
    _repair_asks(env, monkeypatch)
    # The first two offer the amendment instead of an answer, so they are followed with the question still open.
    read = {"blocked": lambda: _blocked_on_the_question(env), "status": lambda: env.office("status")[1],
            "answered": lambda: _printed(env)["answered"]}

    _follow(env, read[where](), "scope: calc.py\n", "scope: calc.py, README.md\n")

    assert "README.md" in _task(env, "X1")["scope"]


def test_an_answered_repair_reruns_with_the_answer_and_keeps_its_members_accepted(env, monkeypatch):
    _repair_asks(env, monkeypatch)
    assert "office answer X1 -- " in _printed(env)["blocked"]  # `_printed` has run that command

    code, out = env.office("rerun", "X1", "--fresh")

    assert code == 0, out
    assert [_status(env)["tasks"][t] for t in MEMBERS] == ["accepted"] * 3, _status(env)
    assert "keep the public names" in _brief(env, "X1")


def test_a_separate_planner_is_told_to_amend_a_repairs_members(env, monkeypatch):
    monkeypatch.setattr(guide, "_planner_revises", lambda *a: True)
    _repair_asks(env, monkeypatch)

    for where, text in _printed(env).items():
        assert "office amend T1,T2,T3 --contract -- " in text, (where, text)
        assert "office amend X1" not in text and "edit the" not in text and "--no-review" not in text, (where, text)
        assert "office rerun X1 --resume|--fresh" in text, (where, text)


@pytest.mark.parametrize("mode", ["task", "lane"])
def test_every_other_tasks_question_names_the_same_commands_as_before(env, mode):
    _lane(env, [OK], mode=mode, dispatch=("T1",), executors=[ASKED])

    assert f"{ENDED}; work is preserved" in _blocked_on_the_question(env)
    status = env.office("status")[1]
    assert f"answer: {ENDED}; " in status, status
    code, out = env.office("answer", "T1", "--", "keep the public names")
    assert code == 0 and f"next: {ANSWERED}" in out.splitlines(), out


@pytest.mark.parametrize("task", ["T1", "X1"])
def test_a_live_question_names_the_same_command_as_before(task):
    d = {"id": "D1", "task_id": task, "run_id": "no-such-run"}  # nothing is read for a session that still listens
    widget = {"kind": "select", "options": [{"n": 1, "label": "yes"}, {"n": 2, "label": "no"}]}

    assert questions.answer_command(d, widget) == 'office answer D1 <1-2> (or office answer D1 -- "<text>")'
    assert questions.answer_command(d, {"kind": "text", "options": []}) == 'office answer D1 -- "<text>"'
