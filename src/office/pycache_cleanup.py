"""Best-effort removal of run-local reviewer bytecode caches."""
from pathlib import Path
import shutil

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
        if not target.exists():
            return 0, 0, None
        if not target.is_dir():
            return 0, 0, "cache is not a directory"
        size = sum(p.stat().st_size for p in target.rglob('*') if p.is_file() and not p.is_symlink())
        if not dry_run:
            shutil.rmtree(target)
        return 1, size, None
    except (OSError, ValueError) as exc:
        return 0, 0, str(exc).replace('\n', ' ')[:160]
