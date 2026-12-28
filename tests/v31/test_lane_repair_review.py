"""#1719: the review after a lane repair reads the change since the last reviewed commit.

Every run is the three-task stack of test_lane_repair_routing (calc.py <- mul.py <- sub.py), driven through the real CLI
with scripted fake executors and reviewers. No test runs a live model or a real capture. A "resumable" run is one where
the previous reviewer's session can be continued: herdr looks usable and its agent is gone. The launch itself then
runs the fake reviewer headless, as every launch in this suite does.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import GOOD_ADD, start_inline
from office import adapters, candidates, convergence, db, dispatch, gates, lane_delta, paths, rerun, visual
from test_convergence_contract import (APPROVED, _events, _fake_capture, _gates, _q, _scope, finding,
                                       recheck)
from test_lane_repair_landing import (MEMBERS, MERGE, REBASE_ONLY, REPAIRED_ADD, _plan, _run, _task,
                                      _task_block)
from test_lane_repair_routing import F1, FIX, OK, STACK, _lane, _lane_reviews, _reply, _status
from test_rebase_delta_review import PADDING, _move_main
from test_superseded_plan_review import _run_jobs
from test_task_prs import gh, github

CHANGE = "CHANGE REVIEW: you reviewed commit "
WHOLE = "DIFF (base -> composed revision):"
NOTICE = "If this session does not already hold your review"
SAID = "reviewed the change since"
CLAUDE = ("--as", "claude/claude-opus-5-5@medium")  # the capture fakes only reach the in-process claude supervisor


# ------------------------------------------------------------------ helpers

def _resumable(monkeypatch, *, failed_pane: bool = False) -> list[tuple[str, str]]:
    """Make every earlier reviewer session resumable; returns (dispatch, parent) of each launch given a resume. With
    `failed_pane` the first such launch then takes the real path of a pane that never came up with no headless resume
    form."""
    resumed: list[tuple[str, str]] = []
    launch = dispatch.launch

    def headless(run, d, kind, ddir, *, resume=None, **kw):
        out = launch(run, d, kind, ddir, **kw)
        if resume:
            resumed.append((d["id"], resume["parent"]))
            if failed_pane and len(resumed) == 1:
                spec = json.loads((ddir / "launch.json").read_text())
                dispatch._headless_resume(run, dict(d), kind, spec, {**resume, "session_id": None})
        if kind == "reviewer" and not (dispatch.state_dispatch(d["id"]) or {}).get("session_id"):
            dispatch._set_dispatch(d["id"], session_id=f"session-{d['id']}")  # the fake harness reports none
        return out

    monkeypatch.setattr(dispatch, "launch", headless)
    monkeypatch.setattr(dispatch, "herdr_usable", lambda: True)
    monkeypatch.setattr(rerun, "agent_alive", lambda d: False)
    return resumed


def _ddir(env, gate: dict) -> Path:
    return paths.run_dir(_run(env)["id"]) / "dispatches" / gate["reviewer_dispatch_id"]


def _brief_of(env, gate: dict) -> str:
    return (_ddir(env, gate) / "brief.md").read_text()


def _full_of(env, gate: dict) -> Path:
    return _ddir(env, gate) / gates.FULL_BRIEF_FILE


def _sha(gate: dict) -> str:
    return gate["input_key"].partition(":")[2]


def _assert_whole(env, gate: dict) -> None:
    """The review of `gate` got the lane's whole diff and nothing about a change."""
    brief = _brief_of(env, gate)
    assert WHOLE in brief and CHANGE not in brief and NOTICE not in brief and not _full_of(env, gate).exists(), brief
    assert SAID not in gate["summary"], gate["summary"]


def _repaired(env, *later, reviews=(OK,), fix=FIX, extra=()):
    """RECHECK on the composed lane, then the repair X1 runs and the lane is reviewed again."""
    _lane(env, [_reply(F1), *reviews], fix, *later, extra=extra)
    env.office("dispatch", "X1", check=0)
    return _lane_reviews(env)


