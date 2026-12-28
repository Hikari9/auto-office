"""Update the installed Auto Office runtime from its latest release."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
import urllib.error
import urllib.request
from pathlib import Path

from office import paths, portable, version
from office.result import Result


# Auto Office is not on PyPI: the `auto-office` name there belongs to an unrelated project. The release
# is the one `src/office/_version.py` declares on GitHub main.
RELEASE_VERSION_URL = "https://raw.githubusercontent.com/Hikari9/auto-office/main/src/office/_version.py"


def _latest_release(timeout: float = 5) -> str:
    request = urllib.request.Request(RELEASE_VERSION_URL, headers={"User-Agent": "auto-office-update-check"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode("utf-8")
    found = re.search(r'^__version__ = "([^"]+)"', text, re.M)
    if not found:
        raise ValueError("no __version__ in the GitHub release version file")
    return found.group(1)


def _release(ver: str) -> tuple[int, ...]:
    """Compare public release numbers while ignoring local checkout metadata."""
    return version.release_key(ver)


def _source_checkout() -> Path | None:
    source = version.SOURCE_ROOT if (version.SOURCE_ROOT / "pyproject.toml").is_file() else version.install_source()
    source = Path(source) if source else None
    return source if source and (source / ".git").exists() and (source / "pyproject.toml").is_file() else None


def _upstream_distance(source: Path) -> tuple[int, int] | None:
    """Return (upstream-ahead, local-ahead), or None without a usable upstream."""
    upstream = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        capture_output=True, text=True, encoding="utf-8", timeout=10)
    if upstream.returncode:
        return None
    remote_branch = upstream.stdout.strip()
    remote, _, branch = remote_branch.partition("/")
    if not remote or not branch:
        return None
    fetched = subprocess.run(["git", "-C", str(source), "fetch", "--quiet", remote, branch],
                             capture_output=True, text=True, encoding="utf-8", timeout=20)
    if fetched.returncode:
        raise RuntimeError(fetched.stderr.strip() or "git fetch failed")
    distance = subprocess.run(["git", "-C", str(source), "rev-list", "--left-right", "--count",
                               "HEAD...FETCH_HEAD"], capture_output=True, text=True, encoding="utf-8", timeout=10)
    if distance.returncode:
        raise RuntimeError(distance.stderr.strip() or "could not compare source with its upstream")
    local_ahead, upstream_ahead = (int(value) for value in distance.stdout.split())
    return upstream_ahead, local_ahead


def check() -> Result:
    current = version.current()
    lines = []
    available = False
    source = _source_checkout()
    diverged = False
    if source:
        try:
            distance = _upstream_distance(source)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            lines.append(f"could not check Auto Office source upstream: {exc}")
        else:
            if distance and distance[0] and distance[1]:
                lines.append(f"source checkout diverged: {distance[1]} local and {distance[0]} upstream commit(s) on {source}; "
                             "office update cannot fast-forward it")
                diverged = True
            elif distance and distance[0]:
                lines.append(f"source update available: {distance[0]} upstream commit(s) on {source}")
                available = True
            elif distance == (0, 0):
                lines.append(f"Auto Office source checkout is current with its upstream: {source}")
            elif distance is None:
                lines.append(f"Auto Office source checkout has no tracked upstream to check: {source}")
    else:
        try:
            latest = _latest_release()
        except (OSError, ValueError, KeyError, urllib.error.URLError) as exc:
            lines.append(f"could not check latest Auto Office release: {exc}")
        else:
            if _release(latest) > _release(current):
                lines.append(f"update available: Auto Office {current} → {latest}")
                available = True
            else:
                lines.append(f"Auto Office {current} is current with GitHub main (latest: {latest})")

    if available:
        return Result(lines=lines, next="ask the user during intake whether to run office update")
    if diverged:
        return Result(lines=lines, next="continue intake with the current runtime, or reconcile the source checkout before updating")
    if not lines:
        lines.append("no update source could be checked")
    return Result(lines=lines, next="continue intake")


def _run(argv: list[str], *, cwd: Path | None = None) -> None:
    subprocess.run(argv, cwd=cwd, check=True)


class InstallFailed(RuntimeError):
    """The new install could not be built or verified; the live install was not touched."""


GITHUB_SPEC = "git+https://github.com/Hikari9/auto-office"
ENTRY_NAME = "office"
VERIFY_TIMEOUT_S = 120


def install_roots() -> Path:
    """Office-owned install roots, one per `office update` (#1679). Each holds its own uv tool dir and bin dir."""
    return paths.data_home() / "installs"


def _root_of(path: Path) -> Path | None:
    """The install root `path` lies in, or None when it is outside every Office install root."""
    base = Path(os.path.normpath(install_roots()))
    try:
        rel = Path(os.path.normpath(path)).relative_to(base)
    except ValueError:
        return None
    return base / rel.parts[0] if rel.parts else None


def _entry_point(uv: str) -> Path:
    """The PATH entry point to replace: where `office` resolves now, else uv's tool bin dir (never resolved, so the
    link itself is replaced and not its target)."""
    found = shutil.which(ENTRY_NAME)
    if found:
        return Path(os.path.abspath(found))
    out = subprocess.run([uv, "tool", "dir", "--bin"], capture_output=True, text=True, encoding="utf-8", timeout=30)
    if out.returncode or not out.stdout.strip():
        raise InstallFailed(f"could not find uv's tool bin dir: {(out.stderr or out.stdout).strip() or 'no output'}")
    return Path(out.stdout.strip()) / ENTRY_NAME


LAUNCHER_TAG = "# auto-office launcher: office update replaces this file in one rename (#1679)"
TARGET_PREFIX = "# target: "  # unquoted, for shell readers such as SKILL.md's install-origin check


def _swap(entry: Path, target: Path) -> None:
    """Point `entry` at `target` with one rename, so a process that looks `office` up at any moment runs either the old
    install or the new one, never nothing.

    The entry is a small regular-file launcher, not a symlink: on macOS a lookup that follows a symlink while a rename
    replaces it can fail with EINVAL, while a regular file replaced by rename resolves to the old or the new inode."""
    entry.parent.mkdir(parents=True, exist_ok=True)
    tmp = entry.with_name(f".{entry.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        tmp.write_text(f"#!/bin/sh\n{LAUNCHER_TAG}\n{TARGET_PREFIX}{target}\nexec {shlex.quote(str(target))} \"$@\"\n",
                       encoding="utf-8")
        tmp.chmod(0o755)
        os.replace(tmp, entry)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def launcher_target(entry: Path) -> Path | None:
    """The install a launcher written by `_swap` runs, or None when `entry` is not one."""
    try:
        if entry.is_symlink() or not entry.is_file() or entry.stat().st_size > 4096:
            return None
        lines = entry.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if LAUNCHER_TAG not in lines:
        return None
    for line in lines:
        if line.startswith("exec "):
            try:
                return Path(shlex.split(line)[1])
            except (ValueError, IndexError):
                return None
    return None


def _protected_roots() -> set[Path]:
    """Roots a pinned run may still execute: the newest registered runtime on each release line lives in one."""
    from office import frontdoor
    keep = set()
    for line in frontdoor.installed_lines():
        entry = frontdoor.newest_on_line(line)
        exe = (entry or {}).get("argv", [None])[0]
        if exe and (root := _root_of(Path(exe))):
            keep.add(root)
    return keep


def _running_roots(base: Path) -> set[Path] | None:
    """Roots a process runs from now (#1803): a supervisor of an earlier update, a dispatch still open. They load modules
    and packaged files late, so their root must stay until they end. None when the processes cannot be listed."""
    if portable.IS_WINDOWS:
        return None  # its process table names no path
    try:
        proc = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    listed = proc.stdout if proc.returncode == 0 else ""
    if not re.search(rf"^\s*{os.getpid()}\s", listed, re.M):
        return None  # a list without this very process is no list
    return {root for root in base.iterdir() if f"{root}{os.sep}" in listed}


def current_path() -> Path:
    """Which install `office update` switched to last, and which ones it replaced (#1803)."""
    return install_roots().with_name("installs-current.json")


def _runtime_dir(program: Path) -> Path:
    """What tells one install from another, for its `office` or its Python: the install root, else the folder it is in.
    A root deleted since still answers."""
    return _root_of(program) or Path(os.path.realpath(program.parent))


def _record_current(entry: Path, new: Path, old: Path | None) -> None:
    path = current_path()
    try:
        replaced = json.loads(path.read_text(encoding="utf-8"))["replaced"]
    except (OSError, ValueError, KeyError, TypeError):
        replaced = []
    replaced = [*(r for r in replaced if old is None or r != str(old)), *([str(old)] if old else [])]
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"entry": str(entry), "office": str(new), "replaced": replaced}), encoding="utf-8")
    portable.replace(tmp, path)


