"""Keep Spotlight out of Office's checkouts on macOS.

Office's state home holds every task worktree, integration and convergence checkout, and scratch checkouts for
proofs and probes, each with its own dependency tree. Spotlight indexing them piled up indexers during a host load
spike (2026-12-04). An empty `.metadata_never_index` file in a folder keeps Spotlight out of it and everything
below it, so Office writes one in its state home, its worktrees root and its data home (runtimes, runtime source
checkouts): at `office install`, whenever it creates a worktree, and on `office doctor --fix`. Linked-worktree roots
inside or beside the repositories Office runs in (`<repo>/.worktrees`, `<repo>/.claude/worktrees`,
`<repo>-worktrees`, #1523) get the marker too when they exist; Office never creates them. Idempotent, no sudo, no
mdutil, nothing on other platforms.
"""
from __future__ import annotations

import sys
from pathlib import Path

from office import paths

MARKER = ".metadata_never_index"


def applies() -> bool:
    return sys.platform == "darwin"


def home_roots() -> list[Path]:
    """Office's own folders, created when missing: the state home (runs, scratch, patches, deploy artifacts), the
    worktrees root and the data home (runtimes, runtime source checkouts)."""
    return [paths.state_home(), paths.worktrees_dir(), paths.data_home()]


def _run_repos() -> list[Path]:
    """Every repository Office has a run in, read from runs.db; [] when it cannot be read."""
    db_path = paths.runs_db()
    if not db_path.is_file():
        return []
    import sqlite3

    from office import db
    try:
        con = db.connect_readonly(db_path, timeout=2)
        try:
            rows = con.execute("SELECT DISTINCT repo_root FROM runs WHERE repo_root IS NOT NULL AND repo_root != ''").fetchall()
        finally:
            con.close()
    except (sqlite3.Error, db.StorageError):
        return []
    return [Path(row[0]) for row in rows]


def repo_roots() -> list[Path]:
    """Linked-worktree roots of the repositories Office runs in that exist on disk. Office never creates these."""
    found: list[Path] = []
    for repo in _run_repos():
        try:
            if not repo.is_dir():
                continue  # a deleted repository: its leftover sibling folder is not Office's to mark
        except OSError:
            continue
        for root in (repo / ".worktrees", repo / ".claude" / "worktrees", repo.parent / f"{repo.name}-worktrees"):
            try:
                if root.is_dir() and root not in found:
                    found.append(root)
            except OSError:
                continue
    return found


def roots() -> list[Path]:
    """The folders that carry the marker."""
    homes = home_roots()
    return homes + [root for root in repo_roots() if root not in homes]


def missing() -> list[Path]:
    return [root for root in roots() if not (root / MARKER).is_file()] if applies() else []


def ensure() -> list[Path]:
    """Write the marker where it is missing (creating Office's own folders, never a repository's). The markers
    written; [] on other platforms. A folder that cannot be written is left for `office doctor` to report."""
    written = []
    homes = home_roots()
    for root in missing():
        try:
            if root in homes:
                root.mkdir(parents=True, exist_ok=True)
            elif not root.is_dir():
                continue
            (root / MARKER).touch()
            written.append(root)
        except OSError:
            continue
    return written


def install_line() -> str | None:
    if not applies():
        return None
    written = ensure()
    left = missing()
    if left:
        return f"spotlight: could not write {MARKER} in {', '.join(map(str, left))}"
    if written:
        return f"spotlight: Office checkouts are not indexed ({MARKER} written in {', '.join(map(str, written))})"
    return f"spotlight: Office checkouts are not indexed ({MARKER} present)"


def doctor_line() -> str | None:
    if not applies():
        return None
    left = missing()
    if not left:
        return f"spotlight: Office checkouts are not indexed ({MARKER} present)"
    fix = "; ".join(f"touch {root / MARKER}" for root in left)
    return f"spotlight: WARNING {MARKER} missing in {', '.join(map(str, left))}, so Spotlight indexes worktrees; fix: office doctor --fix, or {fix}"
