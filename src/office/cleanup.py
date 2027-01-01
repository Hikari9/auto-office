"""Recoverable, ownership-fenced cleanup of Office worktrees.

No directory name alone grants deletion authority. Worktree ownership must
come from a run record, its managed root, or a recorded checkout, and Git must
confirm registration and repository identity. Remote recovery is checked at
execution time, not inferred from a successful land command.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from datetime import datetime, timezone

from office import db, paths, portable, state, pycache_cleanup
from office.result import Result
from office.state import Refused
from office.util import now_iso, pid_alive, short



def clip(text: str, limit: int = 600) -> str:
    """Shorten a reason from the middle: the head names the path, the tail
    usually carries why (a failed archive), so both survive a long path."""
    if len(text) <= limit:
        return text
    keep = (limit - 3) // 2
    return text[:keep] + "..." + text[-keep:]

def _git(repo: Path, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Output keeps its exact bytes: a patch can hold any encoding and any line ending, and `_bytes` gives them back."""
    proc = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True,
                          timeout=45, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})})
    return subprocess.CompletedProcess(proc.args, proc.returncode, proc.stdout.decode("utf-8", "surrogateescape"),
                                       proc.stderr.decode("utf-8", "replace"))


def _bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


@contextlib.contextmanager
def _lock(run: dict):
    root = paths.state_home() / "cleanup-locks"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / (run["id"] + ".lock")).open("a") as fd:
        try:
            portable.lock_exclusive(fd, blocking=False)
        except OSError as exc:
            raise Refused("cleanup-running", f"cleanup for {short(run['id'])} is running",
                          preserved="all worktrees", next_step="retry office close --run " + short(run["id"])) from exc
        try:
            yield
        finally:
            portable.unlock(fd)


def _gc_lock_file(name: str = "gc.lock"):
    root = paths.state_home() / "cleanup-locks"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return (root / name).open("a")


@contextlib.contextmanager
def _gc_mark():
    """Show closes that an office gc is running (#1823). Shared, so one gc never waits for another. The lock ends with
    its process: a gc that died holds nobody back."""
    with _gc_lock_file() as fd:
        portable.lock_shared(fd)
        try:
            yield
        finally:
            portable.unlock(fd)


def _gc_running() -> bool:
    with _gc_lock_file() as fd:
        try:
            portable.lock_exclusive(fd, blocking=False)
        except BlockingIOError:
            return True
        portable.unlock(fd)
        return False


@contextlib.contextmanager
def _close_pass():
    """Let one close at a time sweep the older runs (#1823). Yields what sweeps them now, or None when this close may."""
    with _gc_lock_file("close-gc.lock") as fd:
        try:
            portable.lock_exclusive(fd, blocking=False)
        except BlockingIOError:
            yield "another office close is sweeping"
            return
        try:
            yield "another office gc is running" if _gc_running() else None
        finally:
            portable.unlock(fd)


def _registered(repo: Path) -> dict[Path, dict]:
    proc = _git(repo, "worktree", "list", "--porcelain")
    if proc.returncode:
        raise OSError("cannot list Git worktrees: " + proc.stderr.strip()[:160])
    result = {}
    for stanza in proc.stdout.strip().split("\n\n"):
        info = {}
        for line in stanza.splitlines():
            key, _, value = line.partition(" ")
            if key == "worktree":
                info["path"] = Path(value).absolute()
            elif key in ("locked", "prunable", "detached", "branch", "HEAD"):
                info[key] = value or True
        if "path" in info:
            result[info.pop("path")] = info
    return result


def _candidates(con, run: dict, registered: dict[Path, dict]) -> list[Path]:
    """Discover current, recorded legacy, convergence and deployment locations."""
    root = paths.worktrees_dir() / run["id"][:8]
    found = set()
    if root.is_dir():
        found.update(p.absolute() for p in root.iterdir()
                     if p.is_dir() and ((p / ".git").exists() or p.absolute() in registered))
    # Older Office versions wrote dispatch worktrees outside the modern root.
    for row in con.execute("SELECT worktree FROM dispatches WHERE run_id=? AND worktree IS NOT NULL", (run["id"],)):
        if row["worktree"]:
            candidate = Path(row["worktree"]).expanduser().absolute()
            if candidate.is_dir() or candidate in registered:
                found.add(candidate)
    from office import deploy_artifacts
    found.update(p.absolute() for p in deploy_artifacts.checkouts(run))
    # Detached review/check/convergence checkouts live beside deploy ones
    # under the run directory; a crash before their finally-removal leaves
    # them registered there. Plain non-worktree debris is not Office's to move.
    checkouts = paths.run_dir(run["id"]) / "checkouts"
    if checkouts.is_dir() and checkouts.resolve().is_relative_to(paths.state_home()):
        found.update(p.absolute() for p in checkouts.iterdir()
                     if p.is_dir() and not p.name.startswith(".")
                     and ((p / ".git").exists() or p.absolute() in registered))
    # Git still registers paths whose .git file or original directory is gone.
    found.update(p for p in registered if p.is_relative_to(root.absolute()))
    return sorted(found)


SIZE_CACHE_TTL_S = 3 * 86400.0  # an unchanged tree is trusted this long; deep-only growth waits for it
_SIZE_CACHES: dict[str, dict] = {}  # size-cache.json contents per state home, read once per process


class Measured(int):
    """Bytes under a tree. `exact` is False when the measurement gave up (a
    du that outlived its timeout), so the number is a lower bound, not a fact."""
    exact: bool = True

    def __new__(cls, value: int, exact: bool = True):
        self = super().__new__(cls, value)
        self.exact = exact
        return self


def _all_exact(*sizes) -> bool:
    return all(getattr(s, "exact", True) for s in sizes)


def _signature(directory: Path) -> str | None:
    """A cheap change signal: the directory's and its immediate entries' names,
    sizes and mtimes. One scandir, no recursion. Deep-only edits do not show in
    it, which SIZE_CACHE_TTL_S bounds. None when it cannot be read."""
    import hashlib
    try:
        info = directory.lstat()
        digest = hashlib.sha1(f"{info.st_ino}:{info.st_mtime_ns}".encode())
        with os.scandir(directory) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                st = entry.stat(follow_symlinks=False)
                digest.update(f"|{entry.name}:{st.st_size}:{st.st_mtime_ns}".encode())
        return digest.hexdigest()
    except OSError:
        return None


def _size_cache() -> tuple[Path, dict]:
    path = paths.state_home() / "size-cache.json"
    cache = _SIZE_CACHES.get(str(path))
    if cache is None:
        try:
            loaded = json.loads(path.read_text())
            cache = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            cache = {}
        _SIZE_CACHES[str(path)] = cache
    return path, cache


def _cached_size(directory: Path, signature: str | None) -> int | None:
    import time
    entry = _size_cache()[1].get(str(directory))
    if (signature is None or not isinstance(entry, dict) or entry.get("sig") != signature
            or not isinstance(entry.get("bytes"), int) or not isinstance(entry.get("at"), (int, float))
            or not 0 <= time.time() - entry["at"] < SIZE_CACHE_TTL_S):
        return None
    return entry["bytes"]


def _remember_size(directory: Path, signature: str | None, size: int) -> None:
    """Persist a finished measurement so the next process does not rescan an
    unchanged tree. Best effort: a cache that cannot be written is just slower."""
    import time
    if signature is None:
        return
    path, cache = _size_cache()
    cache[str(directory)] = {"sig": signature, "bytes": int(size), "at": time.time()}
    for key in [k for k in cache if not Path(k).exists()]:
        del cache[key]
    try:
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(cache))
        os.replace(tmp, path)
    except OSError:
        pass


def _measure(directory: Path, timeout: float) -> Measured:
    """One du (or, when du is unusable, one walk). A du that outlives `timeout`
    is a lower bound of 0, flagged inexact, never a second unbounded walk."""
    try:
        proc = subprocess.run(["du", "-sk", str(directory)], capture_output=True, text=True, timeout=timeout)
        first = proc.stdout.split()[:1]
        if proc.returncode == 0 and first and first[0].isdigit():
            return Measured(int(first[0]) * 1024)
    except subprocess.TimeoutExpired:
        return Measured(0, exact=False)
    except (OSError, subprocess.SubprocessError):
        pass
    total = 0
    for root, _dirs, files in os.walk(directory, followlinks=False):
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except OSError:
                pass
    return Measured(total)


