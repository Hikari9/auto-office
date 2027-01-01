"""`office worktree check|remove <path>` (#1848): cleanup.py's rules for any linked worktree, with no Office run.

Nothing here forces a removal: what `git worktree remove` refuses is kept and listed with its reason. Every fact
that cannot be read is a reason to keep.
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from office import cleanup, db, deploy_artifacts, dispatch, paths, portable, state, storage
from office.result import Result

QUIET_SECONDS = 30 * 60
IDLE_DAYS = 7.0
BIG_FILE_BYTES = 100 * 10**6
NAMED_IN_REASON = 20
# Git's own clean check before a removal follows this setting; "no" would let it delete untracked files.
REMOVE_CONFIG = ("-c", "status.showUntrackedFiles=normal")
# What an unfinished rebase, merge, pick, revert or bisect keeps in the worktree's Git folder, autostash included.
IN_PROGRESS = frozenset({"rebase-merge", "rebase-apply", "sequencer", "MERGE_HEAD", "MERGE_AUTOSTASH",
                         "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG"})
_LOCKED_FLAGS = sum(getattr(stat, name, 0) for name in ("UF_IMMUTABLE", "UF_APPEND", "SF_IMMUTABLE", "SF_APPEND"))
_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")  # would answer for another tree


def _now() -> float:
    return time.time()


def _git_out(repo: Path, *argv: str, env: dict | None = None) -> str:
    proc = cleanup._git(repo, *argv, env=env)
    if proc.returncode:
        raise OSError(f"git {argv[0]} failed: {proc.stderr.strip()[:160]}")
    return proc.stdout


def _names(text: str) -> list[str]:
    return [name for name in text.split("\0") if name]


@contextlib.contextmanager
def _index_copy(wt: Path):
    """Environment that reads a copy of the index: `git diff` rewrites the one it reads."""
    index = Path(_git_out(wt, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    with tempfile.TemporaryDirectory(prefix="office-wt-") as tmp:
        copy = Path(tmp) / "index"
        shutil.copy2(index, copy)  # the mtime decides which entries Git re-reads
        yield {"GIT_INDEX_FILE": str(copy)}


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _lineage(path: Path) -> set:
    """The path and every folder above it, by file identity: a case-insensitive volume has many spellings."""
    return {found for p in (path, *path.parents) if (found := _identity(p))}


def _on_disk(path: Path) -> Path:
    """The spelling the volume stores, which is the one the process list reports."""
    path = path.resolve()
    out = Path(path.anchor)
    for part in path.parts[1:]:
        try:
            names = os.listdir(out)
        except OSError:
            names = []
        if part not in names:
            wanted, folded = _identity(out / part), unicodedata.normalize("NFC", part).casefold()
            part = next((n for n in names if unicodedata.normalize("NFC", n).casefold() == folded
                         and _identity(out / n) == wanted), part)
        out = out / part
    return out


@contextlib.contextmanager
def _utf8_names():
    """lsof escapes every non-ASCII byte under a C locale, and then no such path matches."""
    previous = {name: os.environ.pop(name, None) for name in ("LC_ALL", "LC_CTYPE")}
    os.environ["LC_CTYPE"] = "en_US.UTF-8"
    try:
        yield
    finally:
        del os.environ["LC_CTYPE"]
        os.environ.update({name: value for name, value in previous.items() if value is not None})


def _scan(wt: Path, admin: Path) -> tuple[float, int, list[str], list[str], list[str]]:
    """(last change, bytes, repositories inside, entries that cannot be deleted, files named like a cache folder)
    in one walk that follows no link."""
    root = wt.lstat()
    latest, total, nested, seen, lookalikes = max(root.st_mtime, root.st_ctime), 0, [], set(), []
    # Git unregisters a worktree even when it could delete only part of it, so find that out first.
    stuck = [str(folder) for folder in (wt.parent, wt) if not os.access(folder, os.W_OK | os.X_OK)]

    def fail(exc):
        raise exc

    for folder, dirs, files in os.walk(wt, onerror=fail, followlinks=False):
        here = Path(folder)
        for name in dirs + files:
            path = here / name
            info = path.lstat()
            relative = path.relative_to(wt)
            # pnpm and friends hard-link into caches, which moves ctime from outside the worktree.
            cached = any(part in deploy_artifacts.CACHE_DIRS for part in relative.parts)
            latest = max(latest, info.st_mtime if cached else max(info.st_mtime, info.st_ctime))
            # The archive's skip list matches a file's own name too: a file called `build` would get no copy.
            if (stat.S_ISREG(info.st_mode) and deploy_artifacts._is_cache(name)
                    and not name.endswith((".pyc", ".pyo"))
                    and not deploy_artifacts._is_cache(relative.parent.as_posix())):
                lookalikes.append(relative.as_posix())
            if name == ".git" and here != wt:
                nested.append(relative.parent.as_posix())
            if (getattr(info, "st_flags", 0) & _LOCKED_FLAGS
                    or (stat.S_ISDIR(info.st_mode) and not os.access(path, os.W_OK | os.X_OK))):
                stuck.append(relative.as_posix())
            if info.st_nlink < 2 or (info.st_dev, info.st_ino) not in seen:
                seen.add((info.st_dev, info.st_ino))
                total += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size
    for name in ("HEAD", "ORIG_HEAD", "logs/HEAD"):  # commits and checkouts that leave no file behind
        with contextlib.suppress(FileNotFoundError):
            latest = max(latest, (admin / name).stat().st_mtime)
    return latest, total, nested, stuck, lookalikes


def _ignored(wt: Path, names: list[str]) -> list[str]:
    if not names:
        return []
    return sorted(_names(_git_out(wt, "--literal-pathspecs", "ls-files", "--others", "--ignored",
                                  "--exclude-standard", "-z", "--", *names)))


def _only_here(main: Path, wt: Path, admin: Path, head: str) -> list[str]:
    """Commits that only this worktree's own log and refs hold, such as an abandoned detached commit."""
    found = set(_git_out(wt, "for-each-ref", "--format=%(objectname)", "refs/worktree", "refs/bisect",
                         "refs/rewritten").split())
    for name in ("logs/HEAD", "ORIG_HEAD"):
        with contextlib.suppress(FileNotFoundError):
            for line in (admin / name).read_text(errors="replace").splitlines():
                found.update(line.split()[:2 if name == "logs/HEAD" else 1])
    found = sorted(oid for oid in found if len(oid) in (40, 64) and oid.strip("0"))
    if not found:
        return []
    # refs/office/removed/ is left out on purpose: those are the pins this command makes itself.
    lost = _git_out(main, "rev-list", "--ignore-missing", *found, "--not", head, "--branches", "--tags",
                    "--remotes", "--glob=refs/office-saved").split()
    return _git_out(main, "merge-base", "--independent", *lost).split() if lost else []


