"""Office posts REVIEW: APPROVED head <sha> on each landing PR before merging it, pinned to that head."""
import json

from test_land import _plan, _run
from test_task_prs import gh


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
        assert "no separate /review is needed" in approvals[0]


def test_no_approval_comment_without_an_approving_review(env, monkeypatch):
    _run(env, monkeypatch, _plan("merge"))
    con = env.con()
    con.execute("UPDATE gates SET verdict='WAIVED' WHERE kind IN ('code_review','convergence_review')")
    con.commit()
    code, out = env.office("land", "--merge", "--quote", "merge accepted tasks")
    assert code == 0, out
    for pr in gh(env)["prs"]:
        assert not any(c.startswith("REVIEW: APPROVED") for c in pr["comments"]), pr["comments"]
    kinds = [r[0] for r in env.con().execute("SELECT kind FROM events WHERE kind='pr.no_approval_comment'")]
    assert len(kinds) == 2
