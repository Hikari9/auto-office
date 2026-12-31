"""#1848: `office close` prints the leftover folders Git does not register as one line with their count and size, the
line `office gc` prints. Every other kept worktree keeps its own line, and the JSON data lists each folder."""
from __future__ import annotations

import re

from office import cleanup, lifecycle, state
from office.result import Result
from test_closeout import _merged
from test_issue_1384_worktree_gc import _leftover, _no_panes

GROUP = "kept 3 leftover folder(s) not registered as a Git worktree"


def _merged_with_kept(env, monkeypatch):
    """A merged run whose worktree root holds three folders Git does not register and one locked worktree."""
    _merged(env, monkeypatch)
    rid = env.con().execute("SELECT id FROM runs").fetchone()[0]
    _no_panes(monkeypatch)
    root = env.state / "worktrees" / rid[:8]
    loose = []
    for name in ("Z1", "Z2", "Z3"):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / ".git").write_text("gitdir: /nowhere\n")
        (folder / "data.txt").write_text("x" * 4096)
        loose.append(folder)
    locked = _leftover(env, rid, "Z4", branch=False)
    env.git("worktree", "lock", str(locked))
    return rid, loose, locked


def test_plain_close_groups_leftovers_and_keeps_the_locked_worktree_on_its_own_line(env, monkeypatch):
    _, loose, locked = _merged_with_kept(env, monkeypatch)
    code, out = env.office("close")
    assert code == 0, out
    lines = out.splitlines()
    grouped = [line for line in lines if "leftover folder(s)" in line]
    assert len(grouped) == 1 and grouped[0].startswith(GROUP), out
    assert re.search(r"\((at least )?~\d+\.\d{2} GB\); not deleted or moved$", grouped[0]), out
    assert f"kept worktree {locked} (Git worktree is locked)" in lines, out
    assert not [folder for folder in loose if str(folder) in out], out
    assert all(folder.is_dir() for folder in loose) and locked.is_dir(), out


def test_json_close_lists_every_kept_folder_with_its_reason(env, monkeypatch):
    _, loose, locked = _merged_with_kept(env, monkeypatch)
    code, body = env.ojson("close")
    assert code == 0, body
    kept = {item["path"]: item["reason"] for item in body["data"]["kept"]}
    assert kept == {**{str(folder): cleanup.NOT_REGISTERED for folder in loose},
                    str(locked): "Git worktree is locked"}, body
    assert sum("leftover folder(s)" in line for line in body["lines"]) == 1, body["lines"]
    assert not [line for line in body["lines"] if str(loose[0]) in line], body["lines"]


def test_verbose_close_lists_each_leftover_folder(env, monkeypatch):
    _, loose, _ = _merged_with_kept(env, monkeypatch)
    code, out = env.office("close", "--verbose")
    assert code == 0, out
    assert sum(GROUP in line for line in out.splitlines()) == 1, out
    for folder in loose:
        assert f"kept worktree {folder} ({cleanup.NOT_REGISTERED})" in out, out


def test_unmerged_close_path_groups_the_same_way(env, monkeypatch):
    rid, loose, locked = _merged_with_kept(env, monkeypatch)
    code, out = env.office("close")
    assert code == 0, out
    con = env.con()
    res = Result()
    lifecycle._sweep_own(con, state.get_run(con, rid), res)
    assert sum(line.startswith(GROUP) for line in res.lines) == 1, res.lines
    assert f"kept worktree {locked} (Git worktree is locked)" in res.lines, res.lines
    assert {item["path"] for item in res.data["kept"]} == {str(f) for f in loose} | {str(locked)}, res.data