def _submodule_leftovers(wt: Path) -> list[str]:
    """Submodule folders with something in them: Git lists none of it, initialized or not."""
    links = [line.split("\t", 1)[1] for line in _names(_git_out(wt, "ls-files", "-s", "-z"))
             if line.startswith("160000 ")]
    return [name for name in links if (wt / name).is_dir() and any((wt / name).iterdir())]


def _hidden_edits(wt: Path) -> list[str]:
    """Edits Git is told not to see (assume-unchanged, skip-worktree): its clean check would delete them."""
    flagged = [line[2:] for line in _names(_git_out(wt, "ls-files", "-v", "-z"))
               if (line[0].islower() or line[0] == "S") and os.path.lexists(wt / line[2:])]
    changed = []
    for name in flagged:
        staged = _git_out(wt, "--literal-pathspecs", "ls-files", "-s", "--", name).split()
        current = cleanup._git(wt, "hash-object", "--", name)
        if current.returncode or staged[1:2] != [current.stdout.strip()]:
            changed.append(name)
    return changed


def _stamped(name: str, globs: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(name, g) or ("/" not in g and fnmatch.fnmatch(PurePosixPath(name).name, g))
               for g in globs)


def _listed(names: list[str]) -> str:
    more = len(names) - NAMED_IN_REASON
    return ", ".join(names[:NAMED_IN_REASON]) + (f" and {more} more" if more > 0 else "")


