"""#1393: finished runs' worktrees are saved then removed; daily sweep, size cap, update prompt."""
from __future__ import annotations

import plistlib
from datetime import datetime, timedelta, timezone

from office import cleanup, db, state
from office.result import Result
from test_issue_1384_worktree_gc import _closed, _commit, _leftover, _no_panes


def _exclude(env, *patterns: str) -> None:
    common = env.git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    with open(f"{common}/info/exclude", "a") as fh:
        fh.write("".join(p + "\n" for p in patterns))


def _age(env, rid: str, days: float) -> None:
    con = env.con()
    when = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    con.execute("UPDATE runs SET terminal_at=? WHERE id=?", (when, rid))
    con.commit()


def test_unproven_worktree_is_saved_whole_then_removed_without_its_caches(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    _exclude(env, "node_modules/", ".env")
    wt = _leftover(env, rid, "T1")
    head = _commit(env, wt, "work.txt", "committed work\n", "T1: unmerged work")
    tracked = wt / "work.txt"
    tracked.write_text("committed work\nplus an edit\n")
    (wt / "notes.txt").write_text("untracked notes\n")
    (wt / ".env").write_text("SECRET=1\n")
    (wt / "node_modules" / "pkg").mkdir(parents=True)
    (wt / "node_modules" / "pkg" / "index.js").write_text("// regenerable\n")
    # A deploy checkout keeps every ignored file: its build output is rollback output.
    deploy = env.state / "runs" / rid / "checkouts" / "deploy-x"
    deploy.parent.mkdir(parents=True, exist_ok=True)
    env.git("worktree", "add", "-q", "--detach", str(deploy), "origin/main")
    (deploy / "node_modules").mkdir()
    (deploy / "node_modules" / "built.js").write_text("// rollback output\n")
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    patches = env.state / "worktree-patches" / rid[:8]
    assert "T1: unmerged work" in (patches / f"T1-{head[:12]}.patch").read_text()
    wip = list(patches.glob(f"T1-{head[:12]}.wip-*.diff"))
    assert wip and "plus an edit" in wip[0].read_text()
    def files(root):
        return [p.relative_to(a / "files").as_posix()
                for a in root.iterdir() if (a / "files").is_dir()
                for p in (a / "files").rglob("*") if p.is_file()]
    archived = files(patches / "untracked")  # beside the run's patches
    assert "notes.txt" in archived and ".env" in archived, archived
    assert "node_modules/pkg/index.js" not in archived, archived
    rollback = files(env.state / "deploy-artifacts" / rid)
    assert "node_modules/built.js" in rollback and not deploy.exists(), rollback
    ref = env.git("rev-parse", f"refs/office-saved/{rid[:8]}/T1-{head[:12]}").strip()
    assert ref == head, "the saved HEAD stays reachable after removal"


def test_unproven_worktree_under_a_live_pane_is_still_kept(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    wt = _leftover(env, rid, "T2")
    _commit(env, wt, "w.txt", "w\n", "T2: unmerged")
    _no_panes(monkeypatch, {wt})
    code, out = env.office("gc")
    assert code == 0 and wt.is_dir() and "live Herdr pane cwd" in out, out


def test_close_sweeps_its_own_run_in_any_end_state(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T3")
    _commit(env, wt, "w.txt", "w\n", "T3: left behind")
    con = env.con()
    run = state.get_run(con, rid)
    assert run["phase"] == "closed"
    lines = cleanup.auto_gc(con, run)
    assert not wt.exists(), lines
    assert any(line.startswith("closed run cleanup: removed 1") for line in lines), lines


def _clone_runs(env, rid: str, n: int) -> list[str]:
    con = env.con()
    cols = sorted(db.column_names(con, "runs"))
    ids = []
    for i in range(n):
        new = f"{i:08d}" + rid[8:]
        values = dict(zip(cols, con.execute(f"SELECT {','.join(cols)} FROM runs WHERE id=?", (rid,)).fetchone()))
        values.update(id=new, terminal_at=(datetime.now(timezone.utc) - timedelta(days=10 - i)).isoformat())
        con.execute(f"INSERT INTO runs({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                    [values[c] for c in cols])
        ids.append(new)
    con.commit()
    return ids


def test_cap_removes_oldest_runs_first_and_stops_under_the_cap(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _age(env, rid, 1)
    ids = _clone_runs(env, rid, 4)  # 10, 9, 8, 7 days old: older than rid
    visited = []

    def fake_one(con, run, out, **_kw):
        visited.append(run["id"])
        out["bytes"] += int(10e9)

    monkeypatch.setattr(cleanup, "_gc_one", fake_one)
    monkeypatch.setattr(cleanup, "_size", lambda _p: int(75e9))
    out = {"removed": [], "would_remove": [], "kept": [], "bytes": 0, "runs": 0}
    cleanup._cap(env.con(), out, max_bytes=int(50e9), dry_run=False, skip_run=None, fetched=set(), tips_cache={})
    assert visited == ids[:3], visited  # 75 -> 65 -> 55 -> 45 GB: the three oldest, then stop
    assert out["cap"] == {"max_bytes": int(50e9), "before": int(75e9), "after": int(45e9)}


def test_cap_does_nothing_under_the_cap(env, monkeypatch):
    _closed(env, monkeypatch)
    monkeypatch.setattr(cleanup, "_gc_one", lambda *a, **k: (_ for _ in ()).throw(AssertionError("swept")))
    monkeypatch.setattr(cleanup, "_size", lambda _p: int(10e9))
    out = {"removed": [], "would_remove": [], "kept": [], "bytes": 0, "runs": 0}
    cleanup._cap(env.con(), out, max_bytes=int(50e9), dry_run=False, skip_run=None, fetched=set(), tips_cache={})
    assert out["cap"]["after"] == out["cap"]["before"] == int(10e9)


def test_origin_is_read_once_per_repository_per_pass(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    calls = []
    monkeypatch.setattr(cleanup, "_remote_tips", lambda repo, refresh=False: calls.append(repo) or ["abc"])
    run = state.get_run(env.con(), rid)
    cache: dict = {}
    assert cleanup._cached_tips(run, cache, refresh=True) == ["abc"]
    assert cleanup._cached_tips(dict(run, id="x" * 32), cache, refresh=True) == ["abc"]
    assert len(calls) == 1


def _fake_launchctl(tmp_path, monkeypatch):
    marker, log = tmp_path / "loaded", tmp_path / "launchctl.log"
    exe = tmp_path / "launchctl"
    exe.write_text(f"""#!/bin/sh
echo "$@" >> {log.as_posix()}
case "$1" in
  print) test -f {marker.as_posix()} ;;
  bootstrap) touch {marker.as_posix()} ;;
  bootout) rm -f {marker.as_posix()} ;;
esac
""")
    exe.chmod(0o755)
    monkeypatch.setenv("OFFICE_LAUNCHCTL", str(exe))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return log


def test_daily_schedule_install_remove_and_status_are_idempotent(env, tmp_path, monkeypatch):
    from office import gc_schedule
    log = _fake_launchctl(tmp_path, monkeypatch)
    first = gc_schedule.ensure()
    assert "installed" in first, first
    plist = plistlib.loads(gc_schedule.plist_path().read_bytes())
    assert plist["StartCalendarInterval"] == {"Hour": 3, "Minute": 30} and plist["Label"] == "com.auto-office.gc"
    assert plist["ProgramArguments"][1:] == ["gc", "--older-than", "2", "--max-gb", "50"]
    assert "already current" in gc_schedule.ensure()
    assert log.read_text().count("bootstrap") == 1
    assert "loaded" in gc_schedule.status() and "current" in gc_schedule.status()
    assert "removed" in gc_schedule.remove()
    assert not gc_schedule.plist_path().exists() and "bootout" in log.read_text()
    assert gc_schedule.remove() == "daily worktree sweep: not installed"
    assert "not installed" in gc_schedule.status()


def test_schedule_never_calls_launchctl_under_pytest_without_override(env, tmp_path, monkeypatch):
    from office import gc_schedule
    monkeypatch.delenv("OFFICE_LAUNCHCTL", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr("sys.platform", "darwin")
    assert "skipped" in gc_schedule.ensure()
    assert not gc_schedule.plist_path().exists()


def _old_leftover(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "T9")
    _commit(env, wt, "w.txt", "w\n", "T9: old work")
    _age(env, rid, 5)
    return rid, wt


def test_prune_offer_without_a_tty_prints_only(env, monkeypatch):
    _, wt = _old_leftover(env, monkeypatch)
    lines = cleanup.prune_offer(env.con(), interactive=False, ask=lambda _q: (_ for _ in ()).throw(AssertionError))
    assert len(lines) == 1 and "recommended: prune 1 old worktree(s)" in lines[0], lines
    assert "office gc --older-than 2" in lines[0] and ".patch first" in lines[0]
    assert wt.is_dir()


def test_prune_offer_tty_default_yes_prunes(env, monkeypatch):
    rid, wt = _old_leftover(env, monkeypatch)
    asked = []
    lines = cleanup.prune_offer(env.con(), interactive=True, ask=lambda q: asked.append(q) or "")
    assert asked and asked[0].startswith("Prune 1 old worktrees (~") and "[Y/n]" in asked[0], asked
    assert not wt.exists(), lines
    assert any(line.startswith("gc:") for line in lines), lines
    assert list((env.state / "worktree-patches" / rid[:8]).glob("T9-*.patch"))


def test_prune_offer_tty_no_keeps_everything(env, monkeypatch):
    _, wt = _old_leftover(env, monkeypatch)
    lines = cleanup.prune_offer(env.con(), interactive=True, ask=lambda _q: "n")
    assert wt.is_dir() and lines == ["worktree prune skipped; run office gc --older-than 2 later"], lines


def test_prune_offer_skips_recent_runs_and_live_panes(env, monkeypatch):
    rid, wt = _old_leftover(env, monkeypatch)
    _no_panes(monkeypatch, {wt})
    assert cleanup.prune_offer(env.con(), interactive=False) == []
    _no_panes(monkeypatch)
    env.git("worktree", "lock", str(wt))  # every hard blocker, not only panes, keeps it out
    assert cleanup.prune_offer(env.con(), interactive=False) == []
    env.git("worktree", "unlock", str(wt))
    _no_panes(monkeypatch)
    _age(env, rid, 1)
    assert cleanup.prune_offer(env.con(), interactive=False) == []


def test_office_update_and_upgrade_print_the_recommendation(env, monkeypatch):
    rid, wt = _old_leftover(env, monkeypatch)
    from office import self_update, upgrade
    monkeypatch.setattr(self_update, "update", lambda pull=True: Result(lines=["updated"]))
    code, out = env.office("update")
    assert code == 0 and "updated" in out and "recommended: prune 1 old worktree(s)" in out, out
    monkeypatch.setattr(upgrade, "upgrade", lambda con, run, to=None, apply=False: Result(lines=["upgraded"]))
    code, out = env.office("upgrade", rid, "--apply")
    assert code == 0 and "upgraded" in out and "recommended: prune 1 old worktree(s)" in out, out
    code, out = env.office("upgrade", rid)  # a dry run upgrades nothing, so no offer
    assert "recommended: prune" not in out, out
    assert wt.is_dir()


def test_hard_blockers_keep_unproven_work_without_saving_it(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    locked = _leftover(env, rid, "TL")
    _commit(env, locked, "w.txt", "w\n", "TL: unmerged")
    env.git("worktree", "lock", str(locked))
    used = _leftover(env, rid, "TU")
    _commit(env, used, "w.txt", "w\n", "TU: unmerged")
    free = _leftover(env, rid, "TF")  # the same pass still saves and removes an unblocked sibling
    _commit(env, free, "w.txt", "w\n", "TF: unmerged")
    code, out = env.office("start", "still working", "--planner", "inline")
    assert code == 0, out
    con = env.con()
    live = con.execute("SELECT id FROM runs WHERE id<>?", (rid,)).fetchone()[0]
    con.execute("INSERT INTO dispatches(id, run_id, task_id, role, status, worktree, started_at) "
                "VALUES('d-live', ?, 'T1', 'executor', 'running', ?, '2026-11-29')", (live, str(used)))
    con.commit()
    code, out = env.office("gc")
    assert code == 0 and locked.is_dir() and used.is_dir(), out
    assert "Git worktree is locked" in out and "in use by a different active run" in out, out
    saved = env.state / "worktree-patches" / rid[:8]
    assert not list(saved.glob("TL-*")) and not list(saved.glob("TU-*")), list(saved.glob("*"))
    assert not free.exists() and list(saved.glob("TF-*.patch")), out


def test_work_written_after_the_save_keeps_the_worktree(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "TW")
    _commit(env, wt, "w.txt", "w\n", "TW: unmerged")
    from office import deploy_artifacts
    original = deploy_artifacts.preserve_or_refuse
    calls = []

    def late_writer(run, checkout, **kw):
        calls.append(checkout)
        if len(calls) == 1:  # a writer commits right after the save
            _commit(env, wt, "late.txt", "late\n", "TW: written after the save")
        return original(run, checkout, **kw)

    monkeypatch.setattr(deploy_artifacts, "preserve_or_refuse", late_writer)
    code, out = env.office("gc")
    assert code == 0 and wt.is_dir() and (wt / "late.txt").exists(), out
    assert "changed since archive" in out, out


def test_size_is_measured_before_the_save_not_between_check_and_removal(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    wt = _leftover(env, rid, "TS")
    _commit(env, wt, "w.txt", "w\n", "TS: unmerged")
    from office import deploy_artifacts
    order = []
    real_size, real_preserve = cleanup._size, deploy_artifacts.preserve_or_refuse
    monkeypatch.setattr(cleanup, "_size", lambda p, **kw: order.append("size") or real_size(p, **kw))
    monkeypatch.setattr(deploy_artifacts, "preserve_or_refuse",
                        lambda run, c, **kw: order.append("preserve") or real_preserve(run, c, **kw))
    code, out = env.office("gc")
    assert code == 0 and not wt.exists(), out
    assert order[:3] == ["size", "preserve", "preserve"], order


def test_size_gives_up_on_a_slow_du_without_walking(tmp_path, monkeypatch):
    import time
    from test_issue_1384_worktree_gc import _fake_bin
    _fake_bin(tmp_path, monkeypatch, "du", "sleep 5")
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "f").write_text("x" * 4096)
    start = time.monotonic()
    assert cleanup._size(tmp_path / "tree", timeout=0.5) == 0
    assert time.monotonic() - start < 3


def test_gc_max_gb_flag_runs_the_cap_and_validates(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    _age(env, rid, 1)
    wt = _leftover(env, rid, "TC", branch=False)
    code, out = env.office("gc", "--older-than", "30", "--max-gb", "0.000001", "--dry-run")
    assert code == 0 and wt.is_dir() and "cap 0 GB" in out and "would remove" in out, out
    code, out = env.office("gc", "--older-than", "30", "--max-gb", "0.000001")
    assert code == 0 and not wt.exists() and "cap 0 GB" in out, out
    code, out = env.office("gc", "--max-gb", "-1")
    assert code == 2 and "--max-gb must be a positive number" in out, out
    code, out = env.office("gc", "--schedule", "status", "--dry-run")
    assert code == 2 and "--schedule takes no other gc flags" in out, out


def test_gc_reads_origin_once_per_repository(env, monkeypatch):
    rid = _closed(env, monkeypatch)
    _no_panes(monkeypatch)
    _clone_runs(env, rid, 2)
    calls = []
    real = cleanup._remote_tips
    monkeypatch.setattr(cleanup, "_remote_tips", lambda repo, refresh=False: calls.append(repo) or real(repo, refresh=refresh))
    cleanup.gc(env.con())
    assert len(calls) == 1, calls


def test_schedule_plist_is_independent_of_the_callers_path_and_carries_state_home(env, tmp_path, monkeypatch):
    from office import gc_schedule
    from test_issue_1384_worktree_gc import _fake_bin
    _fake_launchctl(tmp_path, monkeypatch)
    herdr = _fake_bin(tmp_path, monkeypatch, "herdr", "exit 0")
    monkeypatch.setenv("OFFICE_STATE_HOME", str(env.state))
    assert "installed" in gc_schedule.ensure()
    env_vars = plistlib.loads(gc_schedule.plist_path().read_bytes())["EnvironmentVariables"]
    assert env_vars["OFFICE_STATE_HOME"] == str(env.state)
    assert str(herdr.parent) in env_vars["PATH"].split(":")
    junk = tmp_path / "junk-bin"
    junk.mkdir()
    monkeypatch.setenv("PATH", f"{junk}:{__import__('os').environ['PATH']}")
    assert "already current" in gc_schedule.ensure(), "a different caller PATH must not rewrite the job"
    assert str(junk) not in env_vars["PATH"]


def test_schedule_never_raises_when_launchctl_is_broken(env, tmp_path, monkeypatch):
    from office import gc_schedule
    monkeypatch.setenv("OFFICE_LAUNCHCTL", str(tmp_path / "no-such-launchctl"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    line = gc_schedule.ensure()
    assert line.startswith("daily worktree sweep: skipped ("), line


def test_schedule_remove_is_a_no_op_under_pytest_without_override(env, tmp_path, monkeypatch):
    from office import gc_schedule
    monkeypatch.delenv("OFFICE_LAUNCHCTL", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    plist = gc_schedule.plist_path()
    plist.parent.mkdir(parents=True)
    plist.write_text("keep")
    assert "skipped under tests" in gc_schedule.remove() and plist.read_text() == "keep"


def test_clip_keeps_the_reason_tail_of_a_long_path():
    from office import cleanup
    reason = "deploy checkout /" + "x" * 900 + " kept: rollback output could not be archived (archive disk full)"
    out = cleanup.clip(reason)
    assert len(out) <= 600 and out.startswith("deploy checkout /") and out.endswith("(archive disk full)")
    assert cleanup.clip("short") == "short"
