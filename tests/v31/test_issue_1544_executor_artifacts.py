"""Executor-captured evidence reaches the lane reviewers (#1544).

An executor that captures its own acceptance evidence (other roles, widths, before/after) leaves it untracked in
OFFICE_ARTIFACTS/. Submit copies it into the run's evidence, records it on the revision and consumes the directory;
office inspect evidence lists it; the lane's code reviewer is told where it is and may read it; the lane's visual
reviewer receives the images beside Office's own capture. Reviewers are scripted fake harnesses.
"""
from __future__ import annotations

import itertools
import os
import subprocess

from conftest import GOOD_ADD
from test_convergence_contract import APPROVED, PLAN_ONE, _fake_capture, _gates, _q, _start

from office import briefs, submit

_n = itertools.count()
PNG = "\x89PNG fake before capture as the admin role"


def _repo(env):
    wt = env.tmp / f"artwt{next(_n)}"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    (wt / briefs.ARTIFACTS_DIR).mkdir()
    return wt


def test_only_untracked_regular_files_are_read_within_the_caps(env, monkeypatch):
    wt = _repo(env)
    art = wt / briefs.ARTIFACTS_DIR
    (art / "admin").mkdir()
    (art / "admin" / "before.png").write_bytes(b"png-bytes")
    secret = env.tmp / "secret.txt"
    secret.write_text("TOKEN=abc")
    (art / "link.png").symlink_to(secret)
    os.link(secret, art / "hard.png")
    (art / "tracked.log").write_text("repo content")
    subprocess.run(["git", "-C", str(wt), "add", "--", f"{briefs.ARTIFACTS_DIR}/tracked.log"], check=True)
    monkeypatch.setattr(briefs, "ARTIFACTS_MAX_BYTES", 16)
    (art / "big.png").write_bytes(b"x" * 17)
    kept, skipped = submit._read_artifacts(wt)
    assert [(rel, data) for _, rel, data, _ in kept] == [(f"{briefs.ARTIFACTS_DIR}/admin/before.png", b"png-bytes")]
    text = " ".join(skipped)
    assert "link.png" in text and "hard.png" in text and "big.png" in text and "tracked.log" not in text
    assert all("TOKEN" not in data.decode() for _, _, data, _ in kept)


def test_the_file_count_is_capped(env, monkeypatch):
    wt = _repo(env)
    monkeypatch.setattr(briefs, "ARTIFACTS_MAX_FILES", 2)
    for i in range(3):
        (wt / briefs.ARTIFACTS_DIR / f"s{i}.png").write_bytes(b"x")
    kept, skipped = submit._read_artifacts(wt)
    assert len(kept) == 2 and skipped == [f"{briefs.ARTIFACTS_DIR}/s2.png (over 2 files)"]


def test_a_linked_artifacts_directory_is_not_followed(env):
    wt = env.tmp / f"artwt{next(_n)}"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    elsewhere = env.tmp / f"elsewhere{next(_n)}"
    elsewhere.mkdir()
    (elsewhere / "id_rsa").write_text("KEY")
    (wt / briefs.ARTIFACTS_DIR).symlink_to(elsewhere)
    kept, skipped = submit._read_artifacts(wt)
    assert kept == [] and "a link" in skipped[0]
    assert submit._artifact_leave_out(wt) == [briefs.ARTIFACTS_DIR]


def test_staged_committed_and_untracked_artifacts_never_enter_the_captured_tree(env):
    """Review F2: a file the executor staged or committed under the directory stays out of the revision too,
    including a committed one it has since deleted from the worktree."""
    wt = _repo(env)
    git = ["git", "-C", str(wt), "-c", "user.email=t@e.test", "-c", "user.name=t"]
    art = wt / briefs.ARTIFACTS_DIR
    (wt / "app.py").write_text("x = 1\n")
    (art / "committed.png").write_bytes(b"c")
    (art / "gone.png").write_bytes(b"g")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    (art / "gone.png").unlink()
    (art / "staged.png").write_bytes(b"s")
    subprocess.run([*git, "add", "--", f"{briefs.ARTIFACTS_DIR}/staged.png"], check=True)
    (art / "untracked.png").write_bytes(b"u")
    (wt / "app.py").write_text("x = 2\n")
    leave_out = submit._artifact_leave_out(wt)
    assert {f"{briefs.ARTIFACTS_DIR}/{n}" for n in ("committed.png", "gone.png", "staged.png", "untracked.png")} <= set(leave_out)
    tree, _ = submit.capture_tree(wt, env.tmp / f"scratch{next(_n)}", leave_out)
    names = subprocess.run(["git", "-C", str(wt), "ls-tree", "-r", "--name-only", tree], capture_output=True, text=True,
                           check=True).stdout.split()
    assert names == ["app.py"], names


