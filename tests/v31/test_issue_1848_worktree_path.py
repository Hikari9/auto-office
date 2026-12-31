"""#1848: `office worktree check|remove <path>` applies cleanup.py's rules to any linked worktree, never forcing."""
from __future__ import annotations

import filecmp
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from office import cleanup, dispatch, portable, worktree_path
from test_issue_1384_worktree_gc import _commit, _no_panes, _squash_onto_main

DAY = 86400.0


@pytest.fixture(autouse=True)
def _quiet_machine(env, monkeypatch):
    bare = env.tmp / "origin.git"
    env.git("init", "-q", "--bare", "-b", "main", str(bare))
    env.git("remote", "add", "origin", str(bare))
    env.git("push", "-q", "origin", "main")
    env.git("fetch", "-q", "origin")
    monkeypatch.chdir(env.tmp)  # never from inside a worktree under test
    _no_panes(monkeypatch)


def _later(monkeypatch, days: float = 8.0) -> None:
    """Every file made by the test is now `days` old."""
    monkeypatch.setattr(worktree_path, "_now", lambda: time.time() + days * DAY)


def _wt(env, name: str = "feature") -> Path:
    wt = env.tmp / "trees" / name
    env.git("worktree", "add", "-q", "-b", name, str(wt), "origin/main")
    return wt.resolve()


def _run(env, *args) -> tuple[int, dict]:
    code, body = env.ojson("worktree", *args, cwd=env.tmp)
    assert body["data"]["worktrees"], body
    return code, body["data"]["worktrees"][0]


def _check(env, wt: Path, *flags: str) -> dict:
    return _run(env, "check", str(wt), *flags)[1]


def _apply(env, wt: Path, *flags: str) -> dict:
    return _run(env, "remove", str(wt), "--apply", *flags)[1]


def _exclude(env, *patterns: str) -> None:
    with (env.repo / ".git" / "info" / "exclude").open("a") as fh:
        fh.write("".join(p + "\n" for p in patterns))


def _push(env, wt: Path, branch: str = "feature") -> None:
    env.git("-C", str(wt), "push", "-q", "origin", f"HEAD:refs/heads/{branch}")


def _why(facts: dict) -> str:
    return " | ".join(facts["reasons"])


def test_squash_merged_and_clean_goes(env, monkeypatch):
    wt = _wt(env)
    head = _commit(env, wt, "a.txt", "a\n", "first step")
    _squash_onto_main(env, wt, "Squashed (#7)")
    _later(monkeypatch)
    facts = _apply(env, wt, "--owner-finished")
    assert facts["removed"] and not wt.exists(), facts
    assert facts["merge_proof"] and facts["merge_proof"] != "reachable from the default branch", facts
    assert facts["commit"] == head and facts["unpushed_commits"] == [], facts
    assert env.git("rev-parse", facts["ref"]).strip() == head
    assert env.git("branch", "--list", "feature").strip(), "the branch is not deleted"


def test_clean_worktree_on_the_default_branch_saves_nothing(env, monkeypatch):
    wt = _wt(env)
    _later(monkeypatch)
    checked = _check(env, wt, "--owner-finished")
    assert checked["verdict"] == "remove" and checked["reasons"] == [], checked
    assert checked["repository"] == str(env.repo.resolve()) and checked["branch"] == "feature", checked
    assert checked["merge_proof"] == "reachable from the default branch" and checked["bytes"] > 0, checked
    preview = _run(env, "remove", str(wt), "--owner-finished")[1]
    assert preview == checked and wt.is_dir(), preview
    facts = _apply(env, wt, "--owner-finished")
    assert facts["removed"] and facts["saved"] == {} and not wt.exists(), facts
    assert not (env.state / "worktree-saves").exists()


def test_unmerged_pushed_work_goes_only_with_a_finished_owner(env, monkeypatch):
    wt = _wt(env)
    _commit(env, wt, "a.txt", "a\n", "pushed, unmerged")
    _push(env, wt)
    _later(monkeypatch, days=1)
    kept = _apply(env, wt)
    assert kept["verdict"] == "keep" and not kept["removed"] and wt.is_dir(), kept
    assert "owner not known to be finished" in _why(kept) and "not pushed" not in _why(kept), kept
    facts = _apply(env, wt, "--owner-finished")
    assert facts["removed"] and not wt.exists(), facts
    assert "a.txt" not in facts["dirty_files"] and Path(facts["saved"]["patch"]).is_file(), facts