def _office_runs(con, wt: Path) -> list[tuple[dict, str | None]]:
    """Every run that owns this path, with the dispatch path it recorded (None: the run's own folder)."""
    real = wt.resolve()
    me, above = _identity(real), _lineage(real)

    def same(recorded: str) -> bool:
        other = Path(recorded).expanduser()
        found = _identity(other)
        return found == me if found else other.resolve() == real

    recorded: dict[str, list[str]] = {}
    for row in con.execute("SELECT DISTINCT run_id, worktree FROM dispatches WHERE worktree IS NOT NULL"):
        if row["worktree"] and same(row["worktree"]):
            recorded.setdefault(row["run_id"], []).append(row["worktree"])
    owners = []
    for row in con.execute("SELECT id, repo_root, state_dir, phase FROM runs").fetchall():
        folders = [paths.worktrees_dir() / row["id"][:8], paths.run_dir(row["id"])]
        if row["state_dir"]:
            folders.append(Path(row["state_dir"]))
        own = any(_identity(folder) in above for folder in folders)
        opened = row["phase"] not in state.TERMINAL_PHASES and bool(row["repo_root"]) and same(row["repo_root"])
        if not (own or opened or row["id"] in recorded):
            continue
        run = state.get_run(con, row["id"])
        owners.extend((run, path) for path in recorded.get(row["id"], [None]))
    return owners


def _office_reasons(con, wt: Path) -> tuple[list[str], bool, bool]:
    """(reasons to keep, owner is a finished run, that run landed)."""
    owners = _office_runs(con, wt)
    reasons = []
    for run, recorded in owners:
        why = cleanup._eligible(con, run)
        if not state.is_terminal(run):
            reasons.append(f"worktree of open Office run {run['id'][:8]}")
        elif why and why != "run was already pruned":
            reasons.append(f"Office run {run['id'][:8]}: {why}")
        if recorded and (blocker := cleanup._herdr_blocker(con, run, Path(recorded))):
            reasons.append(blocker)
    finished = bool(owners) and all(state.is_terminal(run) for run, _ in owners)
    return reasons, finished, any(cleanup._landed(run) for run, _ in owners)


@contextlib.contextmanager
def _database():
    """runs.db opened so it cannot be written; None when Office has no database yet."""
    path = storage.default_db_path()
    if not path.exists() and storage.read_config(path) is None:
        yield None
        return
    con = db.connect_readonly(path)
    try:
        yield con
    finally:
        con.close()


def _blank(given: Path) -> dict:
    return {"path": str(given), "verdict": "keep", "reasons": [], "repository": None, "branch": None,
            "commit": None, "merge_proof": None, "dirty_files": [], "untracked_files": [], "unpushed_commits": [],
            "last_change": None, "bytes": None, "would_save": {"commits": [], "files": [], "pins": []}, "left_out": []}


def _assess(given: Path, opts: dict, *, refresh: bool, remote: dict | None = None) -> tuple[dict, dict]:
    """(facts for the caller, what removal needs). Changes nothing; `refresh` fetches first, as an applied
    cleanup does. `remote` reuses the origin answer of the first pass in the recheck."""
    facts, held = _blank(given), {}
    reasons = facts["reasons"]
    try:
        _inspect(given, opts, facts, held, refresh=refresh, remote=remote)
    except Exception as exc:  # one unreadable path never stops the others, and never counts as safe
        reasons.append(f"could not be read: {cleanup.clip(str(exc) or type(exc).__name__)}")
    if not reasons:
        facts["verdict"] = "save-then-remove" if any(facts["would_save"].values()) else "remove"
    return facts, held