def replaced_by(python: str) -> str | None:
    """The Python of the install that `office update` put in the place of the one `python` belongs to, or None when that
    one is still current, was never installed by an update (a checkout, a test), or the entry point changed since."""
    try:
        record = json.loads(current_path().read_text(encoding="utf-8"))
        entry, office, replaced = Path(record["entry"]), Path(record["office"]), [Path(p) for p in record["replaced"]]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    mine = _runtime_dir(Path(python))
    if mine == _runtime_dir(office) or mine not in map(_runtime_dir, replaced) or launcher_target(entry) != office:
        return None
    return str(Path(os.path.realpath(office)).with_name("python.exe" if portable.IS_WINDOWS else "python"))


def _prune(keep: set[Path]) -> list[Path]:
    """Remove install roots other than `keep`, those a registered runtime still points into and those in use now."""
    base = install_roots()
    if not base.is_dir():
        return []
    running = _running_roots(base)
    if running is None:
        return []  # a later update removes them
    keep = {*keep, *running}
    keep = {Path(os.path.normpath(k)) for k in keep} | _protected_roots()
    removed = []
    for root in sorted(base.iterdir()):
        if root.is_dir() and not root.is_symlink() and Path(os.path.normpath(root)) not in keep:
            portable.rmtree(root, ignore_errors=True)
            removed.append(root)
    return removed