def test_unpushed_work_waits_the_idle_days_even_with_a_finished_owner(env, monkeypatch):
    wt = _wt(env)
    head = _commit(env, wt, "a.txt", "a\n", "nobody has this")
    _later(monkeypatch, days=1)
    kept = _check(env, wt, "--owner-finished")
    assert kept["verdict"] == "keep" and "not pushed or merged" in _why(kept), kept
    assert kept["unpushed_commits"] == [head], kept
    assert _check(env, wt, "--owner-finished", "--idle-days", "0.5")["verdict"] == "save-then-remove"


def test_any_change_in_the_last_thirty_minutes_keeps(env):
    wt = _wt(env)
    facts = _check(env, wt, "--owner-finished")
    assert facts["verdict"] == "keep" and "changed in the last 30 minutes" in _why(facts), facts


def test_saved_commits_and_ignored_files_rebuild_the_same_tree(env, monkeypatch):
    _exclude(env, ".env", "node_modules/", "notes/")
    wt = _wt(env)
    _commit(env, wt, "work.txt", "one\n", "one")
    head = _commit(env, wt, "run.sh", "echo two\n", "two")
    (wt / ".env").write_text("SECRET=hunter2\n")
    (wt / ".env").chmod(0o644)
    (wt / "notes" / "deep").mkdir(parents=True)
    (wt / "notes" / "deep" / "n.md").write_text("note\n")
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "big.js").write_text("// rebuildable\n")
    if not portable.IS_WINDOWS:
        (wt / "notes" / "latest").symlink_to("deep/n.md")
    original = env.tmp / "original"
    shutil.copytree(wt, original, ignore=shutil.ignore_patterns(".git", "node_modules"), symlinks=True)
    _later(monkeypatch)
    code, out = env.office("worktree", "remove", str(wt), "--apply", cwd=env.tmp)
    assert code == 0 and not wt.exists() and "hunter2" not in out, out
    saves = env.state / "worktree-saves"
    [key] = list(saves.iterdir())
    [folder] = list(key.iterdir())
    assert head[:12] in key.name, key
    if not portable.IS_WINDOWS:
        for path in [saves, key, folder, *(p for p in folder.rglob("*") if not p.is_symlink())]:
            assert stat.S_IMODE(path.lstat().st_mode) == (0o700 if path.is_dir() else 0o600), path
    [patch] = folder.glob("commits-*.patch")
    [files] = folder.glob("*/files")
    rebuilt = env.tmp / "rebuilt"
    env.git("worktree", "add", "-q", "--detach", str(rebuilt), "origin/main")
    env.git("-C", str(rebuilt), "am", "-q", str(patch))
    shutil.copytree(files, rebuilt, dirs_exist_ok=True, symlinks=True)
    assert not (files / "node_modules").exists()

    def differences(compared: filecmp.dircmp) -> list:
        out = compared.left_only + [n for n in compared.right_only if n != ".git"] + compared.diff_files
        for sub in compared.subdirs.values():
            out += differences(sub)
        return out

    assert differences(filecmp.dircmp(original, rebuilt)) == []


def test_a_second_removal_of_the_same_path_and_commit_keeps_the_first_copy(env, monkeypatch):
    _exclude(env, ".env")
    wt = _wt(env)
    _later(monkeypatch)
    for text in ("first\n", "second\n"):
        if not wt.exists():
            env.git("worktree", "add", "-q", str(wt), "feature")
        (wt / ".env").write_text(text)
        assert _apply(env, wt, "--owner-finished")["removed"]
    copies = sorted(p.read_text() for p in (env.state / "worktree-saves").rglob("files/.env"))
    assert copies == ["first\n", "second\n"]