def _inspect(given: Path, opts: dict, facts: dict, held: dict, *, refresh: bool, remote: dict | None) -> None:
    reasons = facts["reasons"]
    if given.is_symlink() or not given.is_dir():
        reasons.append("not a listed linked worktree (" + ("a link" if given.is_symlink() else "no such folder") + ")")
        return
    probe = cleanup._git(given, "rev-parse", "--path-format=absolute", "--git-common-dir", env={"LC_ALL": "C"})
    if probe.returncode:
        if "not a git repository" not in probe.stderr.lower():
            raise OSError("Git could not read the repository: " + probe.stderr.strip()[:160])
        reasons.append("not a listed linked worktree (no Git repository)")
        return
    common = Path(probe.stdout.strip())
    registered = cleanup._registered(given)
    main = next(iter(registered))
    facts["repository"] = str(main)
    wt = next((p for p in registered if p.exists() and os.path.samefile(p, given)), None)
    if wt is None:
        reasons.append("not a listed linked worktree")
        return
    info = registered[wt]
    facts["branch"] = info["branch"].removeprefix("refs/heads/") if isinstance(info.get("branch"), str) else None
    facts["commit"] = info.get("HEAD")
    if wt == main or wt.resolve() == paths.primary_checkout(common).resolve():
        reasons.append("main folder of the repository")
        return
    if (blocker := cleanup._registration_blocker(info, wt, common)):
        reasons.append(blocker)
    above = _lineage(wt)
    if _identity(paths.runtimes_dir()) in above:
        reasons.append("installed/pinned runtime")
    inner = [str(p) for p in registered if p != wt and _identity(wt) in _lineage(p.parent)]
    if inner:
        reasons.append("another worktree is inside it: " + _listed(inner))

    finished, landed = False, False
    try:
        with _database() as con:
            if con is not None:
                office, finished, landed = _office_reasons(con, wt)
                reasons.extend(office)
    except Exception as exc:
        reasons.append(f"Office database could not be read: {cleanup.clip(str(exc))}")

    admin = Path(_git_out(wt, "rev-parse", "--absolute-git-dir").strip())
    if (busy := sorted(IN_PROGRESS & set(os.listdir(admin)))):
        reasons.append("a Git operation is in progress: " + ", ".join(busy))
    head = _git_out(wt, "rev-parse", "HEAD").strip()
    facts["commit"] = head

    # The remote and merge proofs are the slow part: they come first, so every local fact below is fresh when the
    # removal starts, and the recheck reuses them for an unchanged HEAD.
    remote = remote if remote is not None else _origin(main, refresh=refresh)
    tips, base = remote["tips"], remote["base"]
    proof, pushed = None, False
    if tips:
        if remote.get("head") != head:
            remote.update(head=head, pushed=cleanup._has_online_counterpart(main, head, tips),
                          proof=cleanup.merge_proof(main, head, tips, base, facts["branch"], landed=landed))
        proof, pushed = remote["proof"], remote["pushed"]
    else:
        reasons.append("remote origin could not be read, so the commits are not proven to be in the default branch")
    facts["merge_proof"] = proof
    facts["unpushed_commits"] = ([] if proof or pushed else
                                 _git_out(main, "rev-list", head, "--not", *tips, "--remotes").split())
    if proof != "reachable from the default branch":
        since = [base] if base else ["--remotes"]
        facts["would_save"]["commits"] = _git_out(main, "rev-list", head, "--not", *since).split()
    facts["would_save"]["pins"] = _only_here(main, wt, admin, head)

    dirty: list[str] = []
    with _index_copy(wt) as env:
        if cleanup._tracked_edits(wt, env):
            for cached in ((), ("--cached",)):
                dirty += _names(_git_out(wt, "diff", "--name-only", "--no-renames", "-z", *cached, "HEAD", "--",
                                         env=env))
            if not dirty:
                raise OSError("Git reports tracked edits it cannot list")
    dirty = sorted({*dirty, *_hidden_edits(wt)})
    untracked = sorted(deploy_artifacts._ls_others(wt))
    facts["dirty_files"], facts["untracked_files"] = dirty, untracked
    if dirty or untracked:
        named = [name + (" (stamped)" if _stamped(name, opts["stamped"]) else "") for name in dirty + untracked]
        reasons.append(f"Git refuses to remove it without --force: edited or untracked files {_listed(named)}")
    if (filled := _submodule_leftovers(wt)):
        reasons.append("a submodule folder has files in it: " + _listed(filled))

    inventory, facts["left_out"] = deploy_artifacts.inventory(wt), deploy_artifacts.left_out(wt)
    for name in inventory:
        entry = (wt / name).lstat()
        if stat.S_ISLNK(entry.st_mode):
            continue
        if not stat.S_ISREG(entry.st_mode):
            reasons.append(f"cannot be archived (not a file): {name}")
        elif entry.st_size > BIG_FILE_BYTES and not deploy_artifacts._is_cache(name):
            reasons.append(f"large file that is not rebuildable: {name} ({entry.st_size / 1e6:.0f} MB)")
        elif not os.access(wt / name, os.R_OK):
            reasons.append(f"cannot be archived (unreadable): {name}")
    facts["would_save"]["files"] = sorted(set(inventory) - set(untracked))

    latest, size, nested, stuck, lookalikes = _scan(wt, admin)
    facts["last_change"] = datetime.fromtimestamp(latest, tz=timezone.utc).isoformat()
    facts["bytes"] = size
    if nested:
        reasons.append("another repository, worktree or initialized submodule is inside it: " + _listed(nested))
    if stuck:
        reasons.append("cannot be deleted completely (read-only folder or locked file): " + _listed(stuck))
    if (unsaved := _ignored(wt, lookalikes)):
        reasons.append("ignored files named like a cache folder would be removed without a copy: " + _listed(unsaved))

    real = _on_disk(wt)
    if not portable.IS_WINDOWS and (not str(real).isprintable() or "\\" in str(real)):
        reasons.append("its name has characters the process list escapes, so processes inside cannot be matched")
    with _utf8_names():
        holders = dispatch._cwd_holders(real, since=(wt / ".git").lstat().st_mtime)
    if holders is None:
        reasons.append("process list could not be read")
    elif holders:
        reasons.append("a running process has its current folder inside (pid "
                       + ", ".join(map(str, sorted(holders))) + ")")
    if (blocker := cleanup._pane_cwd_blocker(real)):
        reasons.append(blocker)
    elif (hit := next((c for c in cleanup._live_pane_cwds() or () if _identity(wt) in _lineage(c)), None)):
        reasons.append(f"live Herdr pane cwd {hit}")

    age = _now() - latest
    if age < QUIET_SECONDS:
        reasons.append(f"changed in the last {QUIET_SECONDS // 60} minutes")
    waits = []
    if not proof and not pushed:
        waits.append("commits that are not pushed or merged")
    if not (opts["owner_finished"] or finished):
        waits.append("an owner not known to be finished")
    if waits and age < opts["idle_days"] * 86400:
        reasons.append(f"{' and '.join(waits)}: needs {opts['idle_days']:g} days without a change, "
                       f"has {max(age, 0) / 86400:.1f}")
    if _git_out(wt, "rev-parse", "HEAD").strip() != head:
        raise OSError("HEAD moved while it was read")
    held.update(wt=wt, main=main, head=head, base=base, remote=remote, admin=admin, latest=latest)


