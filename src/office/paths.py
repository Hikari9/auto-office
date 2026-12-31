"""Machine-level locations and repository identity.

runs.db is one machine-level authority. Repository config may tune policy but
may not move the authority, because two stores would mean two lifecycles.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import yaml

from office.version import PACKAGE_ROOT, SOURCE_ROOT


def resources_root() -> Path:
    """Schemas, config defaults, catalog seed, adapters, and skills."""
    if (SOURCE_ROOT / "config" / "config.default.yaml").is_file():
        return SOURCE_ROOT
    return PACKAGE_ROOT / "_resources"


def _xdg(env: str, fallback: str) -> Path:
    raw = os.environ.get(env)
    return Path(raw).expanduser() if raw else Path.home() / fallback


def data_home() -> Path:
    raw = os.environ.get("OFFICE_DATA_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (_xdg("XDG_DATA_HOME", ".local/share") / "auto-office").resolve()


def state_home() -> Path:
    raw = os.environ.get("OFFICE_STATE_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (_xdg("XDG_STATE_HOME", ".local/state") / "auto-office").resolve()


def runs_dir() -> Path:
    return state_home() / "runs"


def run_dir(run_id: str) -> Path:
    return runs_dir() / run_id


def worktrees_dir() -> Path:
    return state_home() / "worktrees"


def runtimes_dir() -> Path:
    return data_home() / "runtimes"


def user_config_path() -> Path:
    """The user settings file: OFFICE_USER_CONFIG, else $XDG_CONFIG_HOME/auto-office/config.yaml, else
    ~/.config/auto-office/config.yaml. The files beside it (adapters, catalog.yaml, cli-runtimes.tsv, override.key)
    sit in the same folder."""
    raw = os.environ.get("OFFICE_USER_CONFIG")
    if raw:
        return Path(raw).expanduser()
    return _xdg("XDG_CONFIG_HOME", ".config") / "auto-office" / "config.yaml"


def stranded_user_config_notes() -> list[str]:
    """One note when XDG_CONFIG_HOME points the settings file away from an existing ~/.config/auto-office/config.yaml,
    else []. Nothing is copied or moved: the old file stays in use only through OFFICE_USER_CONFIG."""
    if os.environ.get("OFFICE_USER_CONFIG") or not os.environ.get("XDG_CONFIG_HOME"):
        return []
    current = user_config_path()
    old = Path.home() / ".config" / "auto-office" / "config.yaml"
    if old == current or current.exists() or not old.is_file():
        return []
    return [f"note: settings are read from {current}; {old} exists but is not read. Nothing was moved. "
            f"To keep using {old}, set OFFICE_USER_CONFIG={old}"]


def runs_db() -> Path:
    """AUTO_OFFICE_RUNS_DB > OFFICE_DATA_HOME > user config paths.runs_db > default."""
    override = os.environ.get("AUTO_OFFICE_RUNS_DB")
    if override:
        return Path(override).expanduser().resolve()
    if os.environ.get("OFFICE_DATA_HOME"):
        return data_home() / "runs.db"
    user = user_config_path()
    if user.is_file():
        try:
            cfg = yaml.safe_load(user.read_text(encoding="utf-8")) or {}
            raw = ((cfg.get("paths") or {}).get("runs_db"))
            if isinstance(raw, str) and raw.strip():
                return Path(raw).expanduser().resolve()
        except (OSError, yaml.YAMLError):
            pass
    return data_home() / "runs.db"


def clone_data(node: Any, _memo: dict | None = None) -> Any:
    """An independent copy of parsed YAML/JSON data: containers are copied, scalars shared (they are immutable).
    A node the document reaches twice (a YAML alias, even a cyclic one) stays one node in the copy, as in deepcopy."""
    if isinstance(node, (dict, list)):
        memo = {} if _memo is None else _memo
        done = memo.get(id(node))
        if done is not None:
            return done
        if isinstance(node, dict):
            out: Any = {}
            memo[id(node)] = out
            for k, v in node.items():
                out[k] = clone_data(v, memo)
        else:
            out = []
            memo[id(node)] = out
            out.extend(clone_data(v, memo) for v in node)
        return out
    if isinstance(node, (set, bytearray)):
        return type(node)(node)
    return node


def file_stamp(files) -> tuple:
    """(path, mtime_ns, size, inode) for each file, None fields for an absent one: a per-process cache key that
    changes whenever one of the files does (an atomic replace changes the inode)."""
    out = []
    for p in files:
        try:
            st = Path(p).stat()
            out.append((str(p), st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            out.append((str(p), None, None, None))
    return tuple(out)


_CACHE_LIMIT = 512
_YAML_CACHE: dict[tuple, Any] = {}
# A file written this recently may be written again within the same filesystem timestamp tick and keep its size and
# inode, so it is read each time instead of cached (git's "racily clean" rule).
_RACY_NS = 2_000_000_000


def recently_modified(stamp: tuple) -> bool:
    """Whether any file in a `file_stamp` was modified within the racy window (or in the future)."""
    now = time.time_ns()
    return any(entry[1] is not None and now - entry[1] < _RACY_NS for entry in stamp)


def read_yaml(path: Path | str) -> Any:
    """`yaml.safe_load` of the file's text, parsed once per (path, mtime_ns, size) per process. Every call returns its
    own copy, so a caller that edits the result never changes what the next caller reads. Errors are not cached."""
    p = Path(path)
    st = p.stat()  # an absent file raises the OSError read_text would have
    key = (str(p), st.st_mtime_ns, st.st_size, st.st_ino)
    if key in _YAML_CACHE:
        return clone_data(_YAML_CACHE[key])
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not recently_modified((key,)):
        if len(_YAML_CACHE) >= _CACHE_LIMIT:
            _YAML_CACHE.clear()
        _YAML_CACHE[key] = clone_data(data)
    return data


_GIT_CACHE: dict[tuple, str] = {}
# Environment that moves or rewrites the repository git sees; a query under any of it is never cached.
_GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CEILING", "GIT_DISCOVERY", "GIT_NAMESPACE",
                  "GIT_OBJECT", "GIT_ALTERNATE", "GIT_REPLACE", "GIT_NO_REPLACE", "GIT_CONFIG", "GIT_INDEX")
# rev-parse flags whose answer is the repository's layout, not its contents.
_LAYOUT_FLAGS = frozenset({"--show-toplevel", "--path-format=absolute", "--git-common-dir", "--absolute-git-dir",
                           "--git-dir", "--is-inside-work-tree"})


def clear_caches() -> None:
    """Forget every process-level read cache in this module (tests that rebuild repositories or files in place)."""
    _YAML_CACHE.clear()
    _GIT_CACHE.clear()
    _COMMIT_CACHE.clear()


def _git_dirs(cwd: str) -> tuple[Path, Path, Path] | None:
    """(.git entry, this worktree's git dir, common git dir) found the way git walks up from `cwd`; None when
    the layout is not the plain files-backend one this cache understands."""
    start = Path(cwd)
    if (start / "HEAD").is_file() and (start / "objects").is_dir():
        return None  # cwd is itself a git dir (a bare repository): git does not walk up from it
    for d in (start, *start.parents):
        entry = d / ".git"
        try:
            if entry.is_dir():
                gitdir = entry
            elif entry.is_file():
                text = entry.read_text(encoding="utf-8").strip()
                if not text.startswith("gitdir:"):
                    return None
                gitdir = (d / text[len("gitdir:"):].strip()).resolve()
            else:
                continue
            common = gitdir
            pointer = gitdir / "commondir"
            if pointer.is_file():
                common = (gitdir / pointer.read_text(encoding="utf-8").strip()).resolve()
            if (common / "reftable").exists():
                return None
            return entry, gitdir, common
        except OSError:
            return None
    return None


def _git_query_stamp(cwd: Path | str, args: tuple[str, ...], env: dict | None, input_text: str | None):
    """A cache key for a read-only query whose answer is fixed by files this can stat cheaply, else None.

    Only two queries are cached: `rev-parse` of layout flags alone (the path layout, keyed on the `.git` entry's
    inode) and `rev-parse HEAD` (keyed on HEAD, the ref it names and packed-refs, which git replaces rather than
    edits). Anything else, or a GIT_* environment that redirects git, always runs."""
    if env is not None or input_text is not None or not args or args[0] != "rev-parse":
        return None
    layout = len(args) > 1 and all(a in _LAYOUT_FLAGS for a in args[1:])
    if not (layout or args == ("rev-parse", "HEAD")):
        return None
    if any(k.startswith(_GIT_REDIRECTS) for k in os.environ):
        return None
    here = os.path.abspath(str(cwd))
    found = _git_dirs(here)
    if found is None:
        return None
    entry, gitdir, common = found
    files = [common / "config"]
    try:
        if not layout:
            head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
            files += [gitdir / "HEAD", common / "packed-refs"]
            if head.startswith("ref:"):
                ref = head[len("ref:"):].strip()
                for loose in (common / ref, gitdir / ref):
                    if loose.is_file() and loose.read_text(encoding="utf-8").lstrip().startswith("ref:"):
                        return None  # a symbolic ref chain: the next link is not stamped
                    files.append(loose)
        # A `.git` directory is told apart by inode (its mtime moves with every git operation); a `.git` pointer
        # file is rewritten in place by `git worktree repair`, so its own stamp counts.
        entry_stamp = file_stamp([entry]) if entry.is_file() else entry.stat().st_ino
    except OSError:
        return None
    return (here, args, str(gitdir), str(common), entry_stamp, file_stamp(files))


# Answers about two fixed commits. They never change, so they are kept for the life of the process (#1698).
_COMMIT_CACHE: dict[tuple, Any] = {}
_COMMIT_CACHE_LIMIT = 8192
_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


def _commit_pair_key(cwd: Path | str, query: str, a: str, b: str) -> tuple | None:
    """A cache key for a question about two commits, or None when the answer could change: a name that is not a full
    sha, a GIT_* environment that redirects git, or a layout this module does not understand. A shallow clone's
    boundary is part of the key, because deepening it changes ancestry."""
    if not (_FULL_SHA.match(a or "") and _FULL_SHA.match(b or "")):
        return None
    if any(k.startswith(_GIT_REDIRECTS) for k in os.environ):
        return None
    found = _git_dirs(os.path.abspath(str(cwd)))
    if found is None:
        return None
    common = found[2]
    return query, str(common), file_stamp([common / "shallow"]), a, b


def _keep_commit_answer(key: tuple | None, answer: Any) -> None:
    if key is not None:
        if len(_COMMIT_CACHE) >= _COMMIT_CACHE_LIMIT:
            _COMMIT_CACHE.clear()
        _COMMIT_CACHE[key] = answer


def changed_files(cwd: Path | str, base: str, commit: str) -> frozenset[str]:
    """Files that differ between two commits; empty when git cannot say (that answer is not kept)."""
    key = _commit_pair_key(cwd, "changed", base, commit)
    if key is not None and key in _COMMIT_CACHE:
        return _COMMIT_CACHE[key]
    try:
        out = git(cwd, "diff", "--name-only", base, commit)
    except GitError:
        return frozenset()
    files = frozenset(out.split())
    _keep_commit_answer(key, files)
    return files


def diff_names(cwd: Path | str, *args: str) -> list[str]:
    """The changed paths of `git diff <args>`, each whole: a name with a space or a non-ASCII letter is one entry,
    neither split nor quoted. A byte that is not UTF-8 stays apart from every real character (`undecodable`). Raises
    when git fails."""
    argv = ("diff", "--name-only", "-z", *args)
    proc = subprocess.run(["git", "-C", str(cwd), *argv], capture_output=True)
    if proc.returncode:
        raise GitError(argv, proc.returncode, proc.stderr.decode(errors="replace").strip())
    return [name.decode("utf-8", "surrogateescape") for name in proc.stdout.split(b"\0") if name]


def undecodable(name: str) -> str | None:
    """How to print a `diff_names` entry that is not valid UTF-8, or None when it is."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return name.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    return None


def is_ancestor(cwd: Path | str, ancestor: str, descendant: str) -> bool:
    """Whether `ancestor` is reachable from `descendant`; False when git cannot say (that answer is not kept)."""
    key = _commit_pair_key(cwd, "ancestor", ancestor, descendant)
    if key is not None and key in _COMMIT_CACHE:
        return _COMMIT_CACHE[key]
    code = subprocess.run(["git", "-C", str(cwd), "merge-base", "--is-ancestor", ancestor, descendant],
                          capture_output=True).returncode
    if code in (0, 1):  # anything else is an error, such as a commit that is not here yet
        _keep_commit_answer(key, code == 0)
    return code == 0


def git(cwd: Path | str, *args: str, check: bool = True, env: dict | None = None,
        input_text: str | None = None) -> str:
    stamp = _git_query_stamp(cwd, args, env, input_text)
    if stamp is not None and stamp in _GIT_CACHE:
        return _GIT_CACHE[stamp]
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8",
                          env=env, input=input_text)
    if check and proc.returncode != 0:
        raise GitError(args, proc.returncode, proc.stderr.strip())
    out = proc.stdout.strip() if proc.returncode == 0 else ""
    if stamp is not None and proc.returncode == 0:
        if len(_GIT_CACHE) >= _CACHE_LIMIT:
            _GIT_CACHE.clear()
        _GIT_CACHE[stamp] = out
    return out