def _worktrees_root_size(root: Path, timeout: float) -> Measured:
    """The worktrees root is the sum of its run directories, each measured and
    cached on its own: a run added or removed re-measures only itself. One
    shared deadline bounds the whole pass; what it did not reach makes the total
    a lower bound."""
    import time
    start, total, exact = time.monotonic(), 0, True
    for child in sorted(root.iterdir()):
        try:
            if child.is_symlink() or not child.is_dir():
                info = child.lstat()
                total += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size  # Windows has none
                continue
        except OSError:
            continue
        left = timeout - (time.monotonic() - start)
        if left <= 0:
            exact = False
            break
        part = _size(child, timeout=left)
        total += part
        exact = exact and _all_exact(part)
    return Measured(total, exact)


def _size(directory: Path, *, timeout: float = 900.0) -> int:
    """Bytes under a directory (a `Measured`: `.exact` is False when du gave
    up and the figure is only a lower bound). du is far faster than a Python
    walk over node_modules-sized trees (#1387).

    Callers that reran this over the same unchanged trees on every pass (the
    daily `office gc --max-gb` launchd job, gc --dry-run, cleanup previews, the
    update prompt, prune) hit a persisted cache keyed by path and a cheap
    change signal, so an unchanged tree is not rescanned (#1460)."""
    if not directory.exists():
        return Measured(0)
    if directory == paths.worktrees_dir():
        return _worktrees_root_size(directory, timeout)
    signature = _signature(directory)
    cached = _cached_size(directory, signature)
    if cached is not None:
        return Measured(cached)
    size = _measure(directory, timeout)
    if size.exact:
        _remember_size(directory, signature, size)
    return size


def _cached_tips(run: dict, cache: dict | None, *, refresh: bool) -> list[str]:
    """Origin tips once per repository per pass (#1387): a gc over hundreds of
    runs of one repository runs one fetch and one ls-remote, not one per run."""
    key = str(run.get("git_common_dir") or run["repo_root"])
    if cache is not None and key in cache:
        return cache[key]
    tips = _remote_tips(Path(run["repo_root"]), refresh=refresh)
    if cache is not None:
        cache[key] = tips
    return tips


def _remote_tips(repo: Path, *, refresh: bool = False) -> list[str]:
    """Prove live origin tips by SHA without mutating a dry-run checkout.

    Apply may fetch object data; previews only inspect refs and local objects.
    A remote tip we have not fetched does not count as recovery evidence.
    """
    if refresh and _git(repo, "fetch", "-q", "origin").returncode:
        return []
    live = _git(repo, "ls-remote", "--heads", "origin")
    if live.returncode:
        return []
    tips = []
    for line in live.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].startswith("refs/heads/"):
            continue
        sha = parts[0]
        if _git(repo, "cat-file", "-e", sha + "^{commit}").returncode == 0:
            tips.append(sha)
    return tips


def _has_online_counterpart(repo: Path, head: str, tips: list[str]) -> bool:
    # An identical tree (such as a squash merge) does NOT preserve locally
    # unique commit identity or history. Require the actual commit to exist
    # in reachable online history. False negatives preserve data.
    return any(_git(repo, "merge-base", "--is-ancestor", head, tip).returncode == 0
               for tip in tips)