@pytest.mark.parametrize("change", ["edited", "untracked", "stamped", "staged"])
def test_edited_and_untracked_files_keep_and_are_named(env, monkeypatch, change):
    env.git("config", "status.showUntrackedFiles", "no")
    wt = _wt(env)
    name = "extra.txt" if change == "untracked" else "calc.py"
    (wt / name).write_text("local work\n")
    if change == "staged":
        env.git("-C", str(wt), "add", name)
    _later(monkeypatch, days=30)
    flags = ["--owner-finished"] + (["--stamped", "*.py"] if change == "stamped" else [])
    facts = _apply(env, wt, *flags)
    assert facts["verdict"] == "keep" and not facts["removed"] and (wt / name).read_text() == "local work\n", facts
    assert "Git refuses to remove it without --force" in _why(facts) and name in _why(facts), facts
    assert name in facts["untracked_files" if change == "untracked" else "dirty_files"], facts
    assert ("calc.py (stamped)" in _why(facts)) == (change == "stamped"), facts
    assert facts["saved"] == {} and not (env.state / "worktree-saves").exists(), "nothing is removed, so nothing saved"


def test_edits_git_is_told_not_to_see_keep(env, monkeypatch):
    wt = _wt(env)
    env.git("-C", str(wt), "update-index", "--assume-unchanged", "calc.py")
    (wt / "calc.py").write_text("hidden work\n")
    _later(monkeypatch)
    facts = _apply(env, wt, "--owner-finished")
    assert facts["verdict"] == "keep" and facts["dirty_files"] == ["calc.py"] and wt.is_dir(), facts


def test_git_refusal_at_the_removal_keeps_and_is_reported(env, monkeypatch):
    env.git("config", "status.showUntrackedFiles", "no")
    _exclude(env, ".env")
    wt = _wt(env)
    (wt / ".env").write_text("kept copy\n")
    _later(monkeypatch)
    real = worktree_path._git_remove
    calls, argvs = [], []
    real_run = subprocess.run

    def arrives_late(main, path):
        (path / "late.txt").write_text("written after the last check\n")
        calls.append(path)
        with monkeypatch.context() as patch:
            patch.setattr(worktree_path.subprocess, "run",
                          lambda argv, **kw: argvs.append(argv) or real_run(argv, **kw))
            return real(main, path)

    monkeypatch.setattr(worktree_path, "_git_remove", arrives_late)
    facts = _apply(env, wt, "--owner-finished")
    assert len(calls) == 1 and (wt / "late.txt").is_file(), facts
    assert facts["verdict"] == "keep" and not facts["removed"], facts
    assert "Git refused removal" in _why(facts) and "untracked" in _why(facts), facts
    assert (Path(facts["saved"]["files"]) / ".env").read_text() == "kept copy\n", facts
    [argv] = argvs
    assert argv[-3:] == ["worktree", "remove", str(wt)] and "--force" not in argv and "-f" not in argv, argv


@pytest.mark.parametrize("change", ["ignored", "commit"])
def test_a_change_between_the_save_and_the_recheck_keeps(env, monkeypatch, change):
    _exclude(env, ".env")
    wt = _wt(env)
    (wt / ".env").write_text("before\n")
    _later(monkeypatch)
    real = worktree_path._save

    def then_change(facts, held, saved):
        out = real(facts, held, saved)
        if change == "ignored":
            (wt / ".env").write_text("after the copy\n")
        else:
            env.git("-C", str(wt), "commit", "-q", "--allow-empty", "-m", "late")
        return out

    monkeypatch.setattr(worktree_path, "_save", then_change)
    facts = _apply(env, wt, "--owner-finished")
    assert facts["verdict"] == "keep" and not facts["removed"] and wt.is_dir(), facts
    assert "since" in _why(facts) and facts["saved"]["folder"], facts


@pytest.mark.parametrize("merged", [True, False])
def test_an_unreachable_remote_keeps(env, monkeypatch, merged):
    wt = _wt(env)
    if not merged:
        _commit(env, wt, "a.txt", "a\n", "only here")
    url = env.git("remote", "get-url", "origin").strip()
    env.git("remote", "set-url", "origin", url + "-gone")
    _later(monkeypatch)
    facts = _apply(env, wt, "--owner-finished")
    assert facts["verdict"] == "keep" and "remote origin could not be read" in _why(facts) and wt.is_dir(), facts
    assert facts["merge_proof"] is None, facts


