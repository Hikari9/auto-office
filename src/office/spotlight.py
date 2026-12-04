"""Keep Spotlight out of Office's checkouts on macOS.

Office's state home holds every task worktree, integration and convergence checkout, and scratch checkouts for
proofs and probes, each with its own dependency tree. Spotlight indexing them piled up indexers during a host load
spike (2026-12-04). An empty `.metadata_never_index` file in a folder keeps Spotlight out of it and everything
below it, so Office writes one in its state home and in the worktrees root: at `office install` and whenever it
creates a worktree. Idempotent, no sudo, nothing on other platforms.
"""
from __future__ import annotations

import sys
from pathlib import Path

from office import paths

MARKER = ".metadata_never_index"


def applies() -> bool:
    return sys.platform == "darwin"


def roots() -> list[Path]:
    """The folders that carry the marker: the state home (runs, scratch checkouts) and the worktrees root."""
    return [paths.state_home(), paths.worktrees_dir()]


def missing() -> list[Path]:
    return [root for root in roots() if not (root / MARKER).is_file()] if applies() else []


def ensure() -> list[Path]:
    """Write the marker where it is missing (creating the folder). The markers written; [] on other platforms.
    A folder that cannot be written is left for `office doctor` to report."""
    written = []
    for root in missing():
        try:
            root.mkdir(parents=True, exist_ok=True)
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
    return f"spotlight: WARNING {MARKER} missing in {', '.join(map(str, left))}, so Spotlight indexes worktrees; fix: office install, or {fix}"
