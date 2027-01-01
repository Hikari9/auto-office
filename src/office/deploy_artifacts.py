"""Durable rollback output, outside the run directory that `prune` removes.

This is evidence storage, not lifecycle authority. A deployment checkout may
only be removed once every untracked and ignored file has a verified copy.
Links are preserved as links; their targets are never read.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

from office import paths, portable
from office.state import Refused
from office.util import atomic_write_json, now_iso


def _root(run: dict) -> Path:
    return paths.state_home() / "deploy-artifacts" / run["id"]


def _safe_storage_path(path: Path) -> None:
    """Do not traverse a replaced checkout/archive directory or chmod its target."""
    home = paths.state_home()
    try:
        parts = path.relative_to(home).parts
    except ValueError as exc:
        raise OSError(f"path is outside the Office state home: {path}") from exc
    current = home
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise OSError(f"refusing symlinked checkout/archive path: {current}")


def checkouts(run: dict) -> list[Path]:
    root = paths.run_dir(run["id"]) / "checkouts"
    _safe_storage_path(root)
    found = sorted(root.glob("deploy-*"))
    for path in found:
        _safe_storage_path(path)
    return [p for p in found if p.is_dir()]


# Regenerable dependency and build caches inside a run worktree. Removing them
# is the point of worktree cleanup (#1393), so they are never copied to the
# archive. Only ignored paths qualify: an untracked, non-ignored file under such
# a name is still work and is archived.
CACHE_DIRS = frozenset({
    "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".hypothesis", ".tox", ".nox", ".next", ".nuxt", ".turbo", ".parcel-cache", ".svelte-kit",
    ".gradle", ".cache", "target", "dist", "build", ".eggs", "htmlcov", ".pnpm-store",
})

# Output a tool can make again, left out of a saved copy by these fixed names and only when ignored (#1848). Unlike a
# cache it is named with its size, and one file a person may need in such a folder saves the whole folder.
OUTPUT_DIRS = frozenset({"test-results", "playwright-report", "coverage", ".nyc_output"})
OUTPUT_FILE = ".coverage"
_KEEP_DIRS = frozenset({".git", "backup", "backups", "receipt", "receipts", "note", "notes", "readback", "readbacks",
                        "read-back", "read-backs"})
_KEEP_WORDS = re.compile(r"backup|receipt|read[-_ ]?back|(?<![a-z])(?:bak|notes?)(?![a-z])", re.I)
_KEEP_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_NOTE_SUFFIXES = (".md", ".txt", ".rtf", ".docx")
# Playwright writes its own Markdown: error-context.md, and attachments named by their hash.
_TOOL_TEXT = re.compile(r"error-context\.md|[0-9a-f]{40}\.md", re.I)


def _is_cache(rel: str) -> bool:
    parts = Path(rel.rstrip("/")).parts
    return any(p in CACHE_DIRS or p.endswith(".egg-info") for p in parts) or rel.endswith((".pyc", ".pyo"))


def _ls_others(checkout: Path, *flags: str) -> list[str]:
    proc = subprocess.run(["git", "-C", str(checkout), "ls-files", "--others", "--exclude-standard",
                           "-z", *flags], capture_output=True)
    # Git can report an unreadable directory on stderr and still exit 0.
    # A partial inventory is never permission to delete its unseen files.
    if proc.returncode or proc.stderr.strip():
        raise OSError(f"cannot enumerate rollback output in {checkout}: "
                      f"{proc.stderr.decode(errors='replace').strip()[:160]}")
    return [os.fsdecode(name) for name in proc.stdout.split(b"\0") if name]


def _output_root(name: str) -> tuple[str, bool] | None:
    """(the left-out folder or file `name` belongs to, whether it is a code index), by the fixed names alone. The names
    are folders: a file or link called `coverage` is not one."""
    parts = Path(name).parts
    for i, part in enumerate(parts[:-1]):
        if part in OUTPUT_DIRS:
            return "/".join(parts[:i + 1]), False
        if part == "graft":
            return "/".join(parts[:i + 1]), True
        if part == ".trail" and parts[i + 1] == "cache" and i + 2 < len(parts):
            return "/".join(parts[:i + 2]), True
    return ("/".join(parts), False) if parts and parts[-1] == OUTPUT_FILE else None


def _index_card(checkout: Path, root: str, inner: tuple[str, ...]) -> bool:
    """An index has one `<name>.md` card per source file, in folders that mirror the source: a card for `notes.py` is
    no note. Only a source file that is there proves it."""
    if not inner[-1].endswith(".md") or ".git" in inner:
        return False
    base = Path(root).parent if Path(root).name != "cache" else Path(root).parent.parent
    stem = inner[-1].removesuffix(".md")
    try:
        return any(stem in (e.name, e.name.rpartition(".")[0]) for e in os.scandir(checkout.joinpath(base, *inner[:-1]))
                   if e.is_file(follow_symlinks=False))
    except OSError:
        return False


def _must_keep(checkout: Path, root: str, index: bool, name: str) -> bool:
    """True for a file nobody can make again: an environment or key file, a backup, a read-back, a receipt, a note, or
    part of a Git repository. Judged by name, and a doubtful name counts."""
    if not stat.S_ISREG((checkout / name).lstat().st_mode):
        return True
    inner = Path(name).relative_to(root).parts
    if not inner:  # the `.coverage` file itself
        return False
    lower = [part.lower() for part in inner]
    last = lower[-1]
    hit = (any(part in _KEEP_DIRS or part.startswith(".env") for part in lower)
           or last.endswith((".env", *_KEEP_SUFFIXES)) or _KEEP_WORDS.search(last) is not None)
    if index:
        return hit and not _index_card(checkout, root, inner)
    return hit or (last.endswith(_NOTE_SUFFIXES) and _TOOL_TEXT.fullmatch(last) is None)


def _without_output(checkout: Path, ignored: set[str], plain: set[str]) -> tuple[set[str], dict[str, list[str]]]:
    """(ignored files to save, left-out folder or file -> its files). `plain` files are not ignored: always saved, and
    one that must be kept saves the folder around it too."""
    groups: dict[tuple[str, bool], list[str]] = {}
    for name in ignored:
        if (found := _output_root(name)) is not None:
            groups.setdefault(found, []).append(name)
    for name in plain:
        if (found := _output_root(name)) in groups and _must_keep(checkout, *found, name):
            del groups[found]
    left = {root: names for (root, index), names in groups.items()
            if not any(_must_keep(checkout, root, index, name) for name in names)}
    return ignored.difference(*left.values()), left


def _files(checkout: Path, *, skip_caches: bool = False) -> list[str]:
    if not skip_caches:
        return sorted({*_ls_others(checkout), *_ls_others(checkout, "--ignored")})
    return _inventory(checkout)[0]


def _inventory(checkout: Path) -> tuple[list[str], dict[str, list[str]]]:
    """(files to save, left-out folder or file -> its files)."""
    files: set[str] = set()

    def fail(exc):
        raise exc

    # --directory collapses a wholly ignored directory to one entry, so a
    # node_modules tree is skipped without listing its files.
    for name in _ls_others(checkout, "--ignored", "--directory"):
        if _is_cache(name):
            continue
        if not name.endswith("/"):
            files.add(name)
            continue
        for root, dirs, names in os.walk(checkout / name, onerror=fail, followlinks=False):
            dirs[:] = [d for d in dirs if d not in CACHE_DIRS and not d.endswith(".egg-info")]
            rel_root = Path(root).relative_to(checkout)
            files.update(str(rel_root / n) for n in names if not _is_cache(str(rel_root / n)))
            # A symlinked directory is a file entry to archive, not a tree to enter.
            files.update(str(rel_root / d) for d in dirs if (Path(root) / d).is_symlink())
            dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
    plain = set(_ls_others(checkout))
    saved, left = _without_output(checkout, files - plain, plain)
    return sorted(plain | saved), left


def inventory(checkout: Path) -> list[str]:
    """Every untracked and ignored file a removal would drop, without the regenerable caches and output."""
    return _files(checkout, skip_caches=True)


def left_out(checkout: Path) -> list[dict]:
    """The folders and files `inventory` leaves out as output a tool can make again, each with its size (#1848)."""
    return [{"path": root, "bytes": sum((checkout / name).lstat().st_size for name in names)}
            for root, names in sorted(_inventory(checkout)[1].items())]


def left_out_line(worktree: str, items: list[dict]) -> str:
    return (f"left out of the saved copy of {worktree}: "
            + ", ".join(f"{item['path']} ({item['bytes'] / 1e6:.1f} MB)" for item in items))


def _entry(path: Path) -> dict:
    info = path.lstat()
    base = {"mode": stat.S_IMODE(info.st_mode)}
    if stat.S_ISLNK(info.st_mode):
        return {**base, "kind": "symlink", "target": os.readlink(path)}
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"cannot safely archive non-file output {path}")
    with os.fdopen(os.open(path, os.O_RDONLY | portable.O_NOFOLLOW | portable.O_BINARY), "rb") as fh:
        digest = hashlib.file_digest(fh, "sha256").hexdigest()
    return {**base, "kind": "file", "size": info.st_size, "sha256": "sha256:" + digest}