def _set_gate(env, gate_id: str, **fields) -> None:
    con = env.con()
    con.execute(f"UPDATE gates SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), gate_id))
    con.commit()
    con.close()


# ------------------------------------------------------------------ the short brief

def test_the_resumed_reviewer_gets_the_change_since_the_commit_it_judged(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    first, second = _repaired(env)
    assert resumed == [(second["reviewer_dispatch_id"], first["reviewer_dispatch_id"])]
    old, new = _sha(first), _sha(second)
    assert old != new and second["verdict"] == "APPROVED"

    brief = _brief_of(env, second)
    lines = brief.splitlines()
    assert lines[0].startswith("ROLE independent convergence reviewer.")
    notice = next(line for line in lines if line.startswith(NOTICE))
    assert str(_full_of(env, second)) in notice and lines.index(notice) < lines.index("ROUND 2 of 3 substantive rounds")
    assert f"{CHANGE}{old} of this lane (gate {first['id']})" in brief and f"commit {new}" in brief
    assert f"DIFF (last reviewed {old} -> composed revision {new}):" in brief and WHOLE not in brief
    assert "a regression the repair causes anywhere in the lane counts" in brief
    assert "OPEN FINDINGS from the previous round" in brief and "the sum must commute" in brief
    assert f"REVIEWED_COMMIT {new} is the commit under review" in brief
    # The repair changed one line of calc.py; mul.py did not change, so it is only in the full brief.
    change = brief.split(f"-> composed revision {new}):")[1]
    assert "calc.py" in change and "mul.py" not in change and "return b + a" in change

    full = _full_of(env, second).read_text()
    assert WHOLE in full and CHANGE not in full and NOTICE not in full and "STARTUP CHECK" not in full
    assert f"REVIEWED_COMMIT {new} is the commit under review" in full and "mul.py" in full.split(WHOLE)[1]

    said = f"{SAID} {old}, after the full lane review at gate {first['id']}"
    assert second["summary"].startswith(said), second["summary"]
    assert any(said in e["summary"] for e in _events(env, "convergence.verdict"))
    assert said in env.office("inspect", "convergence")[1]
    con = env.con()
    try:
        reviews = next(s for s in convergence.receipt(con, _run(env))["scopes"] if s["id"] == "L-T1")["reviews"]
    finally:
        con.close()
    assert [(r.get("since"), r.get("full")) for r in reviews] == [(None, None), (old, first["id"])]
    assert SAID not in first["summary"]
    # Both briefs name the same checkout, the isolated one when the reviewer reads a snapshot.
    assert [x for x in lines if x.startswith("REVISION ")] == [x for x in full.splitlines() if x.startswith("REVISION ")]

    # A reviewer left for a person to start, or a review that was not independent, claims no change review.
    for sql in (f"UPDATE dispatches SET launcher='external' WHERE id='{second['reviewer_dispatch_id']}'",
                f"UPDATE dispatches SET launcher='sync' WHERE id='{second['reviewer_dispatch_id']}'",
                f"UPDATE gates SET independence='degraded' WHERE id='{second['id']}'"):
        _sql(env, sql)
        assert (said in env.office("inspect", "convergence")[1]) is ("launcher='sync'" in sql), sql


def test_a_later_round_reads_from_the_last_reviewed_commit_and_still_names_the_full_review(env, monkeypatch):
    _resumable(monkeypatch)
    again = {"write": {"calc.py": REPAIRED_ADD + "# again\n"}, "submit": True}
    _lane(env, [_reply(F1), _reply(F1), OK], FIX, again)
    env.office("dispatch", "X1", check=0)
    env.office("rerun", "X1", "--fresh", check=0)
    first, second, third = _lane_reviews(env)
    brief = _brief_of(env, third)
    assert f"{CHANGE}{_sha(second)} of this lane (gate {second['id']})" in brief, brief
    assert third["summary"].startswith(f"{SAID} {_sha(second)}, after the full lane review at gate {first['id']}")


def test_the_land_comment_says_the_last_round_read_only_the_change(env, monkeypatch):
    _resumable(monkeypatch)
    github(env, monkeypatch)
    first, second = _repaired(env)
    code, out = env.office(*MERGE)
    assert code == 0, out
    said = (f"The last review round (gate {second['id']}) {SAID} {_sha(first)}, after the full lane review at gate "
            f"{first['id']}.")
    comments = [c for pr in gh(env)["prs"] for c in pr["comments"]]
    (approval,) = [c for c in comments if c.startswith("REVIEW: APPROVED head ")]
    assert said in approval, approval


def test_a_repair_diff_past_the_brief_cap_is_cut_and_says_so(env, monkeypatch):
    """The moved-base difference review's 150-line and 8-path limits do not apply: only the brief's own cap does."""
    _resumable(monkeypatch)
    big = REPAIRED_ADD + "".join(f"# line {n:04}\n" for n in range(400))
    monkeypatch.setattr(gates, "MAX_DIFF_CHARS", 3000)
    first, second = _repaired(env, fix={"write": {"calc.py": big}, "submit": True})
    change = _brief_of(env, second).split(f"-> composed revision {_sha(second)}):")[1]
    assert "# line 0150" in change and "[diff truncated; inspect the checkout for the rest]" in change
    assert "# line 0399" not in change and second["summary"].startswith(SAID)


def test_a_wrong_reviewed_commit_is_asked_again_on_the_short_brief(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    wrong = {"reply": "REVIEWED_COMMIT deadbeefdeadbeef\nVERDICT: APPROVED\nNEXT proceed", "stamp": False}
    first, second = _repaired(env, reviews=(wrong, OK))
    assert [parent for _, parent in resumed] == [first["reviewer_dispatch_id"], resumed[0][0]]
    brief = _brief_of(env, second)
    assert "CORRECTION:" in brief and CHANGE in brief and second["summary"].startswith(SAID), brief
    assert "CORRECTION:" in _full_of(env, second).read_text()


def test_the_short_brief_of_a_sensitive_lane_keeps_the_security_instruction(env, monkeypatch):
    _resumable(monkeypatch)
    monkeypatch.setattr(convergence, "sensitive_lane", lambda *a: True)
    _, second = _repaired(env)
    brief = _brief_of(env, second)
    assert CHANGE in brief and "SECURITY: this lane changes a security-sensitive path" in brief, brief


# ------------------------------------------------------------------ a moved base

def test_a_difference_review_after_a_base_move_keeps_the_difference_brief(env, monkeypatch):
    """The S-rebase scope is shared, so it never gets the short brief. This guards that brief; the base comparison is
    proven by the moved case of test_only_a_repair_composed_on_the_reviewed_base_gets_the_change."""
    (env.repo / "calc.py").write_text(PADDING)
    env.git("add", "calc.py")
    env.git("commit", "-qm", "calc exists")
    _resumable(monkeypatch)
    bare = github(env, monkeypatch)
    work = [{"write": {"calc.py": PADDING + GOOD_ADD}, "submit": True}, *STACK[1:]]
    _lane(env, [_reply(F1), OK, OK], {"write": {"calc.py": PADDING + REPAIRED_ADD}, "submit": True}, executors=work)
    env.office("dispatch", "X1", check=0)
    _move_main(env, bare, {"calc.py": "# from main\n" + PADDING})
    env.office("land", "--rebase", check=0)
    (difference,) = _lane_reviews(env, "S-rebase")
    brief = _brief_of(env, difference)
    assert "DIFFERENCE REVIEW" in brief and "DIFFERENCE REVIEW" not in _brief_of(env, _lane_reviews(env)[-1])
    assert "A lane repair made commit" not in brief and "DIFF (last reviewed" not in brief, brief
    assert not _full_of(env, difference).exists() and SAID not in difference["summary"], difference["summary"]
    code, out = env.office(*MERGE)
    assert code == 0, out
    (approval,) = [c for pr in gh(env)["prs"] for c in pr["comments"] if c.startswith("REVIEW: APPROVED head ")]
    assert "of only the difference" in approval and f"(gate {difference['id']}) {SAID}" not in approval, approval

def _rewrite_reviews(env, change) -> None:
    """Apply `change` to what each lane review recorded."""
    con = env.con()
    landing = json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])
    for entry in landing["convergence"]["L-T1"]["reviews"].values():
        change(entry)
    con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
    con.commit()
    con.close()


@pytest.mark.parametrize("base", ["same", "moved", "unrecorded"])
def test_only_a_repair_composed_on_the_reviewed_base_gets_the_change(env, monkeypatch, base):
    """The default branch moves after the repair is accepted and before the lane composes it. The diff between the two
    commits would then hold the default branch's changes too."""
    resumed = _resumable(monkeypatch)
    bare = github(env, monkeypatch)
    _lane(env, [_reply(F1), OK], FIX)
    (first,) = _lane_reviews(env)
    with monkeypatch.context() as patch:
        patch.setenv("OFFICE_JOBS", "manual")
        env.office("dispatch", "X1", check=0)
        _run_jobs(env, patch, until=lambda: _task(env, "X1")["status"] == "accepted")
        assert len(_lane_reviews(env)) == 1, "the lane composed before the base could move"
        if base == "moved":
            _move_main(env, bare, {"NOTES.md": "unrelated\n"})
            # `land --rebase` diffs each task inside its own transaction. Reading them here first leaves the
            # transaction guard to what this change adds.
            con = env.con()
            for tid in (*MEMBERS, "X1"):
                convergence._changed(con, _run(env), _task(env, tid))
            con.close()
            env.office("land", "--rebase", check=0)
        elif base == "unrecorded":
            _rewrite_reviews(env, lambda entry: entry.pop("base"))  # none to compare
        _run_jobs(env, patch)
    second = _lane_reviews(env)[-1]
    assert second["id"] != first["id"] and second["verdict"] == "APPROVED", _status(env)
    assert resumed[-1] == (second["reviewer_dispatch_id"], first["reviewer_dispatch_id"])
    said = f"(gate {second['id']}) {SAID}"
    if base == "same":
        assert f"{CHANGE}{_sha(first)} of this lane (gate {first['id']})" in _brief_of(env, second)
    else:
        _assert_whole(env, second)
        assert SAID not in env.office("inspect", "convergence")[1]
    code, out = env.office(*MERGE)
    assert code == 0, out
    (approval,) = [c for pr in gh(env)["prs"] for c in pr["comments"] if c.startswith("REVIEW: APPROVED head ")]
    assert (said in approval) is (base == "same"), approval


@pytest.mark.parametrize("error", [UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), OSError("no git"),
                                   None], ids=["not-utf-8", "git-does-not-run", "git-fails"])