def test_the_executor_skill_documents_the_artifacts_directory():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "skills" / "office-submit" / "SKILL.md").read_text(encoding="utf-8")
    assert f"`{briefs.ARTIFACTS_DIR}/`" in text and "code and visual reviewers" in text and "never commits it" in text


def test_executor_artifacts_reach_inspect_and_both_lane_reviewers(env, monkeypatch, tmp_path):
    _fake_capture(monkeypatch, tmp_path)
    exec_name = "T1-executor-admin--before.png"
    vis = ("EVIDENCE_STATUS: COMPARABLE\nOBSERVATION desktop-default.png | the page renders its content\n"
           f"OBSERVATION {exec_name} | the admin role's page before the change\n" + APPROVED)
    plan = PLAN_ONE.replace("visual: none", "visual:\n  url: http://localhost:3999/\n  viewports: desktop")
    _start(env, plan=plan,
           executor=[{"write": {"calc.py": GOOD_ADD, f"{briefs.ARTIFACTS_DIR}/admin/before.png": PNG,
                                f"{briefs.ARTIFACTS_DIR}/notes.log": "member role: 200 OK"}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}], visual_reviewer=[{"reply": vis}], probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)

    rows = _q(env, "SELECT * FROM evidence WHERE kind='executor_artifact' ORDER BY path")
    names = sorted(os.path.basename(r["path"]) for r in rows)
    assert names == [exec_name, "T1-executor-notes.log"], rows
    saved = next(r["path"] for r in rows if r["path"].endswith(exec_name))
    assert open(saved, encoding="utf-8").read() == PNG and all(r["sha256"] and r["revision_id"] for r in rows)

    # Consumed at submit and never part of the revision.
    wt = _q(env, "SELECT worktree FROM dispatches WHERE role='executor' ORDER BY rowid LIMIT 1")[0]["worktree"]
    assert not os.path.exists(os.path.join(wt, briefs.ARTIFACTS_DIR))
    commit = _q(env, "SELECT commit_sha FROM revisions WHERE task_id='T1' ORDER BY seq LIMIT 1")[0]["commit_sha"]
    tree = subprocess.run(["git", "-C", wt, "ls-tree", "-r", "--name-only", commit], capture_output=True, text=True,
                          check=True).stdout
    assert briefs.ARTIFACTS_DIR not in tree and "calc.py" in tree

    code, out = env.office("inspect", "evidence", "T1")
    assert code == 0 and exec_name in out and "executor_artifact" in out, out

    texts = [p.read_text(errors="replace") for p in env.state.rglob("*.md") if p.is_file()]
    assert any(f"ARTIFACTS evidence files you capture for acceptance" in t and f"go in {briefs.ARTIFACTS_DIR}/" in t
               for t in texts), "the executor brief names the directory"
    code_brief = [t for t in texts if t.startswith("ROLE independent convergence reviewer")]
    assert code_brief and all("EXECUTOR ARTIFACTS for T1" in t and saved in t for t in code_brief), code_brief
    visual_brief = [t for t in texts if t.startswith("ROLE independent visual reviewer")]
    assert visual_brief and all(f"T1 executor-captured (from {briefs.ARTIFACTS_DIR}/, producer evidence): {exec_name}" in t
                                for t in visual_brief), visual_brief
    assert "notes.log" not in visual_brief[0], "only images go to the vision reviewer"
    vis_gate = _gates(env, "visual")[0]
    assert vis_gate["verdict"] == "APPROVED", (vis_gate["review_status"], vis_gate["summary"])
