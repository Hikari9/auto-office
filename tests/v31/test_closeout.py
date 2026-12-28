"""`office close` as a /cleanup closeout: base sync, run worktree removal, docs warning, report line."""
from __future__ import annotations

from pathlib import Path

from conftest import GOOD_ADD, approved_run
from office import closeout
from test_land import _plan, _run
from test_task_prs import remote_head
from host_tools import write_launcher  # noqa: E402

DONE = "office close done — "


def _last(out: str) -> str:
    return out.rstrip().splitlines()[-1]


def _merged(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    env.office("land", check=0)
    return bare


def _office_worktrees(env) -> list[str]:
    listing = env.git("worktree", "list", "--porcelain")
    return [l for l in listing.splitlines() if l.startswith("worktree ") and "/worktrees/" in l]


def test_merged_close_syncs_checked_out_clean_base_and_removes_run_worktrees(env, monkeypatch):
    bare = _merged(env, monkeypatch)
    other = env.tmp / "mine"
    env.git("worktree", "add", "-q", "-b", "mine", str(other))
    assert _office_worktrees(env)
    # The integrated commit is detached; an identical remote tree alone does
    # not guarantee recovery of its unique local commit history.
    rid = env.con().execute("SELECT id FROM runs").fetchone()[0]
    env.git("-C", str(env.state / "worktrees" / rid[:8] / "_integration"),
            "push", "origin", f"HEAD:refs/heads/integration-proof-{rid[:8]}")
    code, out = env.office("close")
    assert code == 0, out
    assert env.git("rev-parse", "main").strip() == remote_head(bare, "main"), out
    assert "local main == origin/main" in out or "already at origin/main" in out, out
    assert "worktree(s) removed" in _last(out) and _last(out).startswith(DONE + "merged, main synced"), out
    assert not [w for w in _office_worktrees(env) if "/mine" not in w], out
    assert other.is_dir() and env.git("branch", "--list", "mine").strip(), "a worktree Office did not create is kept"
    assert not env.git("branch", "--list", "office/*/T*").strip(), out  # merged task branches: git branch -d
    # #1384: merged branches go by squash-aware proof, including the composed
    # convergence branch whose merge into main changes nothing.
    assert "kept branch(es)" not in out and not env.git("branch", "--list", "office/*").strip(), out


def test_base_not_checked_out_is_fast_forwarded_by_ref(env, monkeypatch):
    bare = _merged(env, monkeypatch)
    before = env.git("rev-parse", "main").strip()
    env.git("checkout", "-q", "-b", "side", before)
    code, out = env.office("close")
    assert code == 0, out
    assert env.git("rev-parse", "main").strip() == remote_head(bare, "main") != before, out
    assert "fast-forwarded" in out and "local main == origin/main" in out, out


def test_dirty_checked_out_base_is_left_alone_and_the_user_asked(env, monkeypatch):
    bare = _merged(env, monkeypatch)
    before = env.git("rev-parse", "main").strip()
    assert before != remote_head(bare, "main")
    (env.repo / "README.md").write_text("local edit\n")
    code, out = env.office("close")
    assert code == 0, out
    assert env.git("rev-parse", "main").strip() == before
    assert (env.repo / "README.md").read_text() == "local edit\n"
    assert "base sync skipped" in out and "ask the user (native question tool) whether to fast-forward main" in out, out
    assert _last(out).startswith(DONE) and "main sync skipped" in _last(out), out


def test_docs_warning_when_code_changes_without_the_kept_docs(env, monkeypatch):
    _merged(env, monkeypatch)
    code, out = env.office("close")
    assert code == 0 and "warning: the diff changes code but none of README.md" in out, out


def test_docs_warning_is_quiet_when_a_kept_doc_changed(env):
    from office import closeout
    base = env.git("rev-parse", "HEAD").strip()
    (env.repo / "calc.py").write_text(GOOD_ADD)
    env.git("commit", "-qam", "code")
    assert closeout.docs_warning(env.repo, base, env.git("rev-parse", "HEAD").strip())
    (env.repo / "README.md").write_text("documented\n")
    env.git("commit", "-qam", "docs")
    assert closeout.docs_warning(env.repo, base, env.git("rev-parse", "HEAD").strip()) is None


def test_handoff_keeps_worktrees_and_reports(env):
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)
    assert _office_worktrees(env)
    code, out = env.office("close", "--handoff", "https://example.test/pr/1")
    assert code == 0 and "handed off" in out, out
    # #1393: a handoff close removes the run's worktrees too, saving unmerged work first.
    assert _last(out).startswith(DONE + "handed off https://example.test/pr/1, "), out
    assert "worktree(s) removed" in _last(out) and _office_worktrees(env) == [], out
    code, out = env.office("close", "--handoff", "https://example.test/pr/1")
    assert code != 0 and _last(out).startswith(DONE + "stopped early (no-active-run)"), out