FALLBACK_IDENTITY = ("Auto Office", "office@localhost")


def commit_identity_env(repo: Path | str) -> dict:
    """GIT_AUTHOR_*/GIT_COMMITTER_* for commits Office makes on the operator's
    behalf. The identity is OFFICE_GIT_NAME/OFFICE_GIT_EMAIL when set, else the
    repo's own `git config user.name/user.email`, so a host that verifies the
    commit author (Vercel blocks a deployment when GitHub cannot match the
    email to an account) sees the operator. The placeholder identity is used
    only when neither is configured. Provenance travels in an `Office-Run:`
    trailer on the message instead."""
    name = os.environ.get("OFFICE_GIT_NAME") or git(repo, "config", "user.name", check=False)
    email = os.environ.get("OFFICE_GIT_EMAIL") or git(repo, "config", "user.email", check=False)
    if not (name and email):
        name, email = FALLBACK_IDENTITY
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def office_trailer(run_id: str) -> str:
    return f"Office-Run: {run_id}"


class GitError(RuntimeError):
    def __init__(self, args, code, stderr):
        super().__init__(f"git {' '.join(args)} failed ({code}): {stderr}")
        self.code = code
        self.stderr = stderr


def repo_identity(cwd: Path | str | None = None) -> tuple[Path, Path] | None:
    """(worktree toplevel, git common dir) for cwd, or None outside git.

    The common dir is the same for every worktree of one repository, so it is
    the key that groups runs by repository.
    """
    cwd = Path(cwd or os.getcwd())
    try:
        # One rev-parse for both answers (#1302): it fails as a whole outside a work tree.
        lines = git(cwd, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir").splitlines()
    except (GitError, OSError):
        return None
    if len(lines) != 2 or not lines[0] or not lines[1]:
        return None
    top, common = lines
    return Path(top).resolve(), Path(common).resolve()


def primary_checkout(common_dir: Path) -> Path:
    """The main worktree for a git common dir (`<repo>/.git` -> `<repo>`)."""
    return common_dir.parent if common_dir.name == ".git" else common_dir


def repository_anchor(common_dir: Path, *, checkout: Path | None = None) -> Path | None:
    """A durable Git cwd, verified against the run's common directory (#704).

    A linked checkout has its own git dir under the shared one; do not retain
    that caller-owned checkout as a run root. A primary checkout using
    --separate-git-dir is already durable and keeps its actual working root.
    Without a caller (recovery), only the common directory's primary root may
    replace a missing recorded path, and only if Git proves the same identity.
    """
    common_dir = common_dir.resolve()
    try:
        if checkout is not None:
            git_dir = git(checkout, "rev-parse", "--absolute-git-dir")
            if Path(git_dir).resolve() == common_dir:
                return checkout.resolve()
        anchor = primary_checkout(common_dir)
        actual = git(anchor, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if actual and Path(actual).resolve() == common_dir:
            return anchor
    except (GitError, OSError):
        pass
    return None