def atomic_install(uv: str, spec: str, *, editable: bool = False) -> tuple[Path, Path, list[Path]]:
    """Build `spec` into a fresh install root, verify it, then swap the PATH entry point to it (#1679).

    `uv tool install --force` deletes the tool environment and its `office` link before it rebuilds them, so every
    hook that fires meanwhile gets "command not found". Here uv builds into a root nothing runs from yet; the entry point
    changes only by one rename (a launcher file, see `_swap`), after the new `office --version` exits 0. A failed build or check removes the new root
    and leaves the live install as it was. Returns (new root, entry point, pruned roots)."""
    with _update_lock():
        return _atomic_install_locked(uv, spec, editable=editable)


def _atomic_install_locked(uv: str, spec: str, *, editable: bool) -> tuple[Path, Path, list[Path]]:
    entry = _entry_point(uv)  # read under the lock: a concurrent update may just have swapped it
    current = launcher_target(entry) or (Path(os.path.realpath(entry)) if os.path.lexists(entry) else None)
    previous = _root_of(current) if current else None
    root, new = _build_root(uv, spec, editable=editable)
    _record_current(entry, new, current)  # before the swap: `replaced_by` waits until the entry point really runs `new`
    _swap(entry, new)
    return root, entry, _prune({root, *([previous] if previous else [])})