def test_apply_fetches_before_it_judges_the_commits(env, monkeypatch):
    """The default branch moved on the remote alone: check cannot prove the merge, an applied removal fetches."""
    wt = _wt(env)
    _commit(env, wt, "a.txt", "a\n", "work")
    url = env.git("remote", "get-url", "origin").strip()
    other = env.tmp / "other"
    env.git("clone", "-q", url, str(other))
    env.git("-C", str(wt), "push", "-q", url, "HEAD:refs/heads/main")  # a URL push moves no tracking ref
    env.git("-C", str(other), "pull", "-q")
    env.git("-C", str(other), "commit", "-q", "--allow-empty", "-m", "later")
    env.git("-C", str(other), "push", "-q", "origin", "main")
    _later(monkeypatch)
    assert _check(env, wt, "--owner-finished")["merge_proof"] is None
    facts = _apply(env, wt, "--owner-finished")
    assert facts["merge_proof"] == "reachable from the default branch" and facts["removed"], facts


def _start_run(env) -> str:
    code, out = env.office("start", "still working", "--planner", "inline")
    assert code == 0, out
    return env.con().execute("SELECT id FROM runs").fetchone()[0]


@pytest.mark.parametrize("how", ["own folder", "recorded", "repository"])
def test_a_worktree_of_an_open_run_is_refused(env, monkeypatch, how):
    rid = _start_run(env)
    wt = _wt(env)
    con = env.con()
    if how == "own folder":
        moved = env.state / "worktrees" / rid[:8] / "T1"
        moved.parent.mkdir(parents=True, exist_ok=True)
        env.git("worktree", "move", str(wt), str(moved))
        wt = moved.resolve()
    elif how == "recorded":
        con.execute("INSERT INTO dispatches(id, run_id, worktree) VALUES('d1', ?, ?)", (rid, str(wt)))
    else:
        con.execute("UPDATE runs SET repo_root=? WHERE id=?", (str(wt), rid))
    con.commit()
    _later(monkeypatch)
    facts = _apply(env, wt, "--owner-finished")
    assert facts["verdict"] == "keep" and f"open Office run {rid[:8]}" in _why(facts) and wt.is_dir(), facts


def test_a_running_process_inside_keeps(env, monkeypatch):
    wt = _wt(env)
    (wt / "sub").mkdir()
    _later(monkeypatch)
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; print(flush=True); time.sleep(60)"],
                               cwd=wt / "sub", stdout=subprocess.PIPE)
    try:
        sleeper.stdout.readline()
        facts = _apply(env, wt, "--owner-finished")
        assert facts["verdict"] == "keep" and wt.is_dir(), facts
        assert "running process" in _why(facts) and str(sleeper.pid) in _why(facts), facts
    finally:
        sleeper.kill()
        sleeper.wait()
    assert _check(env, wt, "--owner-finished")["verdict"] == "remove"


@pytest.mark.parametrize("answer", ["pane inside", "panes unread", "processes unread"])
def test_panes_and_unreadable_lists_keep(env, monkeypatch, answer):
    wt = _wt(env)
    _later(monkeypatch)
    if answer == "pane inside":
        _no_panes(monkeypatch, {wt})
    elif answer == "panes unread":
        monkeypatch.setattr(cleanup, "_live_pane_cwds", lambda: None)
    else:
        monkeypatch.setattr(dispatch, "_cwd_holders", lambda *a, **k: None)
    facts = _apply(env, wt, "--owner-finished")
    expected = {"pane inside": "live Herdr pane cwd", "panes unread": "pane list unavailable",
                "processes unread": "process list could not be read"}[answer]
    assert facts["verdict"] == "keep" and expected in _why(facts) and wt.is_dir(), facts