def test_refused_close_still_ends_with_the_report_line(env):
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)
    code, out = env.office("close")
    assert code == 4 and "landing not recorded" in out, out
    assert _last(out) == DONE + "stopped early (close-blocked); nothing closed or cleaned up", out
    assert Path(env.repo).is_dir()


def test_handoff_leaves_a_pr_office_did_not_open_in_draft(monkeypatch):
    """#731: `gh pr ready` runs only for a PR number Office recorded on a task."""
    import subprocess
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(closeout.subprocess, "run", fake_run)
    external = closeout.mark_ready("/repo", "https://github.com/o/r/pull/7", {"3"})
    assert calls == [] and "not opened by Office" in external, (calls, external)
    owned = closeout.mark_ready("/repo", "https://github.com/o/r/pull/3", {"3"})
    assert calls == [["gh", "pr", "ready", "https://github.com/o/r/pull/3"]] and "marked ready" in owned, (calls, owned)
    assert closeout.mark_ready("/repo", "#3", {"3"}) and len(calls) == 2


def _blocked_integration(env):
    """T1 accepted and converged, then integration blocked (rebase-conflict) with one amendment delta unapplied."""
    import json
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)
    con = env.con()
    run_id, landing = con.execute("SELECT id, landing_json FROM runs").fetchone()
    landing = json.loads(landing or "{}")
    integ = landing.get("integration") or {}
    assert integ.get("key"), landing
    landing["integration"] = {**integ, "status": "blocked", "detail": "rebase-conflict on calc.py"}
    con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
    con.execute("INSERT INTO deliveries(id, run_id, amendment_id, task_id, target_version, status, content, created_at) "
                "VALUES('dl1', ?, 'A9', 'T1', 2, 'queued', 'merge main', '2026-01-01')", (run_id,))
    con.commit()


def test_close_names_the_unapplied_amendment_and_offers_the_hand_composed_handoff(env):
    """#729: the refusal names the amendment, and next: names the handoff close the recovery leads to."""
    _blocked_integration(env)
    code, out = env.office("close")
    assert code == 4 and "A9 (T1)" in out and "integration blocked" in out, out
    assert "office close --handoff <pr-url>" in out, out


def test_handoff_closes_a_run_whose_integration_was_composed_by_hand(env):
    import json
    _blocked_integration(env)
    code, out = env.office("close", "--handoff", "https://github.com/o/r/pull/9")
    assert code == 0 and "integration composed by hand: https://github.com/o/r/pull/9" in out, out
    run = env.con().execute("SELECT phase, landing_json FROM runs").fetchone()
    by_hand = json.loads(run["landing_json"])["integration_composed_by_hand"]
    assert run["phase"] == "closed" and by_hand["handoff"] == "https://github.com/o/r/pull/9", by_hand
    assert any(b.startswith("integration blocked") for b in by_hand["settled"]), by_hand


def test_a_handoff_that_is_not_a_pull_request_cannot_stand_in_for_the_integration(env):
    _blocked_integration(env)
    code, out = env.office("close", "--handoff", "my-branch")
    assert code == 4 and "integration blocked" in out and "--handoff <pr-url>" in out, out


def test_handoff_close_keeps_convergence_and_integration_in_stored_landing(env):
    """#1227: close --handoff merged into runs.landing instead of replacing it."""
    import json
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)

    def stored():
        raw = env.con().execute("SELECT landing_json FROM runs").fetchone()[0]
        return json.loads(raw or "{}")

    before = stored()
    assert before.get("convergence") and before.get("integration"), before
    code, out = env.office("close", "--handoff", "https://example.test/pr/1")
    assert code == 0 and "handed off" in out, out
    after = stored()
    assert after["handoff"] == "https://example.test/pr/1"
    assert after["convergence"] == before["convergence"]
    assert after["integration"] == before["integration"]
    code, out = env.office("land")
    assert "nothing verified to land" not in out, out


def test_landed_externally_close_keeps_convergence_and_integration_in_stored_landing(env):
    """#1227: close --landed-externally merged into runs.landing instead of replacing it."""
    import json
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)

    def stored():
        raw = env.con().execute("SELECT landing_json FROM runs").fetchone()[0]
        return json.loads(raw or "{}")

    before = stored()
    assert before.get("convergence") and before.get("integration"), before
    accepted = env.con().execute("SELECT r.commit_sha FROM tasks t JOIN revisions r ON r.id=t.accepted_revision_id"
                                 ).fetchone()[0]
    env.git("merge", "--no-ff", "-qm", "external PR", accepted)
    merged = env.git("rev-parse", "HEAD").strip()
    pr = {"state": "MERGED", "url": "https://github.com/o/r/pull/7", "number": 7, "mergeCommit": {"oid": merged}}
    write_launcher((env.bin / "gh"), f"#!/bin/sh\necho '{json.dumps(pr)}'\n")
    code, out = env.office("close", "--landed-externally", "https://github.com/o/r/pull/7")
    assert code == 0 and "landed externally" in out, out
    after = stored()
    assert after["convergence"] == before["convergence"]
    assert after["integration"] == before["integration"]


