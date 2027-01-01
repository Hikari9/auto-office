"""How much Office's own stores hold (#1848): saved copies, run data of old finished runs, and deploy output.

Report only. Nothing here deletes, moves or writes a file, and `office gc` never acts on these numbers.
"""
from __future__ import annotations

import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from office import cleanup, paths, state

OLD_DAYS = 30.0  # run data is counted once its run finished this long ago
BIGGEST = 10
BUDGET_SECONDS = 180.0  # for the whole report; past it a size is a lower bound
_BATCH = 200  # folders per du call


def _folders(root: Path) -> list[Path]:
    if root.is_symlink() or not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())


def _sizes(folders: list[Path], deadline: float) -> dict[Path, cleanup.Measured]:
    """One du over many folders, not one process each. What the time budget does not reach is 0 and inexact."""
    out: dict[Path, cleanup.Measured] = {}
    for start in range(0, len(folders), _BATCH):
        batch, left = folders[start:start + _BATCH], deadline - time.monotonic()
        found: dict[str, int] = {}
        clean = False
        if left > 0:
            try:
                proc = subprocess.run(["du", "-sk", *map(str, batch)], capture_output=True, text=True,
                                      errors="replace", timeout=left)
                clean = proc.returncode == 0
                for line in proc.stdout.splitlines():
                    size, _, name = line.partition("\t")
                    if size.strip().isdigit():
                        found[name] = int(size) * 1024
            except (OSError, subprocess.SubprocessError):
                pass
        for folder in batch:
            size = found.get(str(folder))
            out[folder] = cleanup.Measured(size or 0, exact=clean and size is not None)
    return out


def _day(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, tz=timezone.utc).date().isoformat()


def _kind(sizes: dict[Path, cleanup.Measured], days: dict[Path, str]) -> dict:
    return {"count": len(sizes), "bytes": sum(sizes.values()), "exact": cleanup._all_exact(*sizes.values()),
            "oldest": min(days.values(), default=None)}


def _measure(con) -> dict:
    home, deadline = paths.state_home(), time.monotonic() + BUDGET_SECONDS
    saved = _folders(home / "worktree-patches") + _folders(home / "worktree-saves")
    deploys = _folders(home / "deploy-artifacts")
    known, old = set(), {}
    for row in con.execute("SELECT id, phase, terminal_at FROM runs").fetchall():
        known.add(row["id"])
        folder = paths.run_dir(row["id"])
        if (row["phase"] in state.TERMINAL_PHASES and (age := cleanup._age_days(dict(row))) is not None
                and age >= OLD_DAYS and folder.is_dir() and not folder.is_symlink()):
            old[folder] = str(row["terminal_at"])[:10]
    changed = {folder: _day(folder.stat().st_mtime) for folder in saved + deploys}
    saved_sizes = _sizes(saved, deadline)
    top = sorted(saved_sizes.items(), key=lambda item: (-item[1], str(item[0])))[:BIGGEST]
    return {"saved_copies": {**_kind(saved_sizes, {f: changed[f] for f in saved}),
                             "biggest": [{"path": str(f), "bytes": int(size)} for f, size in top]},
            "old_run_data": _kind(_sizes(sorted(old), deadline), old),
            "deploy_output": {**_kind(_sizes(deploys, deadline), {f: changed[f] for f in deploys}),
                              "without_run": sum(f.name not in known for f in deploys)}}


def report(con) -> dict:
    """Never fails its caller: the sweep's own work is done when this runs."""
    try:
        return _measure(con)
    except Exception as exc:
        return {"error": str(exc)[:160] or type(exc).__name__}


def _line(label: str, kind: dict, note: str) -> str:
    size = f"{'' if kind['exact'] else 'at least '}~{kind['bytes'] / 1e9:.2f} GB"
    since = f", oldest {kind['oldest']}" if kind["oldest"] else ""
    return f"{label}: {kind['count']} folder(s), {size}{since}; {note}"


def lines(found: dict, *, biggest: bool) -> list[str]:
    if "error" in found:
        return [f"size report skipped: {found['error']}"]
    saved, deploys = found["saved_copies"], found["deploy_output"]
    lost = f"{deploys['without_run']} without a run record; " if deploys["without_run"] else ""
    out = [_line("saved copies", saved, "report only, never deleted by age"),
           _line(f"data of runs finished over {OLD_DAYS:g} days ago", found["old_run_data"], "report only"),
           _line("deploy output", deploys, lost + "report only")]
    if biggest:
        out[1:1] = [f"  {item['bytes'] / 1e9:.2f} GB {item['path']}" for item in saved["biggest"]]
    return out
