"""Best-effort removal of run-local reviewer bytecode caches."""
from pathlib import Path
import os
import shutil
import stat

from office import paths


def cleanup(run_id: str, dispatch_id: str | None = None, dry_run: bool = False) -> tuple[int, int, str | None]:
    try:
        runs = paths.runs_dir().resolve()
        run = runs / run_id
        if run.parent != runs or run.is_symlink() or run.resolve().parent != runs:
            return 0, 0, "unsafe run directory"
        cache = run / "pycache"
        if cache.is_symlink() or cache.resolve().parent != run.resolve():
            return 0, 0, "unsafe pycache path"
        target = cache if dispatch_id is None else cache / dispatch_id
        if dispatch_id is not None and (target.parent != cache or target.is_symlink() or target.resolve().parent != cache.resolve()):
            return 0, 0, "unsafe dispatch cache path"
        if not target.is_dir():  # absent, or another sweep removed it since the checks above (#1848)
            return (0, 0, "cache is not a directory") if target.exists() else (0, 0, None)
        size = _size(target)
        if dry_run or _remove(target):
            return 1, size, None
        return 0, 0, None  # another sweep removed it first (#1848)
    except (OSError, ValueError) as exc:
        return 0, 0, str(exc).replace('\n', ' ')[:160]


def _size(target: Path) -> int:
    """Bytes in the regular files under target. A file another sweep removes meanwhile counts for nothing (#1848)."""
    total = 0
    for folder, _, names in os.walk(target):
        for name in names:
            try:
                info = os.lstat(os.path.join(folder, name))
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _remove(target: Path, tries: int = 3) -> bool:
    """Delete target. Another sweep may delete the same folder at the same time (#1848): a removal that stops
    on a file already gone is tried again while the folder is still there. False when the folder was gone first."""
    try:
        shutil.rmtree(target)
        return True
    except FileNotFoundError:
        if not target.exists():
            return False
        if tries <= 1:
            raise
        return _remove(target, tries - 1)