def _origin(repo: Path, *, refresh: bool) -> dict:
    tips = cleanup._remote_tips(repo, refresh=refresh)
    return {"tips": tips, "base": cleanup._live_base(repo, tips) if tips else None}


def _slug(wt: Path, head: str) -> str:
    """One name per real path and commit, valid as a folder and as a ref component."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in wt.name)[:60] or "worktree"
    where = hashlib.sha256(os.fsencode(str(_on_disk(wt)))).hexdigest()[:12]
    return f"{safe}-{where}-{head[:12]}"


@contextlib.contextmanager
def _private():
    """Saved copies hold notes, which can hold secrets: nothing made here is readable by others."""
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


def _archive(held: dict, folder: Path) -> dict | None:
    return deploy_artifacts.preserve({"id": folder.parent.name}, held["wt"], skip_caches=True, root=folder,
                                     file_mode=0o600)


def _save(facts: dict, held: dict, saved: dict) -> dict | None:
    """Copy what removal would drop into a new folder, naming each piece in `saved` as soon as it exists, so a
    later failure still says where it is. Returns the file archive's record."""
    wt, head = held["wt"], held["head"]
    wanted = facts["would_save"]
    if not (wanted["commits"] or wanted["files"]):
        return None
    key = paths.state_home() / "worktree-saves" / _slug(wt, head)
    with _private():
        for folder in (key.parent, key):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(folder, 0o700)
        folder = key / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
        folder.mkdir(mode=0o700)  # never an earlier copy
        saved["folder"] = str(folder)
        if wanted["commits"]:
            patch = cleanup.write_patch(held["main"], folder, wt, head, held["base"], label="commits")
            saved["patch"] = str(patch)
            if (full := patch.with_suffix(".diff")).is_file():
                saved["diff"] = str(full)
        record = _archive(held, folder) if wanted["files"] else None
        if record:
            saved["files"] = str(Path(record["archive"]) / "files")
    return record