def _build_root(uv: str, spec: str, *, editable: bool = False) -> tuple[Path, Path]:
    """Build `spec` into a fresh install root and check that its `office --version` exits 0. Nothing runs from the
    root yet; on any failure it is removed. Returns (root, its office entry)."""
    base = install_roots()
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=f"{time.strftime('%Y%m%d%H%M%S')}-{os.getpid()}-", dir=base))
    env = {**os.environ, "UV_TOOL_DIR": str(root / "tools"), "UV_TOOL_BIN_DIR": str(root / "bin")}
    argv = [uv, "tool", "install", "--reinstall-package", "auto-office", *(["--editable"] if editable else []), spec]
    new = root / "bin" / ENTRY_NAME
    try:
        built = subprocess.run(argv, env=env)
        if built.returncode:
            raise InstallFailed(f"uv could not build the new install (exit {built.returncode}): {' '.join(argv)}")
        if not new.exists():
            raise InstallFailed(f"uv finished but wrote no {new}")
        try:
            check = subprocess.run([str(new), "--version"], capture_output=True, text=True, encoding="utf-8",
                                   timeout=VERIFY_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise InstallFailed(f"the new install did not start: {exc}") from exc
        if check.returncode:
            raise InstallFailed(f"the new install failed `office --version` (exit {check.returncode}): "
                                f"{(check.stderr or check.stdout).strip()[:300]}")
    except BaseException:
        portable.rmtree(root, ignore_errors=True)
        raise
    return root, new


_LOCK_STATE = threading.local()


@contextmanager
def _update_lock():
    """Serialize every build, swap and prune of install roots across processes (#1679 review F5): without it one
    update's prune could remove another update's root before that one swaps the entry point to it. Re-entrant within
    a thread, because `_atomic_update` holds it around the candidate build, the pull and `atomic_install`."""
    depth = getattr(_LOCK_STATE, "depth", 0)
    if depth:
        _LOCK_STATE.depth = depth + 1
        try:
            yield
        finally:
            _LOCK_STATE.depth = depth
        return
    base = install_roots()
    base.mkdir(parents=True, exist_ok=True)
    with open(base.parent / "installs.lock", "a+") as handle:
        portable.lock_exclusive(handle)
        _LOCK_STATE.depth = 1
        try:
            yield
        finally:
            _LOCK_STATE.depth = 0
            portable.unlock(handle)


def _atomic_supported(manager: str | None) -> bool:
    return manager == "uv" and not portable.IS_WINDOWS


def update(*, pull: bool = True) -> Result:
    source = _source_checkout()
    source_checkout = source is not None
    uv = shutil.which("uv")
    pipx = shutil.which("pipx")
    # Keep the active runtime under the tool manager that owns its environment.
    pipx_managed = (Path(sys.prefix) / "pipx_metadata.json").is_file()
    manager = "pipx" if pipx_managed else "uv" if uv else "pipx" if pipx else None
    executable = pipx if manager == "pipx" else uv
    if not executable:
        return Result(lines=["uv or pipx is required to update Auto Office"], exit_code=1,
                      next="install uv or pipx, then run office update")

    if source_checkout and pull:
        dirty = subprocess.run(["git", "-C", str(source), "status", "--porcelain"],
                               capture_output=True, text=True, encoding="utf-8")
        if dirty.returncode:
            return Result(lines=["could not inspect the Auto Office checkout", dirty.stderr.strip()], exit_code=1,
                          next="resolve the git error, then run office update")
        if dirty.stdout.strip():
            return Result(lines=["Auto Office checkout has uncommitted changes; update stopped"], exit_code=1,
                          next="commit or stash those changes, then run office update")
        if _atomic_supported(manager):
            # The checkout moves only once the new code has built and started (#1679 review F3).
            return _atomic_update(executable, source,
                                  f"updated Auto Office source at {source} from its upstream and reinstalled it with {manager}",
                                  pull=True)
        pull = subprocess.run(["git", "-C", str(source), "pull", "--ff-only"],
                              capture_output=True, text=True, encoding="utf-8")
        if pull.returncode:
            return Result(lines=["could not pull the latest Auto Office checkout", pull.stderr.strip()], exit_code=1,
                          next="resolve the git error, then run office update")
        origin = f"pulled Auto Office source at {source} and reinstalled it with {manager}"
    elif source_checkout:
        origin = f"reinstalled Auto Office from {source} as it is (no pull) with {manager}"
    else:
        origin = f"upgraded the auto-office tool from GitHub with {manager}"

    if _atomic_supported(manager):
        return _atomic_update(executable, source, origin)
    # Ensure hook integration and the runtime registry point at the updated CLI.
    try:
        if source_checkout:
            extra = "[visual]" if importlib.util.find_spec("playwright") is not None else ""
            spec = f"auto-office{extra} @ {source.as_uri()}"
            # Refresh only auto-office: --reinstall implies a full cache refresh and --no-cache
            # re-downloads every dependency (playwright included), so neither is used here.
            install_command = ([executable, "install", "--force", spec] if manager == "pipx" else
                               [executable, "tool", "install", "--force", "--reinstall-package", "auto-office", spec])
            _run(install_command)
        elif manager == "pipx":
            _run([executable, "upgrade", "auto-office"])
        else:
            _run([executable, "tool", "upgrade", "auto-office"])
        _run(["office", "install"])
        _run(["office", "doctor"])
    except subprocess.CalledProcessError as exc:
        return Result(lines=[origin, f"update follow-up command failed with exit code {exc.returncode}: {exc.cmd}"],
                      exit_code=exc.returncode or 1,
                      next="resolve the reported install or doctor issue, then run office doctor")
    return Result(lines=[origin, "Auto Office update and installation checks completed"],
                  next="continue with office status or office start")


def _editable_install() -> bool:
    """True when the running office imports straight from its source checkout (an editable install)."""
    return (version.SOURCE_ROOT / "pyproject.toml").is_file()


def _git(source: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(source), *args], capture_output=True, text=True, encoding="utf-8")