def test_locked_main_nested_and_unlisted_paths_keep_and_one_does_not_stop_the_others(env, monkeypatch):
    locked, outer, good = _wt(env, "locked"), _wt(env, "outer"), _wt(env, "good")
    env.git("worktree", "lock", str(locked))
    env.git("worktree", "add", "-q", "--detach", str(outer / "inner"), "origin/main")
    sub = good.parent / "plain"
    sub.mkdir()
    (good.parent / "link").symlink_to(good, target_is_directory=True)
    (env.repo / "pkg").mkdir()
    _later(monkeypatch)
    paths = [locked, env.repo, outer, sub, env.repo / "pkg", good.parent / "link", env.tmp / "absent", good]
    code, body = env.ojson("worktree", "check", *map(str, paths), "--owner-finished", cwd=env.tmp)
    assert code == 0, body
    facts = body["data"]["worktrees"]
    assert [f["verdict"] for f in facts] == ["keep"] * 7 + ["remove"], facts
    for item, expected in zip(facts, ["locked", "main folder", "another worktree is inside",
                                      "not a listed linked worktree", "not a listed linked worktree",
                                      "not a listed linked worktree", "not a listed linked worktree"]):
        assert expected in _why(item), item


def test_an_initialized_submodule_inside_keeps(env, monkeypatch):
    wt = _wt(env)
    url = env.git("remote", "get-url", "origin").strip()
    env.git("-C", str(wt), "-c", "protocol.file.allow=always", "submodule", "add", "-q", url, "dep")
    env.git("-C", str(wt), "commit", "-qm", "add a submodule")
    _push(env, wt)
    _later(monkeypatch)
    facts = _check(env, wt, "--owner-finished")
    assert facts["verdict"] == "keep" and "initialized submodule is inside it: dep" in _why(facts), facts


def test_a_large_ignored_file_keeps_unless_it_is_rebuildable(env, monkeypatch):
    _exclude(env, "data.bin", "node_modules/")
    wt = _wt(env)
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "native.bin").write_bytes(b"x" * 2000)
    monkeypatch.setattr(worktree_path, "BIG_FILE_BYTES", 1000)
    _later(monkeypatch)
    assert _check(env, wt, "--owner-finished")["verdict"] == "remove"
    (wt / "data.bin").write_bytes(b"x" * 2000)
    facts = _apply(env, wt, "--owner-finished")
    assert facts["verdict"] == "keep" and "data.bin" in _why(facts) and wt.is_dir(), facts


def test_check_leaves_refs_database_and_disk_unchanged(env, monkeypatch):
    _start_run(env)
    _exclude(env, ".env")
    wt = _wt(env)
    _commit(env, wt, "a.txt", "a\n", "unpushed")
    (wt / ".env").write_text("x\n")
    (wt / "calc.py").touch()  # stat-dirty: a plain git diff would rewrite the index for this
    _later(monkeypatch)

    def state():
        files = {str(p): (p.lstat().st_mtime_ns, p.lstat().st_size)
                 for root in (env.repo, wt, env.state) for p in root.rglob("*")
                 if not p.name.endswith(("-wal", "-shm", ".lock"))}
        con = env.con()
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        rows = {t: [tuple(r) for r in con.execute(f"SELECT * FROM {t}")] for t in tables}
        return files, rows, env.git("for-each-ref")

    before = state()
    facts = _check(env, wt, "--owner-finished")
    assert facts["verdict"] == "save-then-remove" and facts["would_save"]["files"] == [".env"], facts
    after = state()
    assert after[0] == before[0]
    assert after[1:] == before[1:]


def test_a_save_that_fails_halfway_still_says_where_the_copies_are(env, monkeypatch):
    _exclude(env, ".env")
    wt = _wt(env)
    _commit(env, wt, "a.txt", "a\n", "unpushed")
    (wt / ".env").write_text("x\n")
    _later(monkeypatch)

    def full_disk(*_a, **_k):
        raise OSError("no space left on device")

    monkeypatch.setattr(worktree_path, "_archive", full_disk)
    facts = _apply(env, wt, "--owner-finished")
    assert facts["verdict"] == "keep" and not facts["removed"] and (wt / ".env").is_file(), facts
    assert "no space left" in _why(facts) and Path(facts["saved"]["patch"]).is_file(), facts


@pytest.mark.parametrize("days", ["-1", "nan"])
def test_idle_days_must_be_zero_or_more(env, days):
    code, out = env.office("worktree", "check", str(env.tmp), "--idle-days", days, cwd=env.tmp)
    assert code == 2 and "--idle-days" in out, out
