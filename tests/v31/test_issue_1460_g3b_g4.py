"""#1460 G4 and G3b: hook timeout of 20s, and a du size scan that does not repeat over unchanged trees.

The repeated caller named here: the daily `office gc --older-than 2 --max-gb 50` launchd job
(gc_schedule.program) reaches cleanup._cap, which ran `du -sk` over the whole worktrees root on every
invocation, as do gc --dry-run, cleanup previews, the update prompt (leftovers) and prune (an os.walk per run
directory). All of them now share cleanup._size, cached by path plus a cheap change signal.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from office import cleanup, gc_schedule, install, paths, prune
from test_issue_1384_worktree_gc import _fake_bin


# ---- G4: hook timeout ----

def _managed_hooks(settings: Path) -> list[dict]:
    data = json.loads(settings.read_text())
    return [h for groups in data["hooks"].values() for g in groups for h in g["hooks"] if install.MARKER in h["command"]]


def test_every_office_hook_entry_writes_a_20s_timeout():
    assert install.HOOK_TIMEOUT_S == 20
    for harness, events in install.EVENTS.items():
        for portable in events:
            hook = install._entry(harness, portable, "office")["hooks"][0]
            # The Stop hook is the one async re-entry hook: it waits for the session, not for the host. The Claude
            # prompt.submit hook blocks the user's prompt and is 5 s (2026-12-07), bounded by the hook itself.
            want = 86400 if portable == "turn.stop" else 5 if (harness, portable) == ("claude", "prompt.submit") else 20
            assert hook["timeout"] == want, (harness, portable, hook)
    for harness, (portable, _event, _tool) in install.SHELL_GUARD.items():
        assert install._entry(harness, portable, "office")["hooks"][0]["timeout"] == 20


def test_reinstall_rewrites_an_existing_5s_office_hook_to_20(env, monkeypatch):
    home = env.home
    import site
    if site.ENABLE_USER_SITE and hasattr(site, "USER_BASE") and Path(site.USER_BASE).exists():
        monkeypatch.setenv("PYTHONUSERBASE", site.USER_BASE)
    monkeypatch.setenv("HOME", str(home))
    (home / ".claude").mkdir()
    settings = home / ".claude" / "settings.json"
    code, out = env.office("install", "--only", "claude")
    assert code == 0 and "hooks installed" in out, out
    hooks = _managed_hooks(settings)
    assert hooks and all(h["timeout"] in (20, 86400) or " hook prompt.submit " in h["command"] for h in hooks), hooks
    assert [h["timeout"] for h in hooks if " hook prompt.submit " in h["command"]] == [5]
    data = json.loads(settings.read_text())
    for groups in data["hooks"].values():  # an install from before the change
        for group in groups:
            for hook in group["hooks"]:
                if install.MARKER in hook["command"] and hook["timeout"] == 20:
                    hook["timeout"] = 5
    settings.write_text(json.dumps(data))
    assert any(h["timeout"] == 5 for h in _managed_hooks(settings))
    code, out = env.office("install", "--only", "claude")
    assert code == 0 and "claude: hooks installed" in out and "hooks already current" not in out, out
    assert not any(h["timeout"] == 5 for h in _managed_hooks(settings) if " hook prompt.submit " not in h["command"])
    assert [h["timeout"] for h in _managed_hooks(settings) if " hook prompt.submit " in h["command"]] == [5]
    assert sorted(h["timeout"] for h in _managed_hooks(settings)) == sorted(
        86400 if "turn.stop" in h["command"] else 5 if " hook prompt.submit " in h["command"] else 20
        for h in _managed_hooks(settings))


# ---- G3b: du scan cache ----

@pytest.fixture
def du(tmp_path, monkeypatch):
    """An isolated state home and a counting fake du that reports 100 KiB per call."""
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    cleanup._SIZE_CACHES.clear()
    counter = tmp_path / "du-calls"
    _fake_bin(tmp_path, monkeypatch, "du", f"echo x >> {counter.as_posix()}; printf '100\\t%s\\n' \"$2\"")

    def calls() -> int:
        return len(counter.read_text().split()) if counter.exists() else 0
    yield calls
    cleanup._SIZE_CACHES.clear()


def _tree(tmp_path, name="tree") -> Path:
    tree = tmp_path / name
    tree.mkdir()
    (tree / "f").write_text("x" * 100)
    return tree


def test_second_size_of_an_unchanged_tree_does_not_run_du_again(tmp_path, du):
    tree = _tree(tmp_path)
    assert cleanup._size(tree) == 100 * 1024 and du() == 1
    assert cleanup._size(tree) == 100 * 1024 and du() == 1


def test_the_cache_survives_a_new_process(tmp_path, du):
    tree = _tree(tmp_path)
    cleanup._size(tree)
    cleanup._SIZE_CACHES.clear()  # what a fresh `office gc` process starts with
    assert (paths.state_home() / "size-cache.json").is_file()
    assert cleanup._size(tree) == 100 * 1024 and du() == 1


def test_a_changed_tree_is_measured_again(tmp_path, du):
    tree = _tree(tmp_path)
    cleanup._size(tree)
    (tree / "new").write_text("y")  # a new entry changes the directory's signature
    cleanup._size(tree)
    assert du() == 2
    (tree / "f").write_text("z" * 5000)  # a rewritten entry changes its size and mtime
    cleanup._size(tree)
    assert du() == 3


def test_a_cached_size_expires(tmp_path, du, monkeypatch):
    tree = _tree(tmp_path)
    cleanup._size(tree)
    monkeypatch.setattr(cleanup, "SIZE_CACHE_TTL_S", 0.0)
    cleanup._size(tree)
    assert du() == 2


def test_a_removed_tree_is_zero_and_leaves_the_cache(tmp_path, du):
    tree = _tree(tmp_path)
    cleanup._size(tree)
    (tree / "f").unlink()
    tree.rmdir()
    assert cleanup._size(tree) == 0 and cleanup._size(tree).exact
    other = _tree(tmp_path, "other")
    cleanup._size(other)
    assert str(tree) not in json.loads((paths.state_home() / "size-cache.json").read_text())


def test_a_du_that_gives_up_is_a_lower_bound_and_is_not_cached(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    cleanup._SIZE_CACHES.clear()
    _fake_bin(tmp_path, monkeypatch, "du", "sleep 5")
    tree = _tree(tmp_path)
    size = cleanup._size(tree, timeout=0.3)
    assert size == 0 and size.exact is False
    assert not (paths.state_home() / "size-cache.json").exists()


def test_a_timed_out_size_is_not_replayed_from_the_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    cleanup._SIZE_CACHES.clear()
    tree = _tree(tmp_path)
    _fake_bin(tmp_path, monkeypatch, "du", "sleep 5")
    assert cleanup._size(tree, timeout=0.3).exact is False
    _fake_bin(tmp_path, monkeypatch, "du", "printf '100\\t%s\\n' \"$2\"")
    again = cleanup._size(tree, timeout=5)
    assert again == 100 * 1024 and again.exact


def test_the_worktrees_root_is_cached_per_run_directory(tmp_path, du):
    root = paths.worktrees_dir()
    for name in ("aaaa1111", "bbbb2222"):
        (root / name / "T1").mkdir(parents=True)
    assert cleanup._size(root) == 2 * 100 * 1024 and du() == 2
    assert cleanup._size(root) == 2 * 100 * 1024 and du() == 2  # nothing rescanned
    (root / "cccc3333" / "T1").mkdir(parents=True)  # a new run: only it is measured
    assert cleanup._size(root) == 3 * 100 * 1024 and du() == 3


def test_a_file_beside_the_run_directories_is_counted_without_a_block_count(tmp_path, du):
    # Windows' stat has no st_blocks: the stray file's size stands in, and the pass does not raise.
    root = paths.worktrees_dir()
    (root / "aaaa1111" / "T1").mkdir(parents=True)
    (root / "stray.txt").write_text("x" * 10)
    total = cleanup._size(root)
    assert total >= 100 * 1024 and total.exact and du() == 1


def test_the_worktrees_root_total_is_inexact_once_its_budget_runs_out(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    cleanup._SIZE_CACHES.clear()
    root = paths.worktrees_dir()
    for name in ("aaaa1111", "bbbb2222"):
        (root / name / "T1").mkdir(parents=True)
    _fake_bin(tmp_path, monkeypatch, "du", "sleep 5")
    start = time.monotonic()
    total = cleanup._size(root, timeout=0.5)
    assert total == 0 and total.exact is False
    assert time.monotonic() - start < 4  # one shared deadline, not one timeout per run directory


def test_cap_and_summary_say_when_the_root_was_not_fully_measured(env, monkeypatch):
    monkeypatch.setattr(cleanup, "_size", lambda _p, **kw: cleanup.Measured(int(1e9), exact=False))
    out = {"removed": [], "would_remove": [], "kept": [], "bytes": 0, "runs": 0}
    cleanup._cap(env.con(), out, max_bytes=int(50e9), dry_run=False, skip_run=None, fetched=set(), tips_cache={})
    assert out["cap"]["exact"] is False
    report = {"dry_run": False, "runs": 0, "removed": [], "would_remove": [], "kept": [], "branches": [],
              "deferred": [], "bytes": 0, "cap": out["cap"]}
    line = cleanup._gc_summary(report)
    assert "at least ~1.0 GB" in line and "cap not checked" in line and "(under cap)" not in line, line
    exact = dict(report, cap={"max_bytes": int(50e9), "before": int(1e9), "after": int(1e9)})
    assert "(under cap)" in cleanup._gc_summary(exact) and "at least" not in cleanup._gc_summary(exact)


def test_gc_summary_marks_freed_bytes_as_a_floor_when_unmeasured():
    report = {"dry_run": True, "runs": 1, "removed": [], "would_remove": [], "kept": [], "branches": [],
              "deferred": [], "bytes": int(2e9), "bytes_exact": False, "cap": None}
    assert "at least ~2.00 GB reclaimable" in cleanup._gc_summary(report)
    assert "at least" not in cleanup._gc_summary(dict(report, bytes_exact=True))


def test_prune_shares_the_cached_size_and_marks_a_floor(tmp_path, du, monkeypatch):
    tree = _tree(tmp_path)
    assert prune._size(tree) == 100 * 1024 and prune._size(tree) == 100 * 1024 and du() == 1
    stale = [{"run_id": "r" * 32, "phase": "closed", "goal": "", "eligible": True, "reason": None,
              "worktrees": [], "bindings": [], "run_dir": None, "bytes": 1_000_000, "bytes_exact": False}]
    monkeypatch.setattr(prune, "plan", lambda con, **k: stale)
    res = prune.dry_run(None)
    assert "at least ~1.0 MB" in res.lines[0], res.lines
    monkeypatch.setattr(prune, "plan", lambda con, **k: [{k_: v for k_, v in stale[0].items() if k_ != "bytes_exact"}])
    assert "at least" not in prune.dry_run(None).lines[0]


def test_the_daily_gc_schedule_runs_the_cap_that_sizes_the_root(monkeypatch):
    monkeypatch.setattr(gc_schedule, "_office", lambda: "office")
    argv = gc_schedule.program()
    assert argv[:2] == ["office", "gc"] and "--max-gb" in argv  # gc --max-gb -> cleanup._cap -> _size(worktrees root)
