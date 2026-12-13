"""A fetched default branch, rather than a stale checkout, owns the task base (#734)."""
from pathlib import Path

from conftest import GOOD_ADD, PLAN_ONE, self_reviewed, task_row


def fetched_default(env):
    old = env.git("rev-parse", "HEAD").strip()
    remote = env.tmp / "upstream.git"
    env.git("clone", "--bare", str(env.repo), str(remote))
    env.git("remote", "add", "origin", str(remote))
    upstream = env.tmp / "upstream-writer"
    env.git("worktree", "add", "-qb", "upstream-writer", str(upstream), old)
    (upstream / ".env.example").write_text("UPSTREAM_ONLY=1\n")
    env.git("add", ".env.example", cwd=upstream)
    env.git("commit", "-qm", "already merged upstream", cwd=upstream)
    new = env.git("rev-parse", "HEAD", cwd=upstream).strip()
    env.git("push", "origin", "HEAD:main", cwd=upstream)
    env.git("fetch", "origin")
    env.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    env.git("checkout", "--detach", old)
    return old, new


def test_detached_stale_checkout_dispatches_from_fetched_default(env):
    old, new = fetched_default(env)
    env.trust()
    env.script(executor=[{}], convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("start", "fixture goal", "--gear", "XS", "--planner", "inline", check=0)
    run = dict(env.con().execute("SELECT * FROM runs").fetchone())
    assert run["base_sha"] == new
    assert env.git("rev-parse", "HEAD").strip() == old, "starting must not move the caller's checkout"
    env.write_plan(PLAN_ONE)
    env.office("submit", check=0)
    env.office("approve", "plan", "--quote", "implement this plan", check=0)
    env.office("dispatch", "T1", env={"OFFICE_WORKER_LAUNCHER": "external"}, check=0)
    task = task_row(env, "T1")
    dispatch = dict(env.con().execute("SELECT * FROM dispatches WHERE id=?",
                                     (task["current_dispatch_id"],)).fetchone())
    wt = Path(dispatch["worktree"])
    assert dispatch["base_commit"] == new
    assert (wt / ".env.example").read_text() == "UPSTREAM_ONLY=1\n"
    (wt / "calc.py").write_text(GOOD_ADD)
    self_reviewed(wt, "calc.py")
    worker = {"OFFICE_RUN_ID": run["id"], "OFFICE_DISPATCH_ID": dispatch["id"],
              "OFFICE_TASK_ID": "T1", "OFFICE_ROLE": "executor", "OFFICE_WORKER_LAUNCHER": "external"}
    env.office("submit", cwd=wt, env=worker, check=0)
    rev = env.con().execute("SELECT changed_json FROM revisions WHERE id=?",
                            (task_row(env, "T1")["current_revision_id"],)).fetchone()
    assert ".env.example" not in rev[0], "upstream content is outside the task's diff"


def test_explicit_stale_base_refuses_with_recovery_before_creating_run(env):
    old, new = fetched_default(env)
    code, out = env.office("start", "fixture goal", "--base", old, "--planner", "inline")
    assert code != 0 and "stale-run-base" in out, out
    assert "--base origin/main" in out
    assert new[:12] in out
    assert not env.con().execute("SELECT id FROM runs").fetchone()


def renamed_origin_default(env, monkeypatch, *, gh_default="main"):
    from test_task_prs import github

    remote = github(env, monkeypatch, repo={"nameWithOwner": "o/r", "defaultBranchRef": {"name": gh_default}})
    old = env.git("rev-parse", "HEAD").strip()
    env.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    writer = env.tmp / "release-writer"
    env.git("worktree", "add", "-qb", "release-writer", str(writer), old)
    (writer / "remote-default.txt").write_text("new remote default\n")
    env.git("add", "remote-default.txt", cwd=writer)
    env.git("commit", "-qm", "release branch is ahead of old main", cwd=writer)
    new = env.git("rev-parse", "HEAD", cwd=writer).strip()
    env.git("push", "origin", "HEAD:release", cwd=writer)
    env.git("--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/release")
    return old, new


def test_1353_start_and_pr_target_follow_remote_rename_not_cached_origin_head(env, monkeypatch):
    from office import prs, state

    old, new = renamed_origin_default(env, monkeypatch)
    env.office("start", "fixture goal", "--planner", "inline", check=0)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    assert run["base_sha"] == new
    assert env.git("symbolic-ref", "refs/remotes/origin/HEAD").strip() == "refs/remotes/origin/main"
    assert env.git("rev-parse", "HEAD").strip() == old

    # Even if later GitHub metadata now names another branch, this run's PR
    # target must stay aligned with the branch whose commit it already pinned.
    config = prs.settings(con, run)
    assert config["enabled"]
    assert config["base_branch"] == "release"
    assert prs.pr_base(con, state.get_run(con, run["id"]), {"id": "T1", "depends": []}) == "release"


def test_1353_unfetched_new_default_has_actionable_refusal_before_creating_run(env, monkeypatch):
    _, new = renamed_origin_default(env, monkeypatch)
    env.git("update-ref", "-d", "refs/remotes/origin/release")
    env.git("config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    code, out = env.office("start", "fixture goal", "--planner", "inline")
    assert code != 0 and "default-branch-unfetched" in out, out
    refspec = "refs/heads/release:refs/remotes/origin/release"
    assert f"git fetch origin {refspec}" in out
    assert not env.con().execute("SELECT id FROM runs").fetchone()

    env.git("fetch", "origin", refspec)
    env.office("start", "fixture goal", "--planner", "inline", check=0)
    assert env.con().execute("SELECT base_sha FROM runs").fetchone()[0] == new


def test_1353_offline_origin_warns_and_keeps_the_fetched_base(env):
    old, new = fetched_default(env)
    env.git("remote", "set-url", "origin", str(env.tmp / "nonexistent.git"))
    code, out = env.office("start", "fixture goal", "--planner", "inline")
    assert code == 0 and "could not confirm the remote default branch" in out, out
    assert env.con().execute("SELECT base_sha FROM runs").fetchone()[0] == new
    assert env.git("rev-parse", "HEAD").strip() == old


def test_1353_split_availability_keeps_the_exact_fallback_tracking_branch(env, monkeypatch):
    from office import prs, state

    old, _ = renamed_origin_default(env, monkeypatch, gh_default="release")
    env.git("remote", "set-url", "origin", str(env.tmp / "nonexistent.git"))
    code, out = env.office("start", "fixture goal", "--planner", "inline")
    assert code == 0, out
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    assert run["base_sha"] == old
    # Git transport failed but the independent hosting API can still answer.
    assert prs._detect(con, run)["base_branch"] == "release"
    config = prs.settings(con, run)
    assert config["enabled"]
    assert config["base_branch"] == "main"
    assert "cached origin/main" in out, out
    assert prs.pr_base(con, state.get_run(con, run["id"]), {"id": "T1", "depends": []}) == "main"


def test_1353_unreachable_origin_without_cached_branch_cannot_start_a_pr_run(env, monkeypatch):
    renamed_origin_default(env, monkeypatch, gh_default="release")
    env.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    env.git("update-ref", "-d", "refs/remotes/origin/main")
    env.git("update-ref", "-d", "refs/remotes/origin/release")
    env.git("remote", "set-url", "origin", str(env.tmp / "nonexistent.git"))

    code, out = env.office("start", "fixture goal", "--planner", "inline")
    assert code != 0 and "default-branch-unverified" in out, out
    assert "git fetch origin" in out and "--no-prs" in out
    assert not env.con().execute("SELECT id FROM runs").fetchone()

    env.office("start", "fixture goal", "--planner", "inline", "--no-prs", check=0)