# #1333: office close after office land --merge on a handed-off run closes as landed, not as a handoff.
HANDOFF_PR = "https://example.test/pr/1"


def _handed_off(env):
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)
    code, out = env.office("close", "--handoff", HANDOFF_PR)
    assert code == 0 and "handed off" in out, out
    con = env.con()
    return con, con.execute("SELECT id FROM runs").fetchone()[0]


def _record_merge(con, rid, commit):
    """What office land --merge records (land._record) once the task PRs merged."""
    import json
    landing = json.loads(con.execute("SELECT landing_json FROM runs WHERE id=?", (rid,)).fetchone()[0] or "{}")
    landing["merged"] = {"commit": commit, "integration_commit": commit}
    con.execute("UPDATE runs SET landing_json=? WHERE id=?", (json.dumps(landing), rid))
    con.commit()


def _no_mark_ready(monkeypatch):
    ready = []
    monkeypatch.setattr(closeout, "mark_ready", lambda *a, **k: ready.append(a))
    return ready


def test_close_after_land_merge_on_a_handed_off_run_takes_the_merged_path(env, monkeypatch):
    from office import integration, lifecycle, state
    con, rid = _handed_off(env)
    commit = integration.final_commit(con, state.get_run(con, rid))
    _record_merge(con, rid, commit)
    ready = _no_mark_ready(monkeypatch)
    res = lifecycle.close(con, state.get_run(con, rid))
    out = "\n".join(res.lines)
    assert ready == [], out
    assert "handed off" not in out and "landed after the handoff: task PRs merged" in out, out
    assert res.final.startswith(DONE + "merged, ") and "worktree(s) removed" in res.final, res.final
    # The real finish ran (this fixture has no origin); the handoff close already removed the worktrees.
    assert "base sync skipped: no origin remote" in out, out
    stored = state.get_run(con, rid)["landing"]
    assert stored["handoff"] is None and stored["status"] == "landed", stored
    assert stored["detail"].startswith("task PRs merged") and stored["merged"]["commit"] == commit
    res = lifecycle.close(con, state.get_run(con, rid))  # a second replay stays on the landed path
    assert ready == [] and res.final.startswith(DONE + "merged, "), res.final


def test_unmerged_handoff_replay_still_hands_off(env, monkeypatch):
    from office import lifecycle, state
    con, rid = _handed_off(env)
    ready = _no_mark_ready(monkeypatch)
    res = lifecycle.close(con, state.get_run(con, rid))
    assert len(ready) == 1 and ready[0][1] == HANDOFF_PR, res.lines
    assert res.final == DONE + f"handed off {HANDOFF_PR}, 0 worktree(s) removed", res.final
    assert _office_worktrees(env) == []


def test_merge_record_for_another_integration_keeps_the_handoff(env, monkeypatch):
    """A merge recorded for another integration tree does not prove this run landed."""
    from office import lifecycle, state
    con, rid = _handed_off(env)
    _record_merge(con, rid, state.get_run(con, rid)["base_sha"])
    ready = _no_mark_ready(monkeypatch)
    res = lifecycle.close(con, state.get_run(con, rid))
    out = "\n".join(res.lines)
    assert len(ready) == 1 and "landed after the handoff" not in out, out
    assert res.final == DONE + f"handed off {HANDOFF_PR}, 0 worktree(s) removed", res.final
    stored = state.get_run(con, rid)["landing"]
    assert stored["handoff"] == HANDOFF_PR and stored.get("status") != "landed", stored
    assert _office_worktrees(env) == []


def test_1709_an_amendment_queued_for_a_removed_task_does_not_block_the_close(env):
    from conftest import PLAN_ONE, task_row
    from office import gates, state
    from test_issue_1085_amend_after_revoke import AMEND, EXTERNAL, _convergence_both_unaccepted
    _convergence_both_unaccepted(env)
    env.office("revoke", "T2", env=EXTERNAL, check=0)
    env.office(*AMEND, env=EXTERNAL, check=0)

    def unapplied():
        con = env.con()
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        return [b for b in gates.close_blockers(con, run) if "not applied" in b]

    assert any("(T2)" in b for b in unapplied()), "a task still in the plan keeps blocking"
    env.write_plan(PLAN_ONE)
    env.office("amend", "plan", "--contract", "--", "T2 is not needed", env=EXTERNAL, check=0)
    assert task_row(env, "T2")["status"] == "cancelled"
    assert env.con().execute("SELECT status FROM deliveries WHERE task_id='T2'").fetchone()[0] == "queued"
    left = unapplied()
    assert not any("(T2)" in b for b in left), left
    assert any("(T1)" in b for b in left), "T1 has not applied it: that still blocks"