def _upstream(source: Path) -> tuple[str, str]:
    """Fetch the checkout's upstream and return (HEAD, the commit to fast-forward to); equal when there is nothing new."""
    fetched = _git(source, "fetch", "--quiet")
    if fetched.returncode:
        raise InstallFailed(f"git fetch failed: {fetched.stderr.strip()}")
    heads = _git(source, "rev-parse", "HEAD", "@{upstream}")
    if heads.returncode:
        raise InstallFailed(f"the checkout has no upstream to update from: {heads.stderr.strip()}")
    head, upstream = heads.stdout.split()
    if head == upstream or _git(source, "merge-base", "--is-ancestor", upstream, head).returncode == 0:
        return head, head  # up to date, or only local commits ahead
    if _git(source, "merge-base", "--is-ancestor", head, upstream).returncode:
        raise InstallFailed("the checkout has diverged from its upstream and cannot fast-forward")
    return head, upstream


def _verify_candidate(uv: str, source: Path, rev: str, spec_for, *, editable: bool) -> None:
    """Build `rev` from a detached worktree into a throwaway root and start it. An editable install imports from the
    checkout itself, so the checkout may not move until the new code is known to build and run."""
    base = paths.data_home() / "update-candidates"
    base.mkdir(parents=True, exist_ok=True)
    candidate = Path(tempfile.mkdtemp(prefix=f"{rev[:12]}-", dir=base))
    added = _git(source, "worktree", "add", "--detach", str(candidate), rev)
    try:
        if added.returncode:
            raise InstallFailed(f"could not check out {rev[:12]} to build it: {added.stderr.strip()}")
        root, _ = _build_root(uv, spec_for(candidate), editable=editable)
        portable.rmtree(root, ignore_errors=True)
    finally:
        _git(source, "worktree", "remove", "--force", str(candidate))
        portable.rmtree(candidate, ignore_errors=True)
        _git(source, "worktree", "prune")


def _atomic_update(uv: str, source: Path | None, origin: str, *, pull: bool = False) -> Result:
    with _update_lock():
        return _atomic_update_locked(uv, source, origin, pull=pull)


def _atomic_update_locked(uv: str, source: Path | None, origin: str, *, pull: bool) -> Result:
    extra = "[visual]" if importlib.util.find_spec("playwright") is not None else ""
    editable = source is not None and _editable_install()

    def spec_for(path: Path | None) -> str:
        if editable:
            return f"{path}{extra}"
        return f"auto-office{extra} @ {path.as_uri() if path else GITHUB_SPEC}"

    head = None
    if pull and source is not None:
        try:
            head, target = _upstream(source)
            if target != head:
                if editable:
                    _verify_candidate(uv, source, target, spec_for, editable=True)
                moved = _git(source, "merge", "--ff-only", "--quiet", target)
                if moved.returncode:
                    raise InstallFailed(f"could not fast-forward the checkout: {moved.stderr.strip()}")
            else:
                head = None  # nothing moved, so nothing to put back
        except (InstallFailed, OSError, subprocess.SubprocessError) as exc:
            return Result(lines=[origin, f"update stopped before the pull; the checkout and the installed office are "
                                         f"unchanged: {exc}"],
                          exit_code=1, next="resolve the reported error, then run office update again")
    try:
        root, entry, pruned = atomic_install(uv, spec_for(source), editable=editable)
    except (InstallFailed, OSError, subprocess.SubprocessError) as exc:
        lines = [origin, f"update stopped before the swap; the installed office is unchanged: {exc}"]
        if head:
            back = _git(source, "reset", "--keep", "--quiet", head)
            lines.append(f"the checkout is back at {head[:12]}" if back.returncode == 0 else
                         f"could not move the checkout back to {head[:12]}: {back.stderr.strip()}")
        return Result(lines=lines, exit_code=1, next="resolve the reported build error, then run office update again")
    lines = [origin, f"installed into {root} and switched {entry} to it in one rename"]
    if pruned:
        lines.append(f"removed {len(pruned)} older install root(s): {', '.join(p.name for p in pruned)}")
    try:
        _run([str(entry), "install"])
        _run([str(entry), "doctor"])
    except subprocess.CalledProcessError as exc:
        return Result(lines=[*lines, f"update follow-up command failed with exit code {exc.returncode}: {exc.cmd}"],
                      exit_code=exc.returncode or 1,
                      next="resolve the reported install or doctor issue, then run office doctor")
    return Result(lines=[*lines, "Auto Office update and installation checks completed"],
                  next="continue with office status or office start")