def _sync_dir(path: Path) -> None:
    if portable.IS_WINDOWS:
        return  # a directory cannot be opened for fsync on Windows; NTFS journals the rename
    fd = os.open(path, os.O_RDONLY | portable.O_BINARY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def preserve(run: dict, checkout: Path, *, skip_caches: bool = False, root: Path | None = None,
             file_mode: int | None = None) -> dict | None:
    """Verify all copies before atomic publication. Any failure keeps the source.

    A changing file or file inventory refuses cleanup. Private ancestor modes
    protect copied environment files even when their original mode is broad.
    With `file_mode`, every copy gets that mode (the manifest keeps the original)
    and the checkout may sit outside the Office state home.
    """
    if file_mode is None:
        _safe_storage_path(checkout)
    # Private copies differ from their source in mode alone (a symlink's follows the umask on macOS).
    bare = (lambda entry: entry) if file_mode is None else (lambda entry: {**entry, "mode": None})
    files = _files(checkout, skip_caches=skip_caches)
    if not files:
        return None
    root = root or _root(run)
    _safe_storage_path(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root.parent, 0o700)
    os.chmod(root, 0o700)
    unique = f"{checkout.name}-{uuid.uuid4().hex[:12]}"
    stage, archive = root / f".{unique}.tmp", root / unique
    stage.mkdir(mode=0o700)
    entries = {}
    try:
        for name in files:
            rel = Path(name)
            source, dest = checkout / rel, stage / "files" / rel
            if rel.is_absolute() or ".." in rel.parts or not source.parent.resolve().is_relative_to(checkout.resolve()):
                raise OSError(f"rollback output escapes checkout: {name!r}")
            before = _entry(source)
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if before["kind"] == "symlink":
                dest.symlink_to(before["target"])
            else:
                # Never follow a file changed into a link while copying.
                fd = os.open(source, os.O_RDONLY | portable.O_NOFOLLOW | portable.O_BINARY)
                with os.fdopen(fd, "rb") as inp, dest.open("xb") as out:
                    shutil.copyfileobj(inp, out)
                    out.flush()
                    if hasattr(os, "fchmod"):
                        os.fchmod(out.fileno(), before["mode"] if file_mode is None else file_mode)
                    else:  # Windows: chmod by path only sets the read-only bit
                        os.chmod(dest, before["mode"] if file_mode is None else file_mode)
                    os.fsync(out.fileno())
            if bare(_entry(dest)) != bare(before) or _entry(source) != before:
                raise OSError(f"rollback output changed while archiving: {name!r}")
            entries[name] = before
        if _files(checkout, skip_caches=skip_caches) != files or any(_entry(checkout / name) != entry for name, entry in entries.items()):
            raise OSError("rollback output changed while archiving; retry when deployment writers have stopped")
        for previous in receipt(run, root):
            if previous.get("checkout") != str(checkout) or previous.get("files") != entries:
                continue
            saved = Path(previous["archive"])
            if saved.parent != root:
                continue
            try:
                for name in entries:
                    _safe_storage_path((saved / "files" / name).parent)
                if all(bare(_entry(saved / "files" / name)) == bare(entry) for name, entry in entries.items()):
                    return previous
            except OSError:
                pass  # A missing/corrupt older archive never stands in for this copy.
        record = {"run_id": run["id"], "checkout": str(checkout), "archive": str(archive),
                  "created_at": now_iso(), "files": entries}
        atomic_write_json(stage / "manifest.json", record, mode=0o600)
        for directory, _, _ in os.walk(stage, topdown=False, followlinks=False):
            _sync_dir(Path(directory))
        os.replace(stage, archive)
        _sync_dir(root)
        _sync_dir(root.parent)
        _sync_dir(root.parent.parent)
        return record
    finally:
        if stage.exists():
            portable.rmtree(stage)


def receipt(run: dict, root: Path | None = None) -> list[dict]:
    root = root or _root(run)
    _safe_storage_path(root)
    manifests = sorted(root.glob("*/manifest.json"))
    for path in manifests:
        _safe_storage_path(path)
    return [json.loads(p.read_text(encoding="utf-8")) for p in manifests]


def preserve_or_refuse(run: dict, checkout: Path, *, skip_caches: bool = False,
                       root: Path | None = None) -> dict | None:
    try:
        return preserve(run, checkout, skip_caches=skip_caches, root=root)
    except (OSError, ValueError) as exc:
        detail = f"deploy checkout {checkout} kept: rollback output could not be archived ({exc})"
        raise Refused("deploy-artifacts-unpreserved", detail, preserved="the checkout and all rollback files",
                      next_step="make the archive storage writable, then retry office close; do not delete the checkout") from exc


def preserve_interrupted(run: dict) -> None:
    """Before close becomes terminal, save output from interrupted/older deploys."""
    try:
        for checkout in checkouts(run):
            preserve_or_refuse(run, checkout)
    except OSError as exc:
        raise Refused("deploy-artifacts-unpreserved", str(exc), preserved="the run and deploy checkouts",
                      next_step="restore the real checkout/archive directory, then retry; do not delete rollback files") from exc