def _git_remove(main: Path, wt: Path) -> str | None:
    """`git worktree remove` without --force. Git's message when the worktree stays, else None."""
    argv = ["git", "-C", str(main), *REMOVE_CONFIG, "worktree", "remove", str(wt)]
    # No timeout: killing Git while it deletes leaves half a worktree.
    proc = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if proc.returncode or wt.exists():
        return "Git refused removal: " + (proc.stderr.strip() or "the folder is still there")
    return None


def _remove(given: Path, opts: dict) -> dict:
    """Save, check everything again, then remove one worktree."""
    facts, held = _assess(given, opts, refresh=True)
    facts.update(removed=False, saved={}, ref=None)
    if facts["verdict"] == "keep":
        return facts
    saved: dict = {}

    def keep(reason: str) -> dict:
        facts.update(verdict="keep", saved=saved)
        facts["reasons"].append(reason)
        return facts

    try:
        ref = f"refs/office/removed/{_slug(held['wt'], held['head'])}"
        cleanup.pin_ref(held["main"], ref, held["head"])
        facts["ref"] = ref
        for oid in facts["would_save"]["pins"]:
            extra = f"refs/office/removed/{_slug(held['wt'], held['head'])}-{oid[:12]}"
            cleanup.pin_ref(held["main"], extra, oid)
            saved.setdefault("refs", []).append(extra)
        record = _save(facts, held, saved)
        cleanup._PANES[:] = [0.0, None]  # the last check never uses a cached pane list
        again, now = _assess(given, opts, refresh=False, remote=held["remote"])
        if again["reasons"]:
            return keep("changed since it was saved: " + "; ".join(again["reasons"]))
        if (again["commit"], again["would_save"], now["latest"]) != (facts["commit"], facts["would_save"],
                                                                    held["latest"]):
            return keep("changed since it was saved")
        if record and _archive(held, Path(saved["folder"])) != record:
            return keep("saved files changed since they were saved")
        # The last look, after the copy comparison: anything written meanwhile moves the last-change time.
        if (_scan(held["wt"], held["admin"])[0], _git_out(held["wt"], "rev-parse", "HEAD").strip()) != (
                held["latest"], held["head"]):
            return keep("changed since it was saved")
        if (refused := _git_remove(held["main"], held["wt"])):
            if not (held["wt"] / ".git").is_file() or held["wt"] not in cleanup._registered(held["main"]):
                facts["partly_removed"] = True
                refused += f". Git had already removed part of it: restore from {ref} and the saved copies"
            return keep(refused)
    except Exception as exc:
        return keep(f"not removed: {cleanup.clip(str(exc) or type(exc).__name__)}")
    facts.update(removed=True, saved=saved)
    return facts


def _lines(facts: dict) -> list[str]:
    left = [deploy_artifacts.left_out_line(facts["path"], facts["left_out"])] if facts["left_out"] else []
    if facts.get("removed"):
        where = f"; saved under {facts['saved']['folder']}" if "folder" in facts["saved"] else ""
        return [f"{facts['path']}: removed{where}; restore from {facts['ref']}", *left]
    why = f" ({'; '.join(facts['reasons'])})" if facts["reasons"] else ""
    return [f"{facts['path']}: {facts['verdict']}{why}", *(left if facts["verdict"] != "keep" else [])]


def command(action: str, targets: list[str], *, apply: bool = False, idle_days: float = IDLE_DAYS,
            owner_finished: bool = False, stamped: list[str] | None = None) -> Result:
    for name in _REDIRECTS:
        os.environ.pop(name, None)
    opts = {"idle_days": idle_days, "owner_finished": owner_finished, "stamped": tuple(stamped or ())}
    given = [Path(t).expanduser().absolute() for t in targets]
    if apply:
        found = [_remove(path, opts) for path in given]
    else:
        found = [_assess(path, opts, refresh=False)[0] for path in given]
    res = Result(lines=[line for facts in found for line in _lines(facts)], data={"worktrees": found, "dry_run": not apply})
    removable = [f for f in found if f["verdict"] != "keep"]
    if apply:
        res.exit_code = 0 if all(f["removed"] for f in found) else 1
        res.next = "nothing else to do" if res.exit_code == 0 else f"office worktree check {shlex.quote(str(given[0]))}"
    else:
        res.next = (f"office worktree remove {shlex.quote(removable[0]['path'])} --apply" if removable
                    else "nothing can be removed now")
    return res