def test_a_change_diff_that_cannot_be_read_gets_the_whole_diff(env, monkeypatch, error):
    resumed = _resumable(monkeypatch)
    offer, raised = lane_delta.offer, []

    def unreadable(*args):
        def git(*a, **kw):
            raised.append(a)
            if error is None:
                return ""  # what `paths.git(check=False)` gives for a failed command
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(paths, "git", git)
            return offer(*args)

    monkeypatch.setattr(lane_delta, "offer", unreadable)
    _, second = _repaired(env)
    assert resumed and raised and second["verdict"] == "APPROVED"
    _assert_whole(env, second)


# ------------------------------------------------------------------ the whole diff instead

def test_a_session_that_cannot_be_resumed_gets_the_whole_diff(env):
    first, second = _repaired(env)  # no herdr here, so the real resume check refuses
    assert any("cannot be resumed" in e["summary"] for e in _events(env, "review.resume_fallback"))
    _assert_whole(env, second)


def test_a_reviewer_whose_agent_still_runs_gets_the_whole_diff(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    monkeypatch.setattr(rerun, "agent_alive", lambda d: True)
    first, second = _repaired(env)
    assert not resumed
    _assert_whole(env, second)


def _another_route(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    route, lost = candidates.route_role, set()

    def gone(con, config, run, role, **kw):
        if role == "code_reviewer":
            if exact := kw.get("exact"):
                lost.add(exact)
                return {"status": "no_qualifying_candidate"}
            kw["exclude"] = set(kw.get("exclude") or ()) | lost
        return route(con, config, run, role, **kw)

    monkeypatch.setattr(candidates, "route_role", gone)
    first, second = _repaired(env)
    assert not resumed and second["verdict"] == "APPROVED" and second["route"] != first["route"]
    _assert_whole(env, second)


def test_a_fresh_start_after_a_failed_pane_is_told_to_read_the_whole_lane_and_reported_as_full(env, monkeypatch):
    resumed = _resumable(monkeypatch, failed_pane=True)
    first, second = _repaired(env)
    assert resumed and gates.started_fresh(_run(env), second["reviewer_dispatch_id"])
    brief = _brief_of(env, second)
    assert CHANGE in brief and str(_full_of(env, second)) in brief and WHOLE in _full_of(env, second).read_text()
    assert second["verdict"] == "APPROVED" and SAID not in second["summary"], second["summary"]
    assert SAID not in env.office("inspect", "convergence")[1]


WRONG = {"reply": "REVIEWED_COMMIT deadbeefdeadbeef\nVERDICT: APPROVED\nNEXT proceed", "stamp": False}


def _correction_of_a_fresh_start(env, monkeypatch):
    resumed = _resumable(monkeypatch, failed_pane=True)
    first, second = _repaired(env, reviews=(WRONG, OK))
    assert len(resumed) == 2 and resumed[1][1] == resumed[0][0]
    _assert_whole(env, second)


def _pane_that_takes_no_resume(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    monkeypatch.setattr(adapters, "pane_hosts_supervisor", lambda adapter, kind: kind == "reviewer")
    first, second = _repaired(env)
    assert resumed
    _assert_whole(env, second)


def _pin_on_the_same_route(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    _lane(env, [_reply(F1), OK], FIX)
    (first,) = _lane_reviews(env)
    harness, _, model = first["route"].partition("/")
    monkeypatch.setattr(gates, "reviewer_pin",
                        lambda con, run, role, gate: {"as": f"{harness.split('@')[0]}/{model}"})
    env.office("dispatch", "X1", check=0)
    second = _lane_reviews(env)[-1]
    assert resumed and second["route"] == first["route"], (first["route"], second["route"], resumed)
    _assert_whole(env, second)


def _never_repaired(env, monkeypatch):
    """A lane-pinned run whose repository only merges by rebase repairs task by task."""
    resumed = _resumable(monkeypatch)
    github(env, monkeypatch, repo=REBASE_ONLY)
    _lane(env, [_reply(F1), OK], FIX)
    env.office("rerun", "T1", "--fresh", check=0)
    first, second = _lane_reviews(env)
    assert resumed and _sha(first) != _sha(second)
    _assert_whole(env, second)


def test_a_reply_that_is_never_ingested_claims_no_change_review(env, monkeypatch):
    _resumable(monkeypatch)
    first, second = _repaired(env, reviews=(WRONG,))
    assert second["review_status"] != "COMPLETED" and CHANGE in _brief_of(env, second)
    assert SAID not in second["summary"] and SAID not in env.office("inspect", "convergence")[1]


def _short_brief_write_fails(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    canary = gates.canary_brief

    def failing(ddir, brief):
        if CHANGE in brief:
            raise OSError("disk full")
        return canary(ddir, brief)

    monkeypatch.setattr(gates, "canary_brief", failing)
    first, second = _repaired(env)
    assert resumed and second["verdict"] == "APPROVED"
    _assert_whole(env, second)


@pytest.mark.parametrize("case", [_another_route, _correction_of_a_fresh_start, _pane_that_takes_no_resume,
                                  _pin_on_the_same_route, _never_repaired, _short_brief_write_fails],
                         ids=["other-route", "correction-of-a-fresh-start", "pane-takes-no-resume", "pinned", "never-repaired",
                              "short-brief-write-fails"])
def test_a_doubtful_resume_gets_the_whole_diff(env, monkeypatch, case):
    case(env, monkeypatch)


@pytest.mark.parametrize("fields", [{}, {"independence": "degraded"}, {"verdict": None},
                                    {"review_status": "UNAVAILABLE"}, {"status": "stale"}],
                         ids=["control", "not-independent", "no-verdict", "not-completed", "stale"])
def test_a_last_review_without_an_independent_verdict_gets_the_whole_diff(env, monkeypatch, fields):
    """A later review of the lane than the one whose session is resumed, so the reviewer choice alone would resume."""
    resumed = _resumable(monkeypatch)
    _lane(env, [_reply(F1), OK], FIX)
    (first,) = _lane_reviews(env)
    con = env.con()
    row = dict(con.execute("SELECT * FROM gates WHERE id=?", (first["id"],)).fetchone())
    row.update({"id": "Glater001", "created_at": "2099-01-01T00:00:00+00:00", "finished_at": None, **fields})
    con.execute(f"INSERT INTO gates({', '.join(row)}) VALUES({', '.join('?' * len(row))})", tuple(row.values()))
    landing = json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])
    reviews = landing["convergence"]["L-T1"]["reviews"]
    reviews["Glater001"] = dict(reviews[first["id"]])  # it judged the same contracts, so only `fields` differ
    con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
    con.commit()
    con.close()
    env.office("dispatch", "X1", check=0)
    (second,) = [g for g in _lane_reviews(env) if g["id"] not in (first["id"], "Glater001")]
    assert resumed and second["verdict"] == "APPROVED"
    if fields:
        _assert_whole(env, second)
    else:
        assert f"{CHANGE}{_sha(first)} of this lane (gate Glater001)" in _brief_of(env, second)


def _sql(env, sql: str) -> None:
    con = env.con()
    con.execute(sql)
    con.commit()
    con.close()


def _judged_older_requirements(env) -> None:
    """The first review recorded an older requirements version. A real bump stops the dispatch until the user
    approves it, so the record is rewritten instead."""
    _rewrite_reviews(env, lambda entry: entry.update(requirements=entry["requirements"] - 1))


@pytest.mark.parametrize("change", [
    lambda env: _sql(env, "UPDATE tasks SET contract_version=contract_version+1 WHERE id='T2'"),
    lambda env: _sql(env, "UPDATE tasks SET acceptance_version=acceptance_version+1 WHERE id='T2'"),
    _judged_older_requirements,
], ids=["contract", "acceptance", "requirements"])
def test_a_changed_version_since_the_reviewed_commit_gets_the_whole_diff(env, monkeypatch, change):
    resumed = _resumable(monkeypatch)
    _lane(env, [_reply(F1), OK], FIX)
    change(env)
    env.office("dispatch", "X1", check=0)
    first, second = _lane_reviews(env)
    assert resumed  # the same reviewer continues; only the brief is the whole one
    _assert_whole(env, second)


def test_an_added_member_gets_the_whole_diff(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    fourth = _task_block("T4", "neg.py", "import neg; assert neg.neg(1) == -1", "T3")
    _repaired(env, {"write": {"neg.py": "def neg(a):\n    return -a\n"}, "submit": True}, reviews=(OK, OK))
    env.write_plan(_plan("merge", fourth))
    env.office("amend", "plan", "--contract", "--", "add neg on top of the stack", check=0)
    env.office("dispatch", "T4", check=0)
    reviews = _lane_reviews(env)
    assert len(reviews) == 3 and len(resumed) == 2, (_status(env), resumed)
    _assert_whole(env, reviews[-1])


def test_a_removed_member_gets_the_whole_diff(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    github(env, monkeypatch)
    redo = {"write": {"calc.py": REPAIRED_ADD + "# kept\n"}, "submit": True}
    _repaired(env, redo, reviews=(OK, OK))
    draft = env.repo / ".office" / "plans" / _run(env)["id"].split("-", 1)[0][:8] / "PLAN.md"
    env.write_plan(draft.read_text().split("### T3:")[0])
    env.office("amend", "plan", "--contract", "--", "drop sub", check=0)
    env.office("rerun", "X1", "--fresh", check=0)
    reviews = _lane_reviews(env)
    assert len(reviews) == 3 and len(resumed) == 2, (_status(env), resumed)
    _assert_whole(env, reviews[-1])


def test_an_error_while_writing_the_short_brief_leaves_the_whole_one(env, monkeypatch):
    resumed = _resumable(monkeypatch)
    monkeypatch.setattr(gates, "FULL_BRIEF_FILE", "no-such-dir/brief-full.md")
    first, second = _repaired(env)
    assert resumed and second["verdict"] == "APPROVED"
    _assert_whole(env, second)


@pytest.mark.parametrize("change,kept", [
    ({}, True),
    ({"session_id": None}, False),
    ({"parent": "Dsomeoneelse"}, False),
], ids=["resumed", "no-session", "another-reviewer"])
def test_only_a_resume_that_continues_the_earlier_reviewer_counts(env, change, kept):
    _lane(env, [OK], FIX)
    (first,) = _lane_reviews(env)
    con = env.con()
    try:
        resume = {"parent": first["reviewer_dispatch_id"], "session_id": "s-1", **change}
        assert gates._continues(con, _run(env), resume, first["reviewer_dispatch_id"], "reviewer") is kept
    finally:
        con.close()


def test_every_lane_code_review_gate_records_what_it_judged(env):
    """A retry or a review-only run makes its gate outside the composition: the next review still builds on it."""
    _lane(env, [OK], FIX)
    (first,) = _lane_reviews(env)
    con = env.con()
    try:
        run = _run(env)
        scope = convergence.find_scope(con, run, "L-T1")
        with db.transaction(con, run["id"]):
            gid, _ = convergence._new_gate(con, run, scope, convergence._rev("L-T1", _sha(first)),
                                           "convergence_review", 1, 1)
    finally:
        con.close()
    reviews = _scope(env, "L-T1")["reviews"]
    assert reviews[gid] == reviews[first["id"]]


# ------------------------------------------------------------------ the visual review

def _visual_lane(env, monkeypatch, tmp_path, code, screens) -> list[str]:
    """The stack with T1 declaring a `visual:` block, its page capture faked. Returns the task of each capture."""
    _fake_capture(monkeypatch, tmp_path)
    capture, captured = visual.capture_all, []

    def recording(con, run, task, *a):
        captured.append(task["id"])
        return capture(con, run, task, *a)

    monkeypatch.setattr(visual, "capture_all", recording)
    env.trust()
    fix = {"write": {"calc.py": REPAIRED_ADD}, "submit": True}
    again = {"write": {"calc.py": REPAIRED_ADD + "# again\n"}, "submit": True}
    env.script(executor=[*STACK, fix, again], convergence_reviewer=list(code),
               visual_reviewer=[{"reply": "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | renders\n" + r}
                                for r in screens], probe=[{"reply": "auto"}])
    plan = _plan().replace("- calc.py works\nvisual: none",
                           "- calc.py works\nvisual:\n  url: http://localhost:3999/\n  viewports: desktop")
    start_inline(env, plan=plan, extra=("--set", "review.repair_mode=lane"))
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, *CLAUDE, check=0)
    return captured


# The wording makes the repair's own acceptance read as user-visible work.
SCREEN = finding("U1", owner="T1", where="page @ desktop", what="the add button shows the wrong sum on screen")


def test_a_visual_recheck_goes_to_the_same_repair_and_captures_the_members_again(env, monkeypatch, tmp_path):
    _resumable(monkeypatch)
    captured = _visual_lane(env, monkeypatch, tmp_path, [_reply(F1), OK, OK],
                            [APPROVED, recheck(SCREEN), APPROVED])
    assert captured == ["T1"] and _status(env)["tasks"]["X1"] == "planned"
    env.office("dispatch", "X1", *CLAUDE, check=0)  # the code RECHECK's repair; the visual review then rejects it
    assert captured == ["T1", "T1"] and _status(env)["tasks"]["X1"] == "changes_required", _status(env)
    assert any("wrong sum on screen" in a for a in _task(env, "X1")["accept"]), _task(env, "X1")["accept"]
    assert [t["id"] for t in _q(env, "SELECT id FROM tasks ORDER BY id")] == [*MEMBERS, "X1"]

    env.office("rerun", "X1", "--fresh", *CLAUDE, check=0)

    assert captured == ["T1", "T1", "T1"]  # only the member that declares a screen, on each new composition
    visuals = _gates(env, "visual")
    assert [g["scope"] for g in visuals] == ["L-T1"] * 3 and not any(g["task_id"] == "X1" for g in visuals)
    assert visuals[-1]["input_key"] == f"L-T1:{_scope(env, 'L-T1')['commit']}"
    assert _scope(env, "L-T1")["status"] == "approved", _status(env)
    # A visual gate between two code reviews is not the review the next one builds on.
    codes = _lane_reviews(env)
    assert f"{CHANGE}{_sha(codes[1])} of this lane (gate {codes[1]['id']})" in _brief_of(env, codes[2])


def test_code_and_visual_rechecks_give_one_repair_both_sets_of_findings(env, monkeypatch, tmp_path):
    screen = finding("U1", owner="T2", where="mul.py:1", what="the product label is clipped")
    _visual_lane(env, monkeypatch, tmp_path, [_reply(F1), OK], [recheck(screen), APPROVED])
    assert [t["id"] for t in _q(env, "SELECT id FROM tasks ORDER BY id")] == [*MEMBERS, "X1"]
    accept = _task(env, "X1")["accept"]
    assert any("the sum must commute" in a for a in accept) and any("the product label is clipped" in a for a in accept)
    env.office("dispatch", "X1", *CLAUDE, check=0)
    brief = (paths.run_dir(_run(env)["id"]) / "dispatches" / _task(env, "X1")["current_dispatch_id"]
             / "brief.md").read_text()
    assert "the sum must commute" in brief and "the product label is clipped" in brief
    assert _scope(env, "L-T1")["status"] == "approved", _status(env)


# ------------------------------------------------------------------ without the pin

@pytest.mark.parametrize("mode", [None, "task"], ids=["unpinned", "task"])
def test_a_run_without_the_lane_pin_writes_the_brief_it_is_given_and_nothing_else(env, monkeypatch, mode):
    """The launch is the one a caller that passes no short brief gets, resume included."""
    resumed = _resumable(monkeypatch)
    given: list[tuple[str, dict]] = []
    review = gates.run_reviewer

    def recording(con, run, gate, role, brief, **kw):
        given.append((brief, kw))
        return review(con, run, gate, role, brief, **kw)

    monkeypatch.setattr(gates, "run_reviewer", recording)
    env.trust()
    env.script(executor=[*STACK, FIX], convergence_reviewer=[_reply(F1), OK])
    pin = ("--set", f"review.repair_mode={mode}") if mode else ()
    start_inline(env, plan=_plan(), extra=pin)
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", *MEMBERS, check=0)
    env.office("rerun", "T1", "--fresh", check=0)
    reviews = _lane_reviews(env)
    assert len(reviews) == 2 and len(resumed) == 1
    assert len(given) == 2
    for (brief, kw), gate in zip(given, reviews):
        assert "resumed_brief" not in kw, kw
        ddir = _ddir(env, gate)
        nonce = json.loads((ddir / gates.CANARY_RECORD).read_text())["nonce"]
        head, check_line, _cannot_write, rest = _brief_of(env, gate).split("\n", 3)
        assert nonce in check_line
        # Byte for byte the caller's brief with the startup check added, on the snapshot's paths when one is read.
        assert f"{head}\n{rest}" in (brief, gates._retarget_text(brief, kw["cwd"], ddir / "snapshot"))
        _assert_whole(env, gate)
    assert "reviews" not in _scope(env, "L-T1")

def test_1804_pictures_the_repair_captured_reach_the_visual_reviewer(env, monkeypatch, tmp_path):
    """The visual finding asked for a picture; the repair took it, and the next round must show it to the reviewer."""
    from office import briefs
    wanted = finding("U1", owner="T2", where="mul.py:1", what="no picture shows the empty state")
    _visual_lane(env, monkeypatch, tmp_path, [OK], [recheck(wanted)])
    env.script(executor=[{"write": {"calc.py": REPAIRED_ADD, f"{briefs.ARTIFACTS_DIR}/empty-390.png": "PNG empty state",
                                    f"{briefs.ARTIFACTS_DIR}/run.log": "ok"}, "submit": True}],
               convergence_reviewer=[OK], probe=[{"reply": "auto"}],
               visual_reviewer=[{"reply": "EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | renders\n"
                                          "OBSERVATION X1-executor-empty-390.png | the empty state\n" + APPROVED}])
    env.office("dispatch", "X1", *CLAUDE, check=0)
    first, second = _gates(env, "visual")
    assert "executor-captured" not in _brief_of(env, first)
    brief, launch = _brief_of(env, second), json.loads((_ddir(env, second) / "launch.json").read_text())
    assert "X1 executor-captured" in brief and "X1-executor-empty-390.png" in brief, brief
    assert "the repair of T1, T2, T3: newer than their own pictures" in brief, brief
    (picture,) = [i for i in launch["images"] if i.endswith("X1-executor-empty-390.png")]
    assert Path(picture).read_text() == "PNG empty state" and str(Path(picture).parent) in launch["include_dirs"]
    assert "run.log" not in brief, "only images go to the vision reviewer"
    assert _scope(env, "L-T1")["status"] == "approved", _status(env)
