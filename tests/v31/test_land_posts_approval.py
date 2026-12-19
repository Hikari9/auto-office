"""Office posts REVIEW: APPROVED head <sha> on each landing PR before merging it, pinned to that head."""
import json
import subprocess

import pytest

from office import convergence, land, state
from office.result import Result
from office.state import Refused
from test_land import _plan, _run
from test_task_prs import gh


def _landing(con) -> dict:
    return json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0] or "{}")


def _set_scope(con, **fields) -> None:
    landing = _landing(con)
    landing["convergence"]["L-T1"].update(fields)
    con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
    con.commit()


def _run_row(con) -> dict:
    return state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])


def test_land_posts_approval_for_the_merged_head(env, monkeypatch):
    _run(env, monkeypatch, _plan("merge"))
    code, out = env.office("land", "--merge", "--quote", "merge accepted tasks")
    assert code == 0, out
    prs = gh(env)["prs"]
    assert [p["state"] for p in prs] == ["merged", "merged"]
    for pr in prs:
        approvals = [c for c in pr["comments"] if c.startswith("REVIEW: APPROVED head ")]
        assert len(approvals) == 1, pr["comments"]
        head = approvals[0].splitlines()[0].removeprefix("REVIEW: APPROVED head ")
        assert len(head) == 40 and head == pr.get("merged_head"), (head, pr)
        assert "convergence review" in approvals[0] and "no separate /review is needed" in approvals[0]


def _waive_visual(con) -> None:
    """The lane converged on a user waiver of its visual review, as run dcf323b5 did (#1615)."""
    run = _run_row(con)
    commit = run["landing"]["convergence"]["L-T1"]["commit"]
    con.execute("INSERT INTO authorizations(id, run_id, kind, target, requirements_version, envelope_json, "
                "authorized_by, quote, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("Zvis1615", run["id"], "waiver", f"L-T1:visual@{commit}", run["requirements_version"],
                 json.dumps({"actor": "user", "basis": "user"}), "user", "no visual reviewer today",
                 "2026-12-19T00:00:00Z"))
    con.commit()
    _set_scope(con, status="waived", basis="waived")


def test_visual_waived_with_approved_code_review_posts_and_merges(env, monkeypatch):
    _run(env, monkeypatch, _plan("merge"))
    _waive_visual(env.con())
    code, out = env.office("land", "--merge", "--quote", "merge accepted tasks")
    assert code == 0, out
    prs = gh(env)["prs"]
    assert [p["state"] for p in prs] == ["merged", "merged"]
    for pr in prs:
        approvals = [c for c in pr["comments"] if c.startswith("REVIEW: APPROVED head ")]
        assert len(approvals) == 1, pr["comments"]
        assert approvals[0].splitlines()[0] == "REVIEW: APPROVED head " + pr["merged_head"]
        assert "convergence review APPROVED" in approvals[0] or "convergence review PASS" in approvals[0], approvals[0]
        assert "Waived on this composition: L-T1:visual by user (waiver Zvis1615): `no visual reviewer today`" \
            in approvals[0], approvals[0]


def test_visual_waived_without_code_approval_refuses_before_any_merge(env, monkeypatch):
    _run(env, monkeypatch, _plan("merge"))
    con = env.con()
    _waive_visual(con)
    con.execute("UPDATE gates SET verdict='RECHECK' WHERE kind='convergence_review'")
    con.commit()
    code, out = env.office("land", "--merge", "--quote", "merge accepted tasks")
    assert code != 0 and "no-approving-review" in out and "not merging" in out, out
    for pr in gh(env)["prs"]:
        assert pr["state"] != "merged", pr
        assert not any(c.startswith("REVIEW: APPROVED") for c in pr["comments"]), pr["comments"]