def _base_ref(repo: Path) -> str | None:
    """The default branch's remote-tracking ref (origin/HEAD, else main, else master)."""
    head = _git(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    names = [head.stdout.strip()] if head.returncode == 0 and head.stdout.strip() else []
    for name in names + ["refs/remotes/origin/main", "refs/remotes/origin/master"]:
        if _git(repo, "rev-parse", "--verify", "--quiet", name + "^{commit}").returncode == 0:
            return name
    return None


def _live_base(repo: Path, tips: list[str]) -> str | None:
    """The default branch ref, only when its local SHA is a live origin tip.

    A stale or unverifiable remote-tracking ref proves nothing about what the
    online default branch holds now, so content proofs need a live tip.
    """
    base = _base_ref(repo)
    if not base:
        return None
    sha = _git(repo, "rev-parse", base + "^{commit}")
    return base if sha.returncode == 0 and sha.stdout.strip() in tips else None


def _patch_ids(repo: Path, patch_text: str) -> list[str]:
    if not patch_text.strip():
        return []
    proc = subprocess.run(["git", "-C", str(repo), "patch-id", "--stable"], input=_bytes(patch_text),
                          capture_output=True, timeout=120)
    return [line.split()[0].decode() for line in proc.stdout.splitlines() if line.split()] if proc.returncode == 0 else []


BASE_SCAN = 2000  # default-branch commits since the merge-base searched for a content match


_BASE_IDS: dict[tuple[str, str, str], set[str]] = {}  # (repo, merge-base, base tip) -> patch ids, per process


def _merged_by_content(repo: Path, head: str, base: str) -> str | None:
    """Squash-aware: HEAD's work is on `base` by content or by patch."""
    mb = _git(repo, "merge-base", base, head)
    if mb.returncode or not mb.stdout.strip():
        return None
    mb = mb.stdout.strip()
    commits = _git(repo, "rev-list", "--no-merges", f"{mb}..{head}").stdout.split()
    # Every path HEAD changed holds HEAD's exact content on the default branch
    # tip: the work is there however it was squashed or composed. Nothing would
    # be lost. Plain git diff, so it holds on any git version (merge-tree
    # --write-tree below needs git 2.38+; Apple Git 2.37 lacks it).
    changed = _git(repo, "diff", "--name-only", "--no-renames", "-z", mb, head)
    if changed.returncode:
        return None  # an unread diff proves nothing, even with partial output
    touched = [p for p in changed.stdout.split("\0") if p]
    if touched and len(touched) <= 5000 and \
            _git(repo, "diff", "--quiet", "--no-renames", head, base, "--", *touched).returncode == 0:
        return "its changed files match the default branch"
    if not commits and not touched:
        # Only merge commits and the same tree as the merge-base: merging it
        # into the default branch changes nothing.
        return "merging it into the default branch changes nothing"
    if not commits:
        # Only merge commits beyond the base (a composed convergence or
        # integration branch): merged when merging it into base changes nothing.
        # merge-tree --write-tree writes tree objects: send them to a throwaway
        # object directory so a dry run (or any proof) never touches the repo.
        import tempfile
        objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.strip()
        with tempfile.TemporaryDirectory(prefix="office-gc-") as scratch:
            tree = subprocess.run(["git", "-C", str(repo), "merge-tree", "--write-tree", base, head],
                                  capture_output=True, text=True, timeout=45,
                                  env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OBJECT_DIRECTORY": scratch,
                                       "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects})
        base_tree = _git(repo, "rev-parse", base + "^{tree}").stdout.strip()
        if tree.returncode == 0 and tree.stdout.split()[:1] == [base_tree]:
            return "merging it into the default branch changes nothing"
        return None
    tip = _git(repo, "rev-parse", base + "^{commit}").stdout.strip()
    key = (str(repo), mb, tip)
    if key not in _BASE_IDS:
        base_log = _git(repo, "log", "-p", "--no-merges", f"--max-count={BASE_SCAN}", f"{mb}..{tip}")
        _BASE_IDS[key] = set(_patch_ids(repo, base_log.stdout)) if base_log.returncode == 0 else set()
    base_ids = _BASE_IDS[key]
    squash = _patch_ids(repo, _git(repo, "diff", mb, head).stdout)
    if squash and squash[0] in base_ids:
        return "squash-merged into the default branch (patch match)"
    # Merge commits can carry conflict-resolution content no single commit
    # patch shows; the per-commit proof is only for linear branches.
    merges = _git(repo, "rev-list", "--merges", f"{mb}..{head}").stdout.split()
    if not merges:
        each = _patch_ids(repo, _git(repo, "log", "-p", "--no-merges", f"{mb}..{head}").stdout)
        if base_ids and len(each) == len(commits) and all(pid in base_ids for pid in each):
            return "every commit's patch is on the default branch"
    return None


def _pr_merged(repo: Path, branch: str | None, head: str, base_branch: str | None) -> bool:
    """GitHub says a PR from this exact commit MERGED into the default branch. Any failure is unproven."""
    if not branch or not base_branch or not shutil.which("gh"):
        return False
    try:
        proc = subprocess.run(["gh", "pr", "list", "--head", branch, "--base", base_branch, "--state", "merged",
                               "--json", "number,headRefOid,baseRefName", "--limit", "5"],
                              cwd=str(repo), capture_output=True, text=True, timeout=20)
        data = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return isinstance(data, list) and any(isinstance(pr, dict) and pr.get("headRefOid") == head
                                          and pr.get("baseRefName") == base_branch for pr in data)


def merge_proof(repo: Path, head: str, tips: list[str], base: str | None, branch: str | None = None,
                *, landed: bool = False) -> str | None:
    """Why HEAD's work is merged (or, for a landed run, superseded and online), else None.

    Merged means on the live default branch: by ancestry, by patch or title
    (squash merges), or a merged PR whose head is this commit. A landed run's
    other commits (integration, review and check checkouts) are superseded by
    the landing and removable once the commit itself is reachable online.
    """
    if base:
        tip = _git(repo, "rev-parse", base + "^{commit}").stdout.strip()
        if tip and _git(repo, "merge-base", "--is-ancestor", head, tip).returncode == 0:
            return "reachable from the default branch"
    if landed and _has_online_counterpart(repo, head, tips):
        return "superseded by the landing; commit reachable online"
    if base and (why := _merged_by_content(repo, head, base)):
        return why
    base_branch = base.removeprefix("refs/remotes/origin/") if base else None
    if tips and _pr_merged(repo, branch.removeprefix("refs/heads/") if branch else None, head, base_branch):
        return "its PR merged on GitHub"
    return None


_PANES: list = [0.0, None]  # [monotonic time, answer]: one herdr call per few seconds, not per worktree


def _live_pane_cwds() -> set[Path] | None:
    """Every live Herdr pane's cwd; None when Herdr is installed but cannot answer."""
    import time
    if _PANES[1] is not None and time.monotonic() - _PANES[0] < 3:
        return set(_PANES[1])
    answer = _query_pane_cwds()
    _PANES[:] = [time.monotonic(), answer]
    return answer


def _query_pane_cwds() -> set[Path] | None:
    if not shutil.which("herdr"):
        return set()
    try:
        proc = subprocess.run(["herdr", "pane", "list"], capture_output=True, text=True, timeout=10)
        start = proc.stdout.find("{")
        data = json.loads(proc.stdout[start:]) if start >= 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    panes = (data.get("result") or {}).get("panes") if isinstance(data, dict) else None
    if proc.returncode or not isinstance(panes, list):
        return None
    cwds = set()
    for pane in panes:
        values = [pane.get(key) for key in ("cwd", "foreground_cwd")] if isinstance(pane, dict) else []
        values = [v for v in values if isinstance(v, str) and v]
        if not values:
            return None  # a pane with no known cwd could be anywhere: fail closed
        cwds.update(Path(v).absolute() for v in values)
    return cwds


def _pane_cwd_blocker(wt: Path) -> str | None:
    cwds = _live_pane_cwds()
    if cwds is None:
        return "Herdr pane list unavailable; live pane cwds unverified"
    targets = {wt.absolute(), wt.resolve()}
    for cwd in cwds:
        for c in {cwd, cwd.resolve()}:
            if any(c == t or c.is_relative_to(t) for t in targets):
                return f"live Herdr pane cwd {cwd}"
    return None


def patch_dir(run: dict) -> Path:
    """Outside the run directory, so office prune never deletes saved work."""
    return paths.state_home() / "worktree-patches" / run["id"][:8]


def untracked_dir(run: dict) -> Path:
    """Untracked and ignored files of removed run worktrees, beside their patches.
    Deploy checkouts keep their rollback output under deploy-artifacts/."""
    return patch_dir(run) / "untracked"


def _save_full_diff(repo: Path, target: Path, head: str, base: str | None) -> None:
    """format-patch omits merge commits; a full diff from the merge-base keeps
    conflict-resolution content too. Written once, beside the .patch."""
    out = target.with_suffix(".diff")
    if out.is_file() and out.stat().st_size:
        return
    mb = _git(repo, "merge-base", base, head) if base else None
    if mb is not None and mb.returncode == 0 and mb.stdout.strip():
        full = _git(repo, "diff", "--binary", mb.stdout.strip(), head)
        if full.returncode == 0 and full.stdout:
            tmp = target.with_suffix(".diff.tmp")
            tmp.write_bytes(_bytes(full.stdout))
            tmp.replace(out)


def _wip_diff(wt: Path) -> str:
    """Tracked edits (staged and unstaged) against HEAD, binary-safe."""
    proc = _git(wt, "diff", "--binary", "HEAD", "--")
    if proc.returncode:
        raise OSError("cannot read tracked edits: " + proc.stderr.strip()[:160])
    return proc.stdout


def _digest(text: str) -> str:
    import hashlib
    return hashlib.sha256(_bytes(text)).hexdigest()


def save_work(run: dict, wt: Path, facts: dict, base: str | None) -> list[str]:
    """Everything Git holds that removal would drop: the commits as a .patch
    plus a full .diff, and uncommitted tracked edits as a .wip.diff. Untracked
    and ignored files go to the deploy-artifacts archive separately."""
    saved = [str(save_patch(run, wt, facts["head"], base))]
    # A .patch omits merge commits, and a detached HEAD's commits become
    # unreachable once its worktree goes: pin HEAD under a ref office prune
    # never deletes, so the exact commits stay recoverable.
    ref = f"refs/office-saved/{run['id'][:8]}/{wt.name.replace('/', '_')}-{facts['head'][:12]}"
    pin_ref(Path(run["repo_root"]), ref, facts["head"])
    if facts.get("wip"):
        target = patch_dir(run) / f"{wt.name.replace('/', '_')}-{facts['head'][:12]}.wip-{facts['wip'][:12]}.diff"
        if not (target.is_file() and target.stat().st_size):
            text = _wip_diff(wt)
            if _digest(text) != facts["wip"]:
                raise OSError("tracked edits changed while saving; retry when writers have stopped")
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(_bytes(text))
            tmp.replace(target)
        saved.append(str(target))
    return saved


def pin_ref(repo: Path, ref: str, head: str) -> None:
    pin = _git(repo, "update-ref", ref, head)
    if pin.returncode:
        raise OSError(f"cannot pin {head[:12]} under {ref}: " + pin.stderr.strip()[:160])


def save_patch(run: dict, wt: Path, head: str, base: str | None, *, label: str | None = None) -> Path:
    """Save HEAD's commits beyond the default branch (else beyond every remote ref) as a .patch."""
    return write_patch(Path(run["repo_root"]), patch_dir(run), wt, head, base, label=label)


def write_patch(repo: Path, root: Path, wt: Path, head: str, base: str | None, *, label: str | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = (label or wt.name).replace("/", "_")
    target = root / f"{name}-{head[:12]}.patch"
    base = base or _base_ref(repo)
    if target.is_file() and target.stat().st_size:
        _save_full_diff(repo, target, head, base)
        return target
    if base:
        proc = _git(repo, "format-patch", "--stdout", f"{base}..{head}")
    else:
        own = _git(repo, "rev-list", "--reverse", head, "--not", "--remotes").stdout.split()
        first = own[0] if own else None
        if first and _git(repo, "rev-parse", "--verify", "--quiet", first + "^").returncode == 0:
            proc = _git(repo, "format-patch", "--stdout", f"{first}^..{head}")
        elif first:
            proc = _git(repo, "format-patch", "--stdout", "--root", head)
        else:
            proc = subprocess.CompletedProcess([], 0, "", "")
    if proc.returncode:
        raise OSError("cannot save patch: " + proc.stderr.strip()[:160])
    body = proc.stdout or f"# {wt} HEAD {head}: no commits beyond {base or 'the remotes'}\n"
    _save_full_diff(repo, target, head, base)
    tmp = target.with_suffix(".patch.tmp")
    tmp.write_bytes(_bytes(body))
    tmp.replace(target)
    return target


def _herdr_blocker(con, run: dict, wt: Path) -> str | None:
    rows = list(con.execute(
        "SELECT id, pane_id, pid, status FROM dispatches WHERE run_id=? AND worktree=?",
        (run["id"], str(wt))))
    # A completed dispatch's supervisor PID may be reused (or be a shared
    # fixture launcher). Only an unfinished/cancelled dispatch can still own a
    # writer; terminal-accepted dispatches have passed the lifecycle gate.
    if any(r["pid"] and r["status"] in ("launching", "running", "cancelled")
           and pid_alive(r["pid"]) for r in rows):
        return "live Office agent process"
    panes = [r["pane_id"] for r in rows if r["pane_id"]]
    if panes and not shutil.which("herdr"):
        # No API to prove that a retained pane is no longer attached.
        return "Herdr cannot be queried for recorded pane"
    for pane in panes:
        try:
            p = subprocess.run(["herdr", "pane", "get", pane], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return f"Herdr pane {pane} liveness unknown"

        def answer(text: str) -> dict | None:
            start = text.find("{")
            try:
                payload = json.loads(text[start:]) if start >= 0 else None
            except ValueError:
                return None
            return payload if isinstance(payload, dict) else None

        # A present pane answers on stdout, a missing one on stderr. Only
        # herdr's structured not-found answer proves detachment; a busy,
        # unreachable or unexpectedly formatted pane may still hold open file
        # handles, regardless of its current shell cwd.
        payload = answer(p.stdout) or answer(p.stderr)
        error = payload.get("error") if isinstance(payload, dict) else None
        if not (isinstance(error, dict) and error.get("code") == "pane_not_found"):
            return f"Herdr pane {pane} still present or unverified"
    return None


UNMERGED = "commit not proven recoverable from current online origin: unmerged commits"
NO_ORIGIN = "commit not proven recoverable from current online origin (origin unreachable)"
TRACKED = "local tracked edits"
# Work Office saves (patch, diffs, untracked archive) and then removes (#1393).
# Every other _safe_candidate reason is a hard blocker that keeps the worktree.
SAVE_THEN_REMOVE = (UNMERGED, NO_ORIGIN, TRACKED)
NOT_REGISTERED = "not registered as a Git worktree"
GONE_REASON = "repository is gone, so this folder cannot be verified"


def _active_run_blocker(con, run: dict, wt: Path) -> str | None:
    """A worktree another active run records or uses as its repository."""
    if con.execute("SELECT 1 FROM dispatches d JOIN runs r ON r.id=d.run_id "
                   "WHERE d.worktree=? AND r.id<>? AND r.phase NOT IN ('closed','abandoned') LIMIT 1",
                   (str(wt), run["id"])).fetchone():
        return "checkout is in use by a different active run"
    if con.execute("SELECT 1 FROM runs WHERE repo_root=? AND id<>? "
                   "AND phase NOT IN ('closed','abandoned') LIMIT 1",
                   (str(wt), run["id"])).fetchone():
        return "checkout is a different active run's repository"
    return None


def _landed(run: dict) -> bool:
    return (run.get("landing") or {}).get("status") in ("landed", "landed-externally")


def _registration_blocker(info: dict, wt: Path, common: Path) -> str | None:
    if "locked" in info:
        return "Git worktree is locked"
    if "prunable" in info:
        return "Git worktree registration is prunable; requires repair"
    identity = _git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if identity.returncode or Path(identity.stdout.strip()).resolve() != common.resolve():
        return "Git repository identity mismatch"
    return None


def _tracked_edits(wt: Path, env: dict | None = None) -> bool:
    """Staged or unstaged edits of tracked files; a diff Git cannot read counts as edits."""
    staged = _git(wt, "diff", "--quiet", "--cached", "HEAD", "--", env=env)
    unstaged = _git(wt, "diff", "--quiet", "HEAD", "--", env=env)
    return bool(staged.returncode or unstaged.returncode)


def _safe_candidate(con, run: dict, wt: Path, registered: dict[Path, dict],
                    tips: list[str], base: str | None = None, facts: dict | None = None) -> str | None:
    repo = Path(run["repo_root"]).absolute()
    root = (paths.worktrees_dir() / run["id"][:8]).absolute()
    state_dir = Path(run.get("state_dir") or paths.run_dir(run["id"])).absolute()
    runtime_root = paths.runtimes_dir().absolute()
    # A recorded dispatch path outside the current run root is accepted only
    # when the Git registration proves it shares the recorded repository.
    if wt.is_symlink() or wt == repo or wt == paths.primary_checkout(Path(run["git_common_dir"])).absolute():
        return "primary checkout or symlink"
    if wt == runtime_root or wt.is_relative_to(runtime_root):
        return "installed/pinned runtime"
    if not (wt.is_relative_to(root) or wt.is_relative_to(state_dir) or con.execute(
        "SELECT 1 FROM dispatches WHERE run_id=? AND worktree=?", (run["id"], str(wt))).fetchone()):
        return "no recorded Office ownership"
    if wt not in registered:
        return NOT_REGISTERED if wt.exists() else "already absent"
    info = registered[wt]
    if (blocker := _registration_blocker(info, wt, Path(run["git_common_dir"]))):
        return blocker
    if (blocker := _active_run_blocker(con, run, wt)):
        return blocker
    if (blocker := _herdr_blocker(con, run, wt)):
        return blocker
    if (blocker := _pane_cwd_blocker(wt)):
        return blocker
    head = _git(wt, "rev-parse", "HEAD")
    if head.returncode:
        return "commit not proven recoverable from current online origin (HEAD unreadable)"
    sha = head.stdout.strip()
    if _tracked_edits(wt):
        if facts is not None:
            facts.update(head=sha, proof=None, base=base, wip=_digest(_wip_diff(wt)))
        return TRACKED
    if facts is not None:
        facts["wip"] = None
    if not tips:
        if facts is not None:
            facts.update(head=sha, proof=None, base=None)
        return NO_ORIGIN
    branch = info.get("branch") if isinstance(info.get("branch"), str) else None
    proof = merge_proof(repo, sha, tips, base, branch, landed=_landed(run))
    if facts is not None:
        facts.update(head=sha, proof=proof, base=base)
    if not proof:
        return UNMERGED
    return None


def _record(con, run: dict, status: str, report: dict) -> None:
    with db.transaction(con, run["id"]):
        con.execute("INSERT INTO cleanup_runs(run_id, status, receipt_json, updated_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(run_id) DO UPDATE SET status=excluded.status, "
                    "receipt_json=excluded.receipt_json, updated_at=excluded.updated_at",
                    (run["id"], status, json.dumps(report, sort_keys=True), now_iso()))


def _eligible(con, run: dict) -> str | None:
    if not state.is_terminal(run):
        return f"run is {run['phase']} and resumable"
    if run.get("pruned_at") and run.get("prune_status") == "complete":
        return "run was already pruned"
    if not run.get("terminal_at"):
        return "terminal transition has no recorded timestamp"
    if run["phase"] == "closed" and not run.get("archive_digest"):
        return (f"close archive receipt is missing (end reason: {clip(run.get('terminal_reason') or 'none recorded', 120)}); "
                "retain until recovery")
    # A handoff or unverified close no longer keeps every worktree: each one
    # is removed only on its own merge proof (_safe_candidate), else kept.
    if con.execute("SELECT 1 FROM runs WHERE substr(id,1,8)=? AND id<>? "
                   "AND phase NOT IN ('closed','abandoned') LIMIT 1", (run["id"][:8], run["id"])).fetchone():
        return "a live run shares this run's worktree directory prefix"
    return None


def preview(con, run: dict, *, inspect: bool = False, tips_cache: dict | None = None) -> dict:
    why = _eligible(con, run)
    worktrees = []
    gone = None
    try:
        registered = _registered(Path(run["repo_root"])) if not why else {}
        worktrees = _candidates(con, run, registered) if not why else []
    except (OSError, ValueError) as exc:
        why = str(exc)
        gone = _gone_leftovers(con, run)
    landing = run.get("landing") or {}
    details = []
    if inspect and not why and worktrees:
        try:
            tips = _cached_tips(run, tips_cache, refresh=False)
            base = _live_base(Path(run["repo_root"]), tips) if tips else None
        except (OSError, subprocess.SubprocessError):
            tips, base = [], None
        for wt in worktrees:
            facts: dict = {}
            try:
                blocker = _safe_candidate(con, run, wt, registered, tips, base, facts)
                if blocker in SAVE_THEN_REMOVE:
                    # Removable after its work is saved (#1393): a dry run lists it.
                    facts["proof"] = f"{blocker}; would save a .patch first"
                    blocker = None
                modified = (datetime.fromtimestamp(wt.stat().st_mtime, tz=timezone.utc).isoformat()
                            if wt.exists() else None)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                blocker, modified = str(exc), None
            size = _size(wt)
            details.append({"path": str(wt), "modified_at": modified, "bytes": size,
                            **({} if _all_exact(size) else {"bytes_exact": False}),
                            "blocker": blocker, "proof": facts.get("proof")})
    sizes = [d["bytes"] for d in details] if details else [_size(p) for p in worktrees]
    return {
        "run_id": run["id"], "repo": run.get("repo_root"), "office_version": run.get("office_version"),
        "phase": run["phase"], "issue": landing.get("issue"),
        "pr": landing.get("pr") or landing.get("handoff"),
        "landing": landing.get("detail") or landing.get("status"),
        "terminal_at": run.get("terminal_at"),
        "worktrees": [str(p) for p in worktrees],
        "bytes": sum(sizes),
        **({} if _all_exact(*sizes) else {"bytes_exact": False}),
        "details": details, "blocker": why,
        "gone": None if gone is None else [str(p) for p in gone],
    }


def _is_deploy_checkout(run: dict, wt: Path) -> bool:
    return wt.name.startswith("deploy-") and wt.parent == (paths.run_dir(run["id"]) / "checkouts").absolute()


def _repo_gone(run: dict) -> bool:
    """True only when the recorded repository is gone for good (#1848): its folder is missing from a parent folder that
    is still there, or the path exists and Git says it is not a repository. A missing parent proves nothing: an unmounted
    volume looks the same, and any other Git failure stays kept with its reason."""
    repo = Path(run["repo_root"]).absolute()
    if not os.path.lexists(repo):
        return repo.parent.is_dir()
    probe = _git(repo, "rev-parse", "--git-dir", env={"LC_ALL": "C"})  # the message is matched in English
    return probe.returncode != 0 and "not a git repository" in probe.stderr.lower()


def _leftover_folders(con, run: dict) -> list[Path]:
    """Folders a run still holds on disk, under the ownership rule `_candidates` applies. No Git registration is needed:
    the repository is what may be gone. Office's own bookkeeping (`_integration.fenced`) is not one of them."""
    repo = Path(run["repo_root"]).absolute()
    return [p for p in _candidates(con, run, {}) if p != repo]


def _gone_leftovers(con, run: dict) -> list[Path] | None:
    """None unless the repository is proven gone (#1848). Then the folders the run still holds, which may be none. A Git
    failure that proves nothing also gives None, so its caller keeps it with its reason."""
    try:
        if not _repo_gone(run):
            return None
        return _leftover_folders(con, run)
    except (OSError, subprocess.SubprocessError):  # cannot list what it holds: nothing is proven, so keep it
        return None


def sweep(con, run: dict, *, override_decline: bool = False, refresh: bool = True,
          deadline: float | None = None, tips_cache: dict | None = None) -> dict:
    """One run only; persist independently of terminal lifecycle state."""
    with _lock(run):
        current = state.get_run(con, run["id"])
        receipt = con.execute("SELECT status FROM cleanup_runs WHERE run_id=?", (run["id"],)).fetchone()
        if receipt and receipt["status"] == "declined" and not override_decline:
            return {"removed": [], "kept": [{"path": "", "reason": "previously declined; use "
                    "office cleanup --run <id> --apply to opt in"}],
                    "branches": [], "branches_kept": [], "bytes": 0}
        if current is None:
            return {"removed": [], "kept": [{"path": "", "reason": "run is not recorded"}],
                    "branches": [], "branches_kept": [], "bytes": 0}
        reason = _eligible(con, current)
        if reason:
            report = {"removed": [], "kept": [{"path": "", "reason": reason}],
                      "branches": [], "branches_kept": [], "bytes": 0}
            _record(con, current, "deferred", report)
            return report
        _record(con, current, "in_progress", {})
        removed, kept, branch_deleted, branch_kept, bytes_reclaimed = [], [], [], [], 0
        measured = True  # False once any removed tree's size was only a lower bound
        repo = Path(current["repo_root"])
        try:
            registered = _registered(repo)
            tips = _cached_tips(current, tips_cache, refresh=refresh)
            base = _live_base(repo, tips) if tips else None
            candidates = _candidates(con, current, registered)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            candidates = []
            gone = _gone_leftovers(con, current)
            # Still a discovery failure: prune and cleanup keep skipping the run; gc reads repo_gone (#1848).
            discovery = {"path": str(repo), "reason": f"discovery failed: {exc}"}
            if gone is not None:
                discovery["repo_gone"] = True
            kept.append(discovery)
            kept.extend({"path": str(folder), "reason": GONE_REASON} for folder in gone or [])
            registered, tips, base = {}, [], None
        patches, left_out = [], []
        import time
        for wt in candidates:
            if deadline is not None and time.monotonic() > deadline:
                kept.append({"path": str(wt), "reason": "time budget reached; next close or office gc"})
                continue
            try:
                facts: dict = {}
                reason = _safe_candidate(con, current, wt, registered, tips, base, facts)
                if reason == "already absent":
                    continue
                if reason and reason not in SAVE_THEN_REMOVE:
                    kept.append({"path": str(wt), "reason": reason})
                    continue
                # Sized now: du over a cache-heavy tree can take minutes, and
                # nothing slow may sit between the last re-check and removal.
                size = _size(wt)
                saved = reason is not None or facts.get("proof") != "reachable from the default branch"
                if saved:
                    # Unmerged, unverifiable, or merged only by content, PR or
                    # landing: save the commits and tracked edits first (#1393).
                    patches.extend(save_work(current, wt, facts, base))
                from office import deploy_artifacts
                # Capture and verify nontracked and ignored files, including .env,
                # before risking any destructive Git worktree operation. A run
                # worktree's regenerable dependency and build caches are not copied:
                # they are what removal is meant to reclaim. Deploy checkouts keep
                # every file (rollback output).
                caches = not _is_deploy_checkout(current, wt)
                where = untracked_dir(current) if caches else None
                backup = deploy_artifacts.preserve_or_refuse(current, wt, skip_caches=caches, root=where)
                skipped = deploy_artifacts.left_out(wt) if caches else []
                # Re-check immediately: writers, panes or commits could change
                # while the saving was being done.
                recent = _registered(repo)
                _PANES[:] = [0.0, None]  # the destructive recheck never uses a cached pane list
                again: dict = {}
                reason = _safe_candidate(con, current, wt, recent, tips, base, again)
                if reason and (reason not in SAVE_THEN_REMOVE or not saved or again.get("head") != facts.get("head")
                               or again.get("wip") != facts.get("wip")):
                    kept.append({"path": str(wt), "reason": "changed since archive: " + reason})
                    continue
                if not reason and again.get("head") != facts.get("head"):
                    kept.append({"path": str(wt), "reason": "changed since archive: HEAD moved"})
                    continue
                # A post-archive untracked/ignored change must not go unnoticed,
                # including one that appeared after an initially empty inventory.
                after = deploy_artifacts.preserve_or_refuse(current, wt, skip_caches=caches, root=where)
                if after != backup:
                    kept.append({"path": str(wt), "reason": "local evidence changed since archive"})
                    continue
                proc = _git(repo, "worktree", "remove", "--force", str(wt))
                if proc.returncode or wt.exists():
                    kept.append({"path": str(wt), "reason": "Git refused removal: " + proc.stderr.strip()[:160]})
                else:
                    removed.append(str(wt))
                    if skipped:
                        left_out.append({"path": str(wt), "left_out": skipped})
                    bytes_reclaimed += size
                    measured = measured and _all_exact(size)
            except (OSError, ValueError, Refused, subprocess.SubprocessError) as exc:
                kept.append({"path": str(wt), "reason": clip(str(exc))})
            finally:
                # A crash after deleting some paths does not erase which ones
                # succeeded: the next invocation resumes from Git registration.
                _record(con, current, "in_progress", {"removed": removed,
                        "kept": kept, "bytes": bytes_reclaimed})
        if removed:
            _git(repo, "worktree", "prune")
        branch_deleted, branch_kept = _delete_merged_branches(current, repo, tips, base)
        report = {"removed": removed, "kept": kept, "branches": branch_deleted,
                  "branches_kept": branch_kept, "bytes": bytes_reclaimed, "patches": patches, "left_out": left_out,
                  **({} if measured else {"bytes_exact": False})}
        _record(con, current, "incomplete" if kept else "complete", report)
        return report


def _delete_merged_branches(run: dict, repo: Path, tips: list[str], base: str | None) -> tuple[list[str], list[str]]:
    """Delete local office/<run8>/* branches whose tip is merged. Never a remote branch."""
    deleted, kept = [], []
    if not tips:
        return deleted, kept
    refs = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", f"refs/heads/office/{run['id'][:8]}/")
    if refs.returncode:
        return deleted, kept
    try:
        checked_out = {info.get("branch") for info in _registered(repo).values()}
    except OSError:
        return deleted, [line.split()[0].removeprefix("refs/heads/") for line in refs.stdout.splitlines() if line]
    for line in refs.stdout.splitlines():
        ref, _, sha = line.partition(" ")
        if not ref.startswith("refs/heads/office/"):
            continue
        name = ref.removeprefix("refs/heads/")
        try:
            proof = None if ref in checked_out else merge_proof(repo, sha, tips, base, name, landed=_landed(run))
            if proof and proof != "reachable from the default branch":
                save_patch(run, Path(name), sha, base, label=name)  # deleting the ref drops its reflog
        except (OSError, subprocess.SubprocessError):
            proof = None
        # -D only after a merge proof (squash merges fail -d); the ref and SHA
        # are pinned so a branch that moved since the proof is not deleted.
        if proof and _git(repo, "update-ref", "-d", ref, sha).returncode == 0:
            deleted.append(name)
        else:
            kept.append(name)
    return deleted, kept


def older(con, *, skip_run: str | None = None, repo_common: str | None = None,
          inspect: bool = False) -> list[dict]:
    out = []
    for row in con.execute("SELECT id FROM runs WHERE office_version IS NOT NULL AND "
                           "phase IN ('closed','abandoned') AND (pruned_at IS NULL OR prune_status!='complete') "
                           "ORDER BY terminal_at DESC NULLS LAST"):
        if row["id"] == skip_run:
            continue
        run = state.get_run(con, row["id"])
        # Explicitly declined runs remain discoverable by --run, but are not
        # nagged about on every later successful close.
        receipt = con.execute("SELECT status FROM cleanup_runs WHERE run_id=?", (run["id"],)).fetchone()
        if receipt and receipt["status"] == "declined":
            continue
        if repo_common and run.get("git_common_dir") != repo_common:
            continue
        item = preview(con, run, inspect=inspect)
        if item["worktrees"]:
            out.append(item)
    return out


# Finished runs a sweep visits. `office doctor --probe-vision` records its probe as a closed row that never was a run:
# it has no worktree and no close receipt (#1824).
_SWEEPABLE = ("r.office_version IS NOT NULL AND r.phase IN ('closed','abandoned') AND r.id NOT LIKE 'doctor-%' "
              "AND (r.pruned_at IS NULL OR r.prune_status!='complete') AND (c.status IS NULL OR c.status<>'declined')")

GC_BUDGET_SECONDS = 90.0  # close-time sweep of older runs; the rest waits for the next close or office gc


def _age_days(run: dict) -> float | None:
    try:
        when = datetime.fromisoformat(str(run.get("terminal_at")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 86400


def _clear_caches(out: dict, run_ids: list[str], *, dry_run: bool) -> None:
    """Delete each run's pycache folder and count it into `out`. Takes no lock: another sweep may delete the same
    folder at the same time, and a folder it removes first is no error (#1848)."""
    for run_id in run_ids:
        try:
            count, size, error = pycache_cleanup.cleanup(run_id, dry_run=dry_run)
            out["cache_folders"] += count
            out["cache_bytes"] += size
            if error:
                out["kept"].append({"run_id": run_id, "path": "", "reason": f"pycache: {error}"})
        except Exception as exc:
            out["kept"].append({"run_id": run_id, "path": "", "reason": f"pycache: {str(exc)[:160]}"})


def _cache_ids(con, skip_run: str | None) -> list[str]:
    """Every closed or abandoned run but skip_run, whatever its age or receipts: the one cache-pass selection."""
    rows = con.execute("SELECT id FROM runs WHERE phase IN (?, ?)", state.TERMINAL_PHASES)
    return [row["id"] for row in rows if row["id"] != skip_run]


def gc(con, *, dry_run: bool = False, older_than: float | None = None, skip_run: str | None = None,
       budget: float | None = None, max_gb: float | None = None) -> dict:
    """Sweep worktrees of every terminal run, across all repos Office knows.

    Only closed or abandoned runs are visited; _safe_candidate still keeps any
    path another live run records or a live Herdr pane sits in. A dry run
    fetches nothing and writes nothing. With a `budget` this is the pass at the
    end of a close, which gives way to an office gc instead of showing as one.
    """
    with contextlib.nullcontext() if dry_run or budget is not None else _gc_mark():
        return _gc(con, dry_run=dry_run, older_than=older_than, skip_run=skip_run, budget=budget, max_gb=max_gb)


def _gc(con, *, dry_run: bool, older_than: float | None, skip_run: str | None, budget: float | None,
        max_gb: float | None) -> dict:
    import time
    start = time.monotonic()
    out = {"dry_run": dry_run, "runs": 0, "removed": [], "kept": [], "would_remove": [], "branches": [],
           "patches": [], "left_out": [], "bytes": 0, "deferred": [], "cap": None, "gone_repos": 0}
    out.update(cache_folders=0, cache_bytes=0)
    tips_cache: dict = {}
    rows = list(con.execute(
        "SELECT r.id FROM runs r LEFT JOIN cleanup_runs c ON c.run_id=r.id "
        f"WHERE {_SWEEPABLE} ORDER BY " +
        # The budgeted pass starts with the runs swept longest ago, so runs
        # that keep unmerged work do not starve the rest.
        ("(c.updated_at IS NOT NULL), c.updated_at, r.terminal_at DESC NULLS LAST" if budget is not None
         else "r.terminal_at DESC NULLS LAST")))
    receipts = {r["run_id"]: r["status"] for r in con.execute("SELECT run_id, status FROM cleanup_runs")}
    fetched: set[str] = set()
    visited: set[str] = set()
    failed: set[str] = set()
    runs = []
    for row in rows:
        if row["id"] == skip_run:
            continue
        run = state.get_run(con, row["id"])
        if older_than is not None and ((age := _age_days(run)) is None or age < older_than):
            continue
        runs.append(run)
    for run in runs:
        if budget is not None and not out.get("gc_started") and _gc_running():
            out["gc_started"] = True
        if out.get("gc_started") or (budget is not None and time.monotonic() - start > budget):
            if receipts.get(run["id"]) != "complete":
                out["deferred"].append(run["id"])
            continue
        # The budgeted close-time pass skips runs already swept clean; an
        # explicit office gc rechecks them for later leaks.
        if budget is not None and receipts.get(run["id"]) == "complete":
            continue
        out["runs"] += 1
        try:
            _gc_one(con, run, out, dry_run=dry_run, fetched=fetched, tips_cache=tips_cache,
                    deadline=start + budget if budget is not None else None)
            visited.add(run["id"])
        except Exception as exc:  # one bad run never stops the sweep or a close
            failed.add(run["id"])
            out["kept"].append({"run_id": run["id"], "path": "", "reason": f"gc error: {str(exc)[:200]}"})
    # Cache folders are their own pass over every finished run: age, receipts, prunes, the budget and a gc
    # running beside this one do not keep a run's bytecode (#1848).
    _clear_caches(out, _cache_ids(con, skip_run), dry_run=dry_run)
    if max_gb is not None:
        _cap(con, out, max_bytes=int(max_gb * 1e9), dry_run=dry_run, skip_run=skip_run, visited=visited, failed=failed,
             fetched=fetched, tips_cache=tips_cache)
    return out


def _cap(con, out: dict, *, max_bytes: int, dry_run: bool, skip_run: str | None,
         fetched: set[str], tips_cache: dict, visited: set[str] | frozenset = frozenset(),
         failed: set[str] | frozenset = frozenset()) -> None:
    """Past the size cap, sweep finished runs oldest first, at any age, until
    the worktrees root is under the cap (#1393). The same per-worktree
    eligibility applies: live panes, active runs and live agents keep theirs.
    A run this gc already swept (`visited`) has nothing more to give (#1824).
    One whose sweep `failed` gets a second try, which replaces its error line."""
    root = paths.worktrees_dir()
    total = _size(root)
    out["cap"] = {"max_bytes": max_bytes, "before": total, "after": total}
    if not _all_exact(total):
        # du did not finish: the total is a lower bound, never an exact figure.
        out["cap"]["exact"] = False
    if total <= max_bytes:
        return
    for row in con.execute(
            "SELECT r.id FROM runs r LEFT JOIN cleanup_runs c ON c.run_id=r.id "
            f"WHERE {_SWEEPABLE} ORDER BY r.terminal_at ASC NULLS FIRST, r.id ASC").fetchall():
        if total <= max_bytes:
            break
        if row["id"] == skip_run or row["id"] in visited:
            continue
        run = state.get_run(con, row["id"])
        before = out["bytes"]
        if run["id"] in failed:
            out["kept"] = [k for k in out["kept"]
                           if k["run_id"] != run["id"] or not k["reason"].startswith("gc error: ")]
        else:
            out["runs"] += 1
        try:
            _gc_one(con, run, out, dry_run=dry_run, fetched=fetched, tips_cache=tips_cache, deadline=None)
        except Exception as exc:  # one bad run never stops the cap pass
            out["kept"].append({"run_id": run["id"], "path": "", "reason": f"gc error: {str(exc)[:200]}"})
        total -= out["bytes"] - before
    out["cap"]["after"] = max(total, 0)
    if total > max_bytes:
        out["cap"]["unfinished"] = sum(_size(root / row["dir"]) for row in con.execute(
            "SELECT DISTINCT substr(id,1,8) AS dir FROM runs WHERE phase NOT IN ('closed','abandoned')").fetchall())


def _cap_verdict(cap: dict) -> str:
    if cap["after"] > cap["max_bytes"]:
        unfinished = cap.get("unfinished", 0)
        return (f" (over the cap by ~{(cap['after'] - cap['max_bytes'])/1e9:.1f} GB: unfinished runs hold ~{unfinished/1e9:.1f} GB, "
                f"finished runs and other files ~{max(cap['after'] - unfinished, 0)/1e9:.1f} GB)")
    if cap.get("exact") is False:
        return " (cap not checked: du timed out)"
    return "" if cap["after"] != cap["before"] else " (under cap)"


def _gc_one(con, run: dict, out: dict, *, dry_run: bool, fetched: set[str], deadline: float | None,
            tips_cache: dict | None = None) -> None:
    if dry_run:
        info = preview(con, run, inspect=True, tips_cache=tips_cache)
        if info["gone"] is not None:  # the repository is gone (#1848): list the folders it holds, else count the run
            if info["gone"]:
                out["kept"].extend({"run_id": run["id"], "path": p, "reason": GONE_REASON} for p in info["gone"])
            else:
                out["gone_repos"] += 1
            return
        if info["blocker"]:
            out["kept"].append({"run_id": run["id"], "path": "", "reason": info["blocker"]})
        for d in info["details"]:
            if d["blocker"] is None:
                out["would_remove"].append({"run_id": run["id"], "path": d["path"], "proof": d.get("proof")})
                out["bytes"] += d["bytes"]
                if d.get("bytes_exact") is False:
                    out["bytes_exact"] = False
            elif d["blocker"] != "already absent":
                out["kept"].append({"run_id": run["id"], "path": d["path"], "reason": d["blocker"]})
        return
    common = str(run.get("git_common_dir"))
    try:
        report = sweep(con, run, refresh=common not in fetched, deadline=deadline, tips_cache=tips_cache)
    except Refused as exc:
        out["kept"].append({"run_id": run["id"], "path": "", "reason": str(exc)})
        return
    fetched.add(common)
    out["removed"].extend({"run_id": run["id"], "path": p} for p in report["removed"])
    listed = [k for k in report["kept"] if not k.get("repo_gone")]
    if report["kept"] and not listed:
        out["gone_repos"] += 1  # a gone repository with no folder left: counted, not listed (#1848)
    out["kept"].extend({"run_id": run["id"], **k} for k in listed
                       if k.get("path") or k.get("reason", "").startswith(("discovery failed", "close archive")))
    out["branches"].extend(report.get("branches", []))
    out["patches"].extend(report.get("patches", []))
    out["left_out"].extend(report.get("left_out", []))
    out["bytes"] += report["bytes"]
    if report.get("bytes_exact") is False:
        out["bytes_exact"] = False


def _gc_summary(report: dict) -> str:
    verb = "would remove" if report["dry_run"] else "removed"
    count = len(report["would_remove"] if report["dry_run"] else report["removed"])
    lower = "at least " if report.get("bytes_exact") is False else ""
    line = (f"gc: {report['runs']} finished run(s) checked; {verb} {count} worktree(s), kept {len(report['kept'])}, "
            f"{lower}~{report['bytes']/1e9:.2f} GB {'reclaimable' if report['dry_run'] else 'freed'}")
    line += (f"; {verb} {report.get('cache_folders', 0)} pycache folder(s), "
             f"{report.get('cache_bytes', 0)} bytes {'reclaimable' if report['dry_run'] else 'freed'}")
    if report["branches"]:
        line += f", deleted {len(report['branches'])} merged local branch(es)"
    if report.get("patches"):
        line += f"; saved {len(report['patches'])} patch file(s) under {paths.state_home() / 'worktree-patches'}"
    if report["deferred"]:
        line += (f"; {len(report['deferred'])} run(s) left "
                 + ("to the office gc that started meanwhile" if report.get("gc_started")
                    else "for the next close or office gc (time budget)"))
    if report.get("cap"):
        cap = report["cap"]
        floor = "at least " if cap.get("exact") is False else ""
        line += (f"; cap {cap['max_bytes']/1e9:.0f} GB: worktrees {floor}~{cap['before']/1e9:.1f} GB"
                 + (f" -> ~{cap['after']/1e9:.1f} GB" if cap["after"] != cap["before"] else "") + _cap_verdict(cap))
    return line


def left_out_lines(report: dict) -> list[str]:
    """One line per removed worktree whose saved copy leaves out output a tool can make again (#1848)."""
    from office import deploy_artifacts
    return [deploy_artifacts.left_out_line(item["path"], item["left_out"]) for item in report.get("left_out", [])]


def auto_gc(con, run: dict, *, sweep_own: bool = True, res: Result | None = None) -> list[str]:
    """End of every close, in any end state: sweep this run (#1393), then older
    finished runs under a time budget. While a gc or another close sweeps, those older runs are left to it (#1823).
    With res, the kept folders also reach its verbose lines and its data["kept"] (abandon's JSON)."""
    lines = []
    try:
        current = state.get_run(con, run["id"])
        if current and state.is_terminal(current):
            count, size, error = pycache_cleanup.cleanup(run["id"])
            if error:
                lines.append(f"pycache cleanup: {error}")
            elif count:
                lines.append(f"pycache cleanup: removed {count} folder(s), {size} bytes freed")
    except Exception as exc:
        lines.append(f"pycache cleanup: {str(exc)[:160]}")
    if os.environ.get("OFFICE_NO_AUTO_GC") == "1":
        return lines + ["gc: skipped (OFFICE_NO_AUTO_GC=1); run office gc"]
    try:
        current = state.get_run(con, run["id"])
        if sweep_own and current and state.is_terminal(current):
            try:
                own = sweep(con, current)
            except Refused as exc:
                if exc.category != "cleanup-running":
                    raise
                # Whoever holds this ended run's lock is sweeping it: a gc or a cleanup of the same run.
                own = {"removed": [], "kept": [], "bytes": 0}
                lines.append(f"gc: another Office command is cleaning up run {short(run['id'])} now")
            held = [k for k in own["kept"] if k.get("path")]
            if not lines and (current["phase"] == "abandoned" or own["removed"] or held):
                lines.append(f"{current['phase']} run cleanup: removed {len(own['removed'])} worktree(s), "
                             f"kept {len(held)}, {'at least ' if own.get('bytes_exact') is False else ''}"
                             f"~{own['bytes']/1e9:.3f} GB reclaimed"
                             + (f", {len(own.get('patches', []))} patch file(s) saved" if own.get("patches") else ""))
            lines.extend(left_out_lines(own))
            kept = Result()
            _add_kept(kept, held, kept_worktree_line)
            lines.extend(kept.lines)
            if res is not None:
                res.verbose.extend(kept.verbose)
                res.data["kept"] = held
                res.data["left_out"] = own.get("left_out", [])
        with _close_pass() as busy:
            if busy:
                # The worktree sweep waits for the other one; cache folders do not (#1848).
                cached = {"kept": [], "cache_folders": 0, "cache_bytes": 0}
                _clear_caches(cached, _cache_ids(con, run["id"]), dry_run=False)
                lines.extend(f"pycache cleanup {short(k['run_id'])}: {k['reason']}" for k in cached["kept"])
                lines.append(f"gc: {busy}; older finished runs are left to it")
            else:
                report = gc(con, skip_run=run["id"], budget=GC_BUDGET_SECONDS)
                lines.append(_gc_summary(report))
                lines.extend(left_out_lines(report))
                lines.extend(f"pycache cleanup {short(k['run_id'])}: {k['reason']}" for k in report["kept"]
                             if k["reason"].startswith("pycache:"))
    except Exception as exc:  # a finished close never fails on housekeeping
        lines.append(f"gc: skipped ({str(exc)[:160]}); run office gc")
    return lines


LEFTOVER_DAYS = 2.0  # the daily sweep and the update prompt: finished at least this long ago
CAP_GB = 50.0  # default worktree size cap for the daily sweep
LEFTOVER_SIZE_SECONDS = 20.0  # sizing budget for the update/upgrade prompt


def _sized_total(folders: list[Path], budget: float) -> tuple[int, int]:
    """Bytes under folders within one shared time budget, and how many of those sizes are exact. Past the budget the
    total is a lower bound, never a second unbounded walk."""
    import time
    start, total, sized = time.monotonic(), 0, 0
    for folder in folders:
        left = budget - (time.monotonic() - start)
        if left <= 0:
            break
        size = _size(folder, timeout=max(1.0, min(left, 10.0)))
        total += size
        sized += 1 if _all_exact(size) else 0
    return total, sized


def leftovers(con, *, older_than: float = LEFTOVER_DAYS) -> dict:
    """Worktrees a sweep would remove, counted cheaply: finished runs at least
    older_than days old, minus any path a live pane or another active run uses.
    No merge proofs and no writes; removal re-checks everything (sweep)."""
    found: list[Path] = []
    registered: dict[str, dict] = {}
    for row in con.execute(
            "SELECT r.id FROM runs r LEFT JOIN cleanup_runs c ON c.run_id=r.id "
            f"WHERE {_SWEEPABLE}").fetchall():
        run = state.get_run(con, row["id"])
        if (age := _age_days(run)) is None or age < older_than or _eligible(con, run):
            continue
        repo = str(run["repo_root"])
        try:
            if repo not in registered:
                registered[repo] = _registered(Path(repo))
            candidates = _candidates(con, run, registered[repo])
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        # The same eligibility a sweep applies, minus the origin proof: a hard
        # blocker (live pane or agent, active run, lock, identity) excludes it;
        # anything a sweep would remove, merged or saved first, counts.
        for wt in candidates:
            if not wt.is_dir():
                continue
            try:
                reason = _safe_candidate(con, run, wt, registered[repo], [], None)
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
            if reason is None or reason in SAVE_THEN_REMOVE:
                found.append(wt)
    # Sizing hundreds of dependency-laden worktrees can take many minutes; an
    # update never waits on it. Past the budget the total is a lower bound.
    total, sized = _sized_total(found, LEFTOVER_SIZE_SECONDS)
    return {"worktrees": [str(p) for p in found], "count": len(found), "bytes": total, "sized": sized}


def prune_offer(con, *, interactive: bool, ask=input) -> list[str]:
    """After office update/upgrade: recommend pruning leftover worktrees.

    Interactive (a TTY): ask, default Yes, and prune on yes. Otherwise print
    the recommendation and the exact command, and remove nothing."""
    try:
        info = leftovers(con)
    except Exception as exc:  # an update never fails on housekeeping
        return [f"worktree check skipped ({str(exc)[:160]})"]
    if not info["count"]:
        return []
    command = f"office gc --older-than {LEFTOVER_DAYS:g}"
    size = f"{'' if info['sized'] == info['count'] else 'at least '}~{info['bytes']/1e9:.1f} GB"
    if not interactive:
        return [f"recommended: prune {info['count']} old worktree(s) ({size}) from finished runs; "
                f"unsaved/unmerged work is saved as a .patch first: {command}"]
    try:
        answer = ask(f"Prune {info['count']} old worktrees ({size})? "
                     "Unsaved/unmerged work is saved as a .patch first. [Y/n] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = "n"
    if answer not in ("", "y", "yes"):
        return [f"worktree prune skipped; run {command} later"]
    report = gc(con, older_than=LEFTOVER_DAYS)
    return [_gc_summary(report), *left_out_lines(report)]


def _detail_line(detail: dict) -> str:
    return (f"  {detail['path']} ({detail['modified_at']}): "
            + (f"kept — {detail['blocker']}" if detail["blocker"] else "candidate; evidence verified"))


def kept_worktree_line(item: dict) -> str:
    return f"kept worktree {item['path']} ({item['reason']})"


def _add_kept(res: Result, items: list[dict], show, *, key: str = "reason") -> None:
    """One line per kept entry. Leftover folders Git does not register (#1848) become one line with their count and
    total size; their own lines go to `res.verbose`, and the JSON data keeps every path with its reason."""
    loose = [item for item in items if item[key] == NOT_REGISTERED]
    for item in items:
        if item[key] != NOT_REGISTERED:
            res.add(show(item))
    if loose:
        total, sized = _sized_total([Path(item["path"]) for item in loose], LEFTOVER_SIZE_SECONDS)
        floor = "" if sized == len(loose) else "at least "
        res.add(f"kept {len(loose)} leftover folder(s) {NOT_REGISTERED} "
                f"({floor}~{total/1e9:.2f} GB); not deleted or moved")
        res.verbose.extend(show(item) for item in loose)


def gc_command(con, *, dry_run: bool = False, older_than: float | None = None,
               max_gb: float | None = None) -> Result:
    report = gc(con, dry_run=dry_run, older_than=older_than, max_gb=max_gb)
    res = Result(lines=[_gc_summary(report)])
    if report["gone_repos"]:
        res.add(f"{report['gone_repos']} finished run(s) with a gone repository and no folder left: "
                "counted, not listed")
    for item in report["would_remove"]:
        res.add(f"would remove {item['path']} ({item['proof']})")
    for item in report["removed"]:
        res.add(f"removed {item['path']}")
    res.lines.extend(left_out_lines(report))
    _add_kept(res, report["kept"], lambda item: f"kept {item['path'] or short(item['run_id'])}: {item['reason']}")
    from office import storage_report
    report["storage"] = storage_report.report(con)
    res.lines.extend(storage_report.lines(report["storage"], biggest=dry_run))
    res.data = report
    res.next = "office gc" if dry_run and report["would_remove"] else None
    return res


def offer(con, run: dict) -> list[str]:
    candidates = older(con, skip_run=run["id"], repo_common=run.get("git_common_dir"))
    if not candidates:
        return []
    amount = sum(item["bytes"] for item in candidates)
    floor = "at least " if any(item.get("bytes_exact") is False for item in candidates) else ""
    return [f"optional: {len(candidates)} older finished run(s) have {sum(len(c['worktrees']) for c in candidates)} "
            f"recorded worktree(s) ({floor}~{amount/1e9:.2f} GB); preview with office cleanup --older "
            "(opt in per run; no older worktrees were deleted)"]


def command(con, *, run_id: str | None = None, apply: bool = False, decline: bool = False) -> Result:
    if not run_id:
        items = older(con, inspect=True)
        res = Result(lines=[f"older cleanup candidates: {len(items)} (preview only)"])
        for item in items:
            res.add(f"{short(item['run_id'])} {item['repo']} created {item['office_version']} "
                    f"{item['phase']} at {item['terminal_at']}; {len(item['worktrees'])} worktree(s), "
                    f"{'at least ' if item.get('bytes_exact') is False else ''}~{item['bytes']/1e9:.3f} GB" +
                    (f"; blocked: {item['blocker']}" if item["blocker"] else ""))
            _add_kept(res, item["details"], _detail_line, key="blocker")
        res.next = "office cleanup --run <id> --apply to opt in to one run" if items else None
        res.data = {"candidates": items, "dry_run": True}
        return res
    run = state.find_run(con, run_id)
    if run is None:
        raise Refused("unknown-run", f"run {run_id} not found")
    if decline:
        _record(con, run, "declined", {"action": "operator declined older worktree cleanup"})
        return Result(lines=[f"{short(run['id'])} cleanup declined; worktrees preserved, future offers suppressed"],
                      next=f"office cleanup --run {short(run['id'])} to preview again")
    if not apply:
        info = preview(con, run, inspect=True)
        res = Result(lines=[f"{short(run['id'])} cleanup preview: {len(info['worktrees'])} worktrees, "
                            f"{'at least ' if info.get('bytes_exact') is False else ''}~{info['bytes']/1e9:.3f} GB" +
                            (f"; blocked: {info['blocker']}" if info["blocker"] else "")])
        _add_kept(res, info["details"], _detail_line, key="blocker")
        res.data = {"dry_run": True, "candidate": info}
        res.next = f"office cleanup --run {short(run['id'])} --apply" if not info["blocker"] and info["worktrees"] else None
        return res
    report = sweep(con, run, override_decline=True)
    res = Result(lines=[f"{short(run['id'])} cleanup: removed {len(report['removed'])}, "
                        f"retained {len(report['kept'])}; reclaimed "
                        f"{'at least ' if report.get('bytes_exact') is False else ''}~{report['bytes']/1e9:.3f} GB"])
    res.lines.extend(left_out_lines(report))
    _add_kept(res, report["kept"], lambda item: f"kept {item['path']}: {item['reason']}")
    res.data = {"dry_run": False, "cleanup": report}
    return res