def test_an_earlier_pass_never_stands_in_for_a_later_waived_recheck(env, monkeypatch):
    """Only the latest convergence review of the composition counts, so a waived RECHECK is not an approval."""
    _run(env, monkeypatch, _plan("merge"))
    con = env.con()
    assert land._approving_review(con, _run_row(con), "T1") is not None
    cols = [r[1] for r in con.execute("PRAGMA table_info(gates)").fetchall()]
    old = dict(con.execute("SELECT * FROM gates WHERE kind='convergence_review' AND scope='L-T1'").fetchone())
    new = {**old, "id": "Glater", "verdict": "RECHECK", "round": (old["round"] or 1) + 1,
           "created_at": "9999-01-01T00:00:00Z"}
    con.execute(f"INSERT INTO gates({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [new[c] for c in cols])
    con.commit()
    _set_scope(con, status="waived", basis="waived")
    assert land._approving_review(con, _run_row(con), "T1") is None
    assert land._waived_without_review(con, _run_row(con), "T1") == "L-T1"


def test_a_task_code_review_never_approves_a_convergence_lane(env, monkeypatch):
    _run(env, monkeypatch, _plan("merge"))
    con = env.con()
    _set_scope(con, status="waived", basis="waived")
    con.execute("UPDATE gates SET verdict='RECHECK' WHERE kind='convergence_review'")
    rev = con.execute("SELECT accepted_revision_id FROM tasks WHERE id='T1'").fetchone()[0]
    con.execute("INSERT INTO gates(id, run_id, subject, task_id, revision_id, kind, input_key, status, verdict, "
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("Gtask", _run_row(con)["id"], "task", "T1", rev, "code_review", f"code_review:{rev}", "done", "PASS",
                 "2026-01-01T00:00:00Z"))
    con.commit()
    assert land._approving_review(con, _run_row(con), "T1") is None
    assert land._waived_without_review(con, _run_row(con), "T1") == "L-T1"


def test_only_a_current_approval_of_the_tasks_own_scope_counts(env, monkeypatch):
    _run(env, monkeypatch, _plan("merge"))
    con = env.con()
    run = _run_row(con)
    assert land._approving_review(con, run, "T1")["scope"] == "L-T1"
    # Stale: the scope approved an older composition of its tasks' revisions.
    _set_scope(con, key="sha256:stale")
    assert land._approving_review(con, _run_row(con), "T1") is None
    # Unrelated: T1's own scope is approved and current, but the only passing review belongs to another
    # approved scope that does not contain T1. That review never stands in for T1's.
    landing = _landing(con)
    t1 = landing["convergence"]["L-T1"]
    t1["key"] = t1["approved"]["key"]
    landing["convergence"]["L-X"] = {**t1, "approved": {**t1["approved"], "tasks": ["T9"]}}
    con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
    gate = con.execute("SELECT id, input_key FROM gates WHERE kind='convergence_review'").fetchone()
    con.execute("UPDATE gates SET scope='L-X', input_key=? WHERE id=?", ("L-X:" + gate[1].split(":", 1)[1], gate[0]))
    con.commit()
    real = convergence.all_scopes
    monkeypatch.setattr(convergence, "all_scopes",
                        lambda c, r: real(c, r) + [{"id": "L-X", "tasks": ["T9"]}])
    assert convergence.scope_state(_run_row(con), "L-T1")["status"] == "approved"
    assert land._approving_review(con, _run_row(con), "T1") is None


def test_v31_code_review_counts_only_for_the_accepted_revision(env, monkeypatch):
    _run(env, monkeypatch, _plan("merge"))
    con = env.con()
    monkeypatch.setattr(convergence, "all_scopes", lambda c, r: [])  # a v3.1 run has no lanes
    run_id = _run_row(con)["id"]
    row = ("Gold", run_id, "task", "T1", "R0-older", "code_review", "code_review:R0-older", "done", "PASS",
           "2026-01-01T00:00:00Z")
    con.execute("INSERT INTO gates(id, run_id, subject, task_id, revision_id, kind, input_key, status, verdict, "
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)", row)
    con.commit()
    assert land._approving_review(con, _run_row(con), "T1") is None
    rev = con.execute("SELECT accepted_revision_id FROM tasks WHERE id='T1'").fetchone()[0]
    con.execute("UPDATE gates SET id='Gnew', revision_id=? WHERE id='Gold'", (rev,))
    con.commit()
    assert land._approving_review(con, _run_row(con), "T1")["id"] == "Gnew"


def test_an_older_approval_of_the_same_head_does_not_hide_the_waiver(monkeypatch):
    """An existing approval line for this head without the waiver is not a duplicate: the full comment is posted."""
    head = "a" * 40
    gate = {"id": "G1", "kind": "convergence_review", "verdict": "APPROVED", "round": 1, "revision_id": "L-T1@x",
            "waivers": [{"target": "L-T1:visual@c", "authorized_by": "user", "id": "Z1", "quote": "skip visual"}]}
    monkeypatch.setattr(land, "_approving_review", lambda con, run, task_id: gate)
    posted = []

    def fake_gh(*args):
        if args[:2] == ("pr", "view"):
            old = APPROVAL + head + "\n\noffice: an earlier approval with no waiver"
            return subprocess.CompletedProcess(args, 0, json.dumps({"comments": [{"body": old}]}), "")
        posted.append(args[args.index("--body") + 1])
        return subprocess.CompletedProcess(args, 0, "", "")

    run, res = {"id": "run-1234567", "repo_root": "."}, Result()
    land._post_approval(None, run, {"id": "T1"}, {"number": 7}, head, "main", res, gh=fake_gh)
    assert len(posted) == 1 and "Waived on this composition: L-T1:visual by user (waiver Z1)" in posted[0]

    def same_gh(*args):  # the identical comment already posted: nothing new
        if args[:2] == ("pr", "view"):
            return subprocess.CompletedProcess(args, 0, json.dumps({"comments": [{"body": posted[0]}]}), "")
        raise AssertionError("posted a duplicate")
    land._post_approval(None, run, {"id": "T1"}, {"number": 7}, head, "main", res, gh=same_gh)


APPROVAL = "REVIEW: APPROVED head "


def test_unreadable_head_refuses_without_merging(monkeypatch):
    calls = []

    def fake_gh(run, *args, timeout=120):
        calls.append(args[:2])
        return subprocess.CompletedProcess(args, 1, "", "HTTP 502")

    monkeypatch.setattr(land, "_gh", fake_gh)
    with pytest.raises(Refused, match="not merging unpinned"):
        land._merge_pinned(None, {"id": "r", "repo_root": "."}, {"id": "T1"}, {"number": 7}, "main", "merge", Result())
    assert ("pr", "merge") not in calls and ("pr", "comment") not in calls
