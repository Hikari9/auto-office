"""Harness adapters: how to launch a routed role on an installed harness.

A seed adapter's `office_profiles` describe three launch forms:

- `worker`: planner/executor. May edit its own worktree and run commands.
- `reviewer`: read-only review whose final message is the verdict.
- `vision`: read-only review with image evidence attached.

A profile existing is not proof the route works. Visual capability counts only
after an image-sensitive conformance probe of the exact harness/model/effort
path passes (office.conformance).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import yaml

from office import hermes_access, paths, portable, read_scope
from office.util import atomic_write_json, sha256_obj

PROFILE_KINDS = ("worker", "reviewer", "vision")
_VERSION_TTL_SECONDS = 6 * 3600
_RESOLVED_EXE: dict[tuple[str, str], tuple[str | None, float]] = {}
_VERSION_MEMO: dict[tuple, tuple[str | None, float]] = {}
# An executable this small is identified by its bytes (with its mtime and size), so identical fake harnesses at
# different paths share one `--version` run; a larger one (a real binary) by its path, mtime and size.
_CONTENT_IDENTITY_MAX_BYTES = 64 * 1024


class AdapterError(RuntimeError):
    pass


def adapter_dir() -> Path:
    return paths.resources_root() / "adapters" / "seed"


def user_adapter_dir() -> Path:
    """User-level adapters (`office harness scaffold` writes here): a harness
    registered without a release. OFFICE_USER_ADAPTERS overrides the location."""
    raw = os.environ.get("OFFICE_USER_ADAPTERS")
    return Path(raw).expanduser() if raw else paths.user_config_path().parent / "adapters"


def user_adapter_files() -> list[Path]:
    d = user_adapter_dir()
    return sorted(d.glob("*.yaml")) if d.is_dir() else []


def _read(p: Path) -> dict | None:
    try:
        data = paths.read_yaml(p)
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _has_todo(node) -> bool:
    if isinstance(node, str):
        return "TODO" in node
    if isinstance(node, dict):
        return any(_has_todo(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_todo(v) for v in node)
    return False


def _file_stamp(paths_: list[Path]) -> tuple:
    return paths.file_stamp(paths_)


def files_stamp() -> tuple:
    """(path, mtime_ns, size) for every seed and user adapter file: a cheap
    per-process cache key that changes whenever an adapter file does."""
    return _file_stamp(sorted(adapter_dir().glob("*.yaml")) + user_adapter_files())


_SOURCES_CACHE: dict[tuple, dict] = {}


def load_sources() -> dict[str, tuple[dict, str, Path]]:
    """id -> (adapter, origin, path). Origin is `seed`, `user`, or
    `user-override`. A user adapter whose id names a seed adapter is ignored
    unless it sets `override_seed: true`. An unreadable user file, or a draft
    still holding a TODO, is skipped so it never reaches routing or stops a
    dispatch (`office harness validate <id>` reads it directly). Cached per
    process, keyed on the adapter files' mtimes and sizes; each caller gets its
    own copy, so editing a returned adapter never changes what the next caller reads."""
    key = files_stamp()
    cached = _SOURCES_CACHE.get(key)
    if cached is None:
        cached = _load_sources_uncached()
        _SOURCES_CACHE.clear()
        _SOURCES_CACHE[key] = cached
    return {aid: (paths.clone_data(adapter), origin, path) for aid, (adapter, origin, path) in cached.items()}


# Read-only reviewer flag sets Office has vetted, by harness executable. `reviewer_readonly_args` is
# security-relevant: it decides which flags a reviewer launches with and automatically grants the review
# capability, so an adapter's own text is never trusted. Only a form accepted here derives a profile; a
# harness is added only after its read-only flags are verified. pi: --tools is an allowlist of tool
# names, so only the read-only built-ins are accepted (bash cannot be limited to read-only commands).
PI_READONLY_TOOLS = frozenset({"read", "grep", "find", "ls"})


def _vetted_pi(args: list[str]) -> bool:
    if len(args) != 2 or args[0] != "--tools":
        return False
    tools = args[1].split(",")
    return bool(tools) and all(t in PI_READONLY_TOOLS for t in tools)


# Every other token of the worker argv a derived reviewer inherits. A worker argv carrying anything outside
# this set (--tools, -t, --tools=edit, --exclude-tools, --approve, ...) could override or widen the
# read-only allowlist, so the whole derived argv is checked and nothing is derived from it.
PI_WORKER_TOKENS = frozenset({"--print", "--no-approve", "--no-extensions", "--no-mcp", "--model", "--thinking",
                              "--no-session", "{model}", "{effort}"})

PI_FLAGS = frozenset({"--print", "--no-approve", "--no-extensions", "--no-mcp", "--no-session"})


def _pi_rendered_ok(argv: list[str]) -> bool:
    """The complete rendered pi reviewer argv: the vetted --tools pair first, then only the closed flag set and
    the values of --model and --thinking. Anything else (a second --tools, -t, --tools=x, assigned-session or
    resume args, a value that looks like a flag) is rejected."""
    if len(argv) < 2 or not _vetted_pi(argv[:2]):
        return False
    rest, i = argv[2:], 0
    while i < len(rest):
        tok = rest[i]
        if tok in PI_FLAGS:
            i += 1
        elif tok in ("--model", "--thinking") and i + 1 < len(rest) and not rest[i + 1].startswith("-"):
            i += 2
        else:
            return False
    return True


VETTED_READONLY_ARGS = {"pi": (_vetted_pi, PI_WORKER_TOKENS, _pi_rendered_ok)}


def check_rendered_reviewer_argv(adapter: dict, prof: dict | None, argv: list[str]) -> None:
    """Final gate on a read-only headless reviewer launch: the whole rendered argv (profile argv plus any
    assigned-session or resume args the runtime appended) must pass the harness's vetted checker. It covers a
    derived profile and an explicit one on a vetted harness that relies on the worktree guard instead of a
    sandbox (pi's explicit reviewer, #1027). The pane form is built separately and may also write its reply."""
    exe = os.path.basename(executable(adapter) or "")
    if not ((prof or {}).get("derived_readonly")
            or ((prof or {}).get("verify_worktree_unchanged") and exe in VETTED_READONLY_ARGS)):
        return
    vetted = VETTED_READONLY_ARGS.get(exe)
    # build_argv's list starts with the executable; the flags are everything after it.
    if vetted is None or not vetted[2](argv[1:] if argv and os.path.basename(argv[0]) == exe else argv):
        raise AdapterError(f"adapter {adapter.get('id')} derived read-only reviewer argv {argv} is not a vetted "
                           "read-only form; refusing to launch it")


def readonly_args_problem(adapter: dict) -> str | None:
    """Why `reviewer_readonly_args` cannot be trusted, or None when absent or vetted."""
    args = adapter.get("reviewer_readonly_args")
    if args is None:
        return None
    exe = os.path.basename(executable(adapter) or "")
    vet, worker_tokens, _ = VETTED_READONLY_ARGS.get(exe, (None, frozenset(), None))
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args) or not args:
        return "reviewer_readonly_args must be a non-empty list of strings"
    if vet is None:
        return (f"reviewer_readonly_args is only accepted for harnesses whose read-only flags Office has vetted "
                f"({', '.join(sorted(VETTED_READONLY_ARGS))}); {exe or 'this harness'} is not one. Write an explicit "
                "office_profiles.reviewer only for a harness with a verified read-only sandbox")
    if not vet(args):
        return f"reviewer_readonly_args {args} is not a vetted read-only form for {exe} (pi accepts --tools with only read,grep,find,ls)"
    if session_spec(adapter).get("id") == "assigned" or session_spec(adapter).get("assign_arg"):
        return ("the adapter assigns session ids (session.assign_arg), which the runtime would append after the vetted "
                "read-only flags; a derived reviewer is never session-bearing. Write an explicit office_profiles.reviewer")
    worker = ((adapter.get("office_profiles") or {}).get("worker") or {}).get("argv")
    extra = [str(t) for t in worker or [] if str(t) not in worker_tokens]
    if extra:
        return (f"the worker argv carries {extra}, which a derived {exe} reviewer would inherit after the vetted "
                f"read-only flags and could override them; the derived reviewer argv allows only {sorted(worker_tokens)}. "
                "Write an explicit office_profiles.reviewer instead")
    return None


def derive_reviewer_profile(adapter: dict) -> dict | None:
    """The generic read-only reviewer launch form for a harness with no verified isolation.

    An adapter that declares a worker profile and vetted `reviewer_readonly_args` (see
    `readonly_args_problem`) and no reviewer profile of its own gets one derived from the worker form:
    the same trust flags, model and effort pins, prompt and reply transport, headless only (no pane
    form), the read-only args first, and `verify_worktree_unchanged` so Office fails a review that
    changed the worktree as degraded."""
    profiles = adapter.get("office_profiles") or {}
    args = adapter.get("reviewer_readonly_args")
    worker = profiles.get("worker")
    if "reviewer" in profiles or not isinstance(worker, dict) or not isinstance(worker.get("argv"), list) \
            or not args or readonly_args_problem(adapter):
        return None
    # Closed construction: nothing is copied from the worker profile except the prompt transport and the wall
    # cap. include_arg, headless_resume_argv, interactive, agent_file and any other field never carry over.
    derived = {"argv": [*[str(a) for a in args], *[str(t) for t in worker["argv"]]], "prompt": worker.get("prompt"),
               "output": "stdout", "verify_worktree_unchanged": True, "derived_readonly": True}
    if isinstance(worker.get("max_minutes"), (int, float)) and not isinstance(worker.get("max_minutes"), bool):
        derived["max_minutes"] = worker["max_minutes"]
    return derived


def _with_derived_reviewer(data: dict) -> dict:
    if (derived := derive_reviewer_profile(data)) is not None:
        data.setdefault("office_profiles", {})["reviewer"] = derived
        caps = list(data.get("capabilities") or [])
        data["capabilities"] = caps if "review" in caps else [*caps, "review"]
    return data


def _load_sources_uncached() -> dict[str, tuple[dict, str, Path]]:
    out: dict[str, tuple[dict, str, Path]] = {}
    for p in sorted(adapter_dir().glob("*.yaml")):
        data = _with_derived_reviewer(paths.read_yaml(p) or {})
        out[data.get("id", p.stem)] = (data, "seed", p)
    for p in user_adapter_files():
        data = _read(p)
        if data is None or _has_todo(data):
            continue
        data = _with_derived_reviewer(data)
        aid = str(data.get("id") or p.stem)
        if aid in out and out[aid][1] == "seed":
            if data.get("override_seed") is not True:
                continue
            out[aid] = (data, "user-override", p)
        else:
            out[aid] = (data, "user", p)
    return out


def load_all() -> dict[str, dict]:
    return {aid: entry[0] for aid, entry in load_sources().items()}


def route_version(harness: str, adapter: dict, sources: dict | None = None) -> str:
    """The harness version a route's identity and trust key on. A user adapter
    that overrides a seed id is labelled `user-override-<hash>`: a non-numeric
    label never inherits trust earned by the seed under the real major, so its
    routes stay valid-unverified until a trust act names this label, and the
    label shows the override in every route explanation. Pass `sources`
    (load_sources()) when calling once per catalog row."""
    entry = (load_sources() if sources is None else sources).get(harness)
    if entry and entry[1] == "user-override":
        return "user-override-" + adapter_hash(entry[0]).split(":")[-1][:12]
    return harness_version(adapter) or "unknown"


def harness_ids(*, routed: bool = False) -> list[str]:
    """Adapters that can launch an Office role (they declare `office_profiles`),
    sorted. With `routed`, only those the catalog has a row for."""
    ids = sorted(aid for aid, a in load_all().items() if a.get("office_profiles"))
    if not routed:
        return ids
    from office import candidates
    used = {r.get("invocation_harness") for r in candidates.catalog_rows()}
    return [aid for aid in ids if aid in used]


def executables() -> set[str]:
    """Every adapter id and executable name, for recognising a harness process."""
    out = set()
    for aid, a in load_all().items():
        out.add(aid)
        exe = executable(a)
        if exe:
            out.add(os.path.basename(exe))
    return out


def adapter_hash(adapter: dict) -> str:
    return sha256_obj(adapter)


def profile(adapter: dict, kind: str) -> dict | None:
    return (adapter.get("office_profiles") or {}).get(kind)


def profile_for(adapter: dict | None, kind: str, model: str | None, effort: str | None) -> dict | None:
    """The `kind` launch profile for one exact route, or None.

    `model` is the invocation model id (the string Office passes as `{model}`). A profile that declares
    `routes` launches only those exact `<invocation model>@<effort>` routes, so a harness can open one
    route for a role without opening every model it serves (H4, #1178: agy reviews as Hydrogen@high, and since #1414 Neon medium and high, each under the user's own allow)."""
    prof = profile(adapter or {}, kind)
    if not prof or not isinstance(prof, dict):
        return prof or None
    routes = prof.get("routes")
    if routes is None:
        return prof
    return prof if isinstance(routes, list) and f"{model}@{effort}" in routes else None


def pane_capable(adapter: dict | None, kind: str) -> bool:
    """Whether this profile has a Herdr pane form (`herdr_kind` plus `interactive`); without one it runs headless.
    Executors and reviewers launch the same way (Rico, 2026-11-02; #1027): a reviewer profile is pane-capable
    exactly when the harness's worker profile is."""
    prof = profile(adapter or {}, kind) or {}
    return bool(prof.get("herdr_kind") and isinstance(prof.get("interactive"), dict))


def pane_hosts_supervisor(adapter: dict | None, kind: str) -> bool:
    """Whether the profile's pane form is the headless supervisor run in a visible pane (`interactive.supervisor:
    true`) rather than an interactive agent session. The harness still runs its headless form, so its stdout is
    the reply and nothing depends on an interactive write allowance (agy reviewer, H4 #1178)."""
    return bool(((profile(adapter or {}, kind) or {}).get("interactive") or {}).get("supervisor"))


def terminal_statuses_without_reply(adapter: dict | None, kind: str) -> set[str]:
    """Herdr statuses that mean this profile ended without producing its reply."""
    prof = profile(adapter or {}, kind) or {}
    statuses = (prof.get("interactive") or {}).get("terminal_statuses_without_reply") or []
    return {str(status) for status in statuses if isinstance(status, str) and status}


def session_spec(adapter: dict | None) -> dict:
    """How the adapter's harness yields a session id: `assigned` (Office passes
    one at launch via `assign_arg`), `detected` (read from hook payloads and
    herdr), or `none` (the harness exposes nothing). Undeclared reads as none."""
    spec = (adapter or {}).get("session") or {}
    return {**spec, "id": spec.get("id") or "none"}


def assigns_session(adapter: dict | None) -> bool:
    spec = session_spec(adapter)
    return spec["id"] == "assigned" and bool(spec.get("assign_arg"))


def session_output_pattern(adapter: dict | None) -> "re.Pattern[str] | None":
    """The adapter's `session.output_pattern` (one capture group, matched per
    line) when `output` is among its session sources: how a headless run's
    stream names its session id. A pattern that does not compile reads as none."""
    spec = session_spec(adapter)
    if spec["id"] != "detected" or "output" not in (spec.get("sources") or []) or not spec.get("output_pattern"):
        return None
    try:
        pattern = re.compile(str(spec["output_pattern"]))
    except re.error:
        return None
    return pattern if pattern.groups == 1 else None


def executable(adapter: dict) -> str | None:
    if not isinstance(adapter, dict):
        return None
    return (adapter.get("invocation") or {}).get("executable")


def installed(adapter: dict) -> bool:
    exe = executable(adapter)
    return bool(exe and shutil.which(exe))


def _executable_identity(path: Path, st: os.stat_result) -> tuple:
    """What a version result is keyed on: a small executable's content, mtime and size (the content is read each call,
    so an in-place rewrite is seen even when size and mtime did not move), else its path, mtime and size. An
    executable whose output depends on state outside the file is told apart by its mtime, as it always was."""
    if st.st_size <= _CONTENT_IDENTITY_MAX_BYTES:
        try:
            return ("content", hashlib.sha256(path.read_bytes()).hexdigest(), st.st_mtime_ns, st.st_size)
        except OSError:
            pass  # runnable but not readable: fall back to the file's stamp
    return ("path", str(path), st.st_mtime_ns, st.st_size)


def harness_version(adapter: dict) -> str | None:
    """`<harness> --version`, cached briefly so routing does not fork per call."""
    if not isinstance(adapter, dict):
        return None
    exe = executable(adapter)
    if not exe:
        return None
    path_env = os.environ.get("PATH", "")
    now = time.time()

    cached_res = _RESOLVED_EXE.get((exe, path_env))
    if cached_res and now - cached_res[1] < _VERSION_TTL_SECONDS:
        raw_path = cached_res[0]
    else:
        raw_path = shutil.which(exe)
        _RESOLVED_EXE[(exe, path_env)] = (raw_path, now)

    if not raw_path:
        return None

    try:
        resolved_path = Path(raw_path).resolve()
        st = resolved_path.stat()
        mtime = st.st_mtime_ns
        identity = _executable_identity(resolved_path, st)
    except OSError:
        _RESOLVED_EXE.pop((exe, path_env), None)
        return None

    cmd_list = (adapter.get("version_fingerprint") or {}).get("command") or [exe, "--version"]
    cmd_key = tuple(cmd_list)
    memo_key = (identity, cmd_key)

    cached_entry = _VERSION_MEMO.get(memo_key)
    if cached_entry and now - cached_entry[1] < _VERSION_TTL_SECONDS:
        return cached_entry[0]

    cache_path = paths.data_home() / "harness-versions.json"
    try:
        raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        cache = raw_cache if isinstance(raw_cache, dict) else {}
    except (OSError, ValueError):
        cache = {}

    entry = cache.get(exe) if isinstance(cache, dict) else None
    entry_at = entry.get("at") if isinstance(entry, dict) else None
    if (isinstance(entry, dict)
            and isinstance(entry_at, (int, float))
            and now - entry_at < _VERSION_TTL_SECONDS
            and entry.get("mtime_ns") == mtime
            and entry.get("path") == str(resolved_path)
            and entry.get("identity", list(identity)) == list(identity)
            and entry.get("command") == cmd_list):
        version = entry.get("version")
        _VERSION_MEMO[memo_key] = (version, entry_at)
        return version

    try:
        # Windows runs a `.cmd` harness shim only by its full path: reuse the one already resolved above.
        run_argv = ([raw_path, *cmd_list[1:]] if portable.IS_WINDOWS and cmd_list[:1] == [exe]
                    else portable.resolve_argv(cmd_list))
        proc = subprocess.run(run_argv, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        text = (out or err).splitlines()
        raw = text[0] if text else ""
    except (OSError, subprocess.SubprocessError):
        _VERSION_MEMO[memo_key] = (None, now)
        return None

    match = re.search(r"\d+\.\d+(\.\d+)?", raw)
    version = match.group(0) if match else (raw or None)
    cache[exe] = {
        "version": version,
        "at": now,
        "mtime_ns": mtime,
        "path": str(resolved_path),
        "identity": list(identity),
        "command": cmd_list,
    }
    try:
        atomic_write_json(cache_path, cache)
    except OSError:
        pass

    _VERSION_MEMO[memo_key] = (version, now)
    return version


def effort_value(adapter: dict, effort: str) -> str | None:
    mapping = adapter.get("effort_mapping") or {}
    return mapping.get(effort, effort)


PREFLIGHT_TIMEOUT_S = 20


def preflight_checks(adapter: dict, model: str) -> list[tuple[str, list[str]]]:
    """Named (check, argv) preflight commands for one launch of `model`, in
    declaration order, with `{model}` expanded to the pinned invocation slug."""
    spec = (adapter or {}).get("preflight") or {}
    return [(name, [str(a).replace("{model}", str(model)) for a in raw])
            for name, raw in spec.items() if isinstance(raw, (list, tuple)) and raw]


def _model_listed(text: str, slug: str) -> bool:
    """Whether a harness model listing offers `slug`. A `provider/id` slug must
    match a listed provider and model (adjacent columns or the joined form); a
    bare id must be a listed model. Unverifiable is not listed: a launch that
    cannot name the model it will run fails clearly instead of routing silently."""
    listed = [line.split() for line in (text or "").splitlines()]
    if "/" not in slug:
        return any(slug in tokens for tokens in listed)
    provider, _, name = slug.partition("/")
    return any((slug in tokens)
               or (len(tokens) >= 2 and tokens[0] == provider and tokens[1] == name)
               for tokens in listed)


def run_preflight(adapter: dict, model: str) -> tuple[bool, str]:
    """Run the adapter's preflight checks for one launch: (ok, detail). A
    `model_check` additionally requires the pinned slug in the harness's model
    list; every check must exit 0. This is the candidate's provider/model and
    credential validation on the dispatching host — a local probe recorded at
    registration time proves nothing about another host."""
    for name, argv in preflight_checks(adapter, model):
        try:
            proc = subprocess.run(portable.resolve_argv(argv), capture_output=True, text=True, timeout=PREFLIGHT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return False, f"preflight {name} timed out after {PREFLIGHT_TIMEOUT_S}s ({' '.join(argv)})"
        except (OSError, subprocess.SubprocessError):
            return False, f"preflight {name} could not run ({' '.join(argv)})"
        if proc.returncode != 0:
            detail = next((ln.strip() for ln in reversed((proc.stderr or proc.stdout or "").splitlines()) if ln.strip()), "")
            return False, (f"preflight {name} exited {proc.returncode}: {detail}" if detail
                           else f"preflight {name} exited {proc.returncode} ({' '.join(argv)})")
        if name == "model_check" and not _model_listed(proc.stdout, model):
            return False, (f"preflight model_check: {model} is not in the harness's model list on this host; "
                           "pin a listed provider/model (provider/id) or install it here")
    return True, ""


HERMES = "hermes"


def _is_hermes(adapter: dict | None) -> bool:
    return os.path.basename(executable(adapter or {}) or "") == HERMES


def launch_env(adapter: dict | None, env: dict[str, str]) -> dict[str, str]:
    """`env` as this harness's launch should see it: Hermes loses every HERMES_* variable but HERMES_HOME (they
    steer the model, provider, config and session, so a dispatch could run another route than the one pinned)."""
    return hermes_access.launch_env(env) if _is_hermes(adapter) else env


def shell_env_prelude(adapter: dict | None) -> str | None:
    """A shell line for a pane that clears what `launch_env` clears; None when the harness needs none."""
    return hermes_access.scrub_shell_line() if _is_hermes(adapter) else None


def pane_launch_env(adapter: dict | None, directory: Path) -> dict[str, str]:
    """Extra env a pane-hosted agent needs so Herdr can detect it. A git-installed Hermes is a shell wrapper
    around `python3 -I -c`, which Herdr cannot see; a shim in `directory` runs the launcher script instead."""
    return hermes_access.write_launcher_shim(directory / "bin") if _is_hermes(adapter) else {}


def classify_failure(adapter: dict | None, text: str) -> dict | None:
    """The adapter failure signature (id, attribution, pattern) matched by the tail of a failed run's output.
    Matching ignores the exit code: Hermes exits 2 for any failed turn, so the text decides whether the quota or
    the account is at fault and not the model."""
    tail = (text or "")[-4000:].lower()
    for sig in (adapter or {}).get("failure_signatures") or []:
        if isinstance(sig, dict) and sig.get("pattern") and str(sig["pattern"]).lower() in tail:
            return sig
    return None


def readback_problem(adapter: dict | None, prof: dict | None, slug: str, usage_path: Path | None, *, code: int | None) -> str | None:
    """Why a finished run's own report names a different route than `slug`, or None. Only a profile that declares
    `readback: hermes-usage` is checked. A clean exit must carry a report with completed=true; a failed run is judged only when it left one."""
    if (prof or {}).get("readback") != "hermes-usage" or usage_path is None:
        return None
    usage = hermes_access.read_usage(usage_path)
    if usage is None and code != 0:
        return None
    return hermes_access.readback_problem(slug, usage, require_completed=code == 0)


def toml_path(path: Path) -> str:
    """`path`, resolved, as a TOML basic string. Codex keys `projects` trust on
    the canonical path (macOS `/tmp` is `/private/tmp`), and a JSON string is a
    valid TOML basic string."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        resolved = Path(path)
    return json.dumps(str(resolved))


def build_argv(adapter: dict, kind: str, *, model: str, effort: str, cwd: Path,
               output: Path | None = None, images: list[Path] | None = None,
               include_dirs: list[Path] | None = None, session_id: str | None = None,
               resume_args: list[str] | None = None, usage_file: Path | None = None) -> tuple[list[str], dict]:
    """Return (argv, profile). Placeholders are substituted element-wise; the
    prompt never passes through a shell. `session_id` is appended through the
    adapter's `session.assign_arg` when the harness accepts an assigned id.
    `{provider}` and `{model_name}` split a `provider:model` slug (no provider: the flag before it is dropped);
    `{usage_file}` is where the harness writes its run report (`usage_file`, else beside the reply or cwd)."""
    prof = profile(adapter, kind)
    if not prof:
        raise AdapterError(f"adapter {adapter.get('id')} has no {kind} profile")
    if not profile_for(adapter, kind, model, effort):
        raise AdapterError(f"adapter {adapter.get('id')} {kind} profile launches only {prof.get('routes')}, "
                           f"not {model}@{effort}")
    exe = executable(adapter)
    mapped_effort = effort_value(adapter, effort)
    include_dirs = read_scope.with_read_dirs(kind, include_dirs, output)
    # The one directory a sandboxed reviewer may write: its dispatch dir, else cwd.
    sandbox_dir = Path(output).parent if output else Path(cwd)
    pinned_provider, model_name = hermes_access.expected_route(model)
    usage_path = usage_file or (Path(output).with_name("usage.json") if output else Path(cwd) / "usage.json")
    argv = [exe]
    for raw in prof.get("argv") or []:
        arg = str(raw)
        if arg == "{images}":
            for image in images or []:
                for piece in prof.get("image_arg") or []:
                    argv.append(str(piece).replace("{image}", str(image)))
            continue
        if arg == "{include_dirs}":
            for d in include_dirs or []:
                for piece in prof.get("include_arg") or []:
                    argv.append(str(piece).replace("{dir}", str(d)))
            continue
        if "{effort}" in arg and mapped_effort is None:
            # This harness has no knob for this effort: drop the flag and the
            # value that follows it, rather than passing a literal 'None'.
            if argv and argv[-1].startswith("-"):
                argv.pop()
            continue
        if arg == "{provider}" and not pinned_provider:
            if argv and argv[-1].startswith("-"):
                argv.pop()
            continue
        if "{output_dir}" in arg and not output:
            # No reply file (a worker): drop the flag that grants its directory.
            if argv and argv[-1].startswith("-"):
                argv.pop()
            continue
        if "{write_allow}" in arg:
            allow = read_scope.write_allows(output) if kind in read_scope.READER_KINDS else []
            arg = arg.replace("{write_allow}", "".join("," + r for r in allow))
        if "{write_deny}" in arg:
            deny = read_scope.write_denials(cwd, output) if kind in read_scope.READER_KINDS else []
            arg = arg.replace("{write_deny}", "".join("," + r for r in deny))
        granted = bool(output) and kind in read_scope.READER_KINDS
        # #1186: a reviewer whose host runs Claude Code's OS sandbox gets a safe shell inside it; elsewhere it
        # keeps the #1030 posture (the one submit command, the built-in read-only commands denied).
        shell = granted and read_scope.claude_sandbox_available()
        if "{sandbox_settings}" in arg:
            if not granted:
                if argv and argv[-1].startswith("-"):
                    argv.pop()
                continue
            # Appended as is: the JSON holds paths, which must not go through the placeholder substitution below.
            # Without a sandbox it still carries permissions.additionalDirectories (#1516), just no sandbox block.
            argv.append(arg.replace("{sandbox_settings}",
                                    read_scope.claude_sandbox_settings(cwd, output, include_dirs, sandbox=shell)))
            continue
        if "{submit_extension}" in arg:  # pi: the per-dispatch extension holding the one submit tool (#1231)
            if not granted:
                if argv and argv[-1].startswith("-"):
                    argv.pop()
                continue
            from office import review_submit
            argv.append(str(review_submit.pi_extension_path(output)))
            continue
        if "{submit_tool}" in arg:
            from office import review_submit
            arg = arg.replace("{submit_tool}", f",{review_submit.PI_SUBMIT_TOOL}" if granted else "")
        if "{submit_allow}" in arg:  # exactly one command, no wildcard (#1030 narrow grant)
            from office import review_submit
            arg = arg.replace("{submit_allow}", f",Bash({review_submit.submit_command(output)})" if granted else "")
        if "{bash_allow}" in arg:
            from office import review_submit
            allow = [r for c in review_submit.REVIEWER_TEST_BASH for r in (f"Bash({c})", f"Bash({c} *)")] if shell else []
            arg = arg.replace("{bash_allow}", "".join("," + r for r in allow))
        if "{bash_deny}" in arg:
            from office import review_submit
            cmds = review_submit.REVIEWER_BASH_DENY if shell else review_submit.CLAUDE_READONLY_BASH
            deny = [r for c in cmds for r in (f"Bash({c})", f"Bash({c} *)")] if granted else ["Bash"]
            arg = arg.replace("{bash_deny}", "".join("," + r for r in deny))
        arg = (arg.replace("{model}", model).replace("{effort}", mapped_effort or "")
               .replace("{provider}", pinned_provider or "").replace("{model_name}", model_name)
               .replace("{usage_file}", str(usage_path))
               .replace("{last_message}", str(Path(output).with_name("last-message.txt") if output else Path(cwd) / "last-message.txt"))
               .replace("{cwd_toml}", toml_path(cwd))
               .replace("{sandbox_dir_toml}", toml_path(sandbox_dir))
               .replace("{sandbox_dir}", str(sandbox_dir))
               .replace("{cwd}", str(cwd)).replace("{output_dir}", str(Path(output).parent) if output else "")
               .replace("{output}", str(output or "")))
        argv.append(arg)
    argv = permission_mode_argv(adapter, kind, argv)
    if session_id and assigns_session(adapter):
        argv.extend(str(a).replace("{session_id}", session_id) for a in session_spec(adapter)["assign_arg"])
    argv.extend(str(a) for a in resume_args or [])
    check_rendered_reviewer_argv(adapter, prof, argv)
    return argv, prof


CLAUDE_BYPASS, CLAUDE_AUTO = "bypassPermissions", "auto"


def permission_mode_argv(adapter: dict, kind: str, argv: list) -> list:
    """`argv` with the Claude worker's `--permission-mode bypassPermissions` swapped for `auto` when the user
    config sets claude.executor_permission_mode to auto, read at each launch. The seed adapter keeps its bytes
    (run pins hash them), so the swap happens here. Any other adapter, form or setting returns `argv` unchanged."""
    if adapter.get("id") != "claude" or kind != "worker":
        return argv
    from office import config
    if config.claude_executor_permission_mode() != "auto":
        return argv
    out = [str(a) for a in argv]
    for i, arg in enumerate(out):
        if arg == CLAUDE_BYPASS and i and out[i - 1] == "--permission-mode":
            out[i] = CLAUDE_AUTO
        elif arg == f"--permission-mode={CLAUDE_BYPASS}":
            out[i] = f"--permission-mode={CLAUDE_AUTO}"
    return out


def reviewer_env(adapter: dict, kind: str, *, cwd: Path, output: Path | None,
                 include_dirs: list[Path] | None = None) -> dict[str, str]:
    """Environment a reviewer launch needs for its per-dispatch permissions, from the
    profile's `agent_file` (`{format: opencode, name, env}`); {} when it declares none.
    opencode takes no permission flag, so the reviewer agent is written into the
    dispatch dir and `env` (OPENCODE_CONFIG_DIR) points the harness at it. The same
    env serves the pane and headless forms. Raises AdapterError when the file cannot
    be written, so the launch stops with a reason instead of running unfenced."""
    prof = profile(adapter, kind) or {}
    if prof.get("submit_grant") == "codex-rules" and output and kind in read_scope.READER_KINDS:
        _write_codex_submit_rules(adapter, kind, Path(output))
    if prof.get("submit_grant") == "pi-extension" and output and kind in read_scope.READER_KINDS:
        _write_pi_submit_extension(adapter, kind, Path(output))
    spec = prof.get("agent_file") or {}
    if not spec or not output or kind not in read_scope.READER_KINDS:
        return {}
    if spec.get("format") != "opencode":
        raise AdapterError(f"adapter {adapter.get('id')} {kind} agent_file format {spec.get('format')!r} is unknown")
    try:
        config_dir = read_scope.write_opencode_agent(spec["name"], Path(cwd), Path(output), include_dirs)
    except (OSError, KeyError) as exc:
        raise AdapterError(f"the {adapter.get('id')} {kind} agent file could not be written under "
                           f"{Path(output).parent}: {exc}") from exc
    return {spec.get("env") or "OPENCODE_CONFIG_DIR": str(config_dir)}


def _write_codex_submit_rules(adapter: dict, kind: str, output: Path) -> None:
    """The reviewer's own trusted project (its dispatch dir) carries one execpolicy rule: the exact submit command."""
    from office import review_submit
    rules = output.parent / ".codex" / "rules" / "office-review-submit.rules"
    try:
        rules.parent.mkdir(parents=True, exist_ok=True)
        rules.write_text(review_submit.codex_rules(output), encoding="utf-8")
    except OSError as exc:
        raise AdapterError(f"the {adapter.get('id')} {kind} submit rule could not be written under {output.parent}: "
                           f"{exc}") from exc


def _write_pi_submit_extension(adapter: dict, kind: str, output: Path) -> None:
    """The pi reviewer's dispatch dir carries one extension: the tool that runs the exact submit command (#1231)."""
    from office import review_submit
    path = review_submit.pi_extension_path(output)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(review_submit.pi_extension(output), encoding="utf-8")
    except OSError as exc:
        raise AdapterError(f"the {adapter.get('id')} {kind} submit extension could not be written under "
                           f"{output.parent}: {exc}") from exc


def headless_resume_args(adapter: dict, kind: str, session_id: str) -> list[str] | None:
    """Args appended to the headless argv to continue `session_id`, from the
    profile's `headless_resume_argv`; None when the harness declares no such form."""
    form = (profile(adapter, kind) or {}).get("headless_resume_argv")
    if not form or not session_id:
        return None
    return [str(a).replace("{session_id}", session_id) for a in form]


def resume_argv(adapter: dict, kind: str, *, session_id: str, model: str, effort: str, cwd: Path,
                include_dirs: list[Path] | None = None, output: Path | None = None) -> tuple[list[str], str] | None:
    """(agent args, herdr kind) that reopen `session_id` in a pane, or None when
    the profile declares no `interactive.resume_argv` (the harness cannot resume).
    The resume args follow the profile's interactive args, `{session_id}` filled in."""
    prof = profile(adapter, kind) or {}
    form = (prof.get("interactive") or {}).get("resume_argv")
    if not form or not session_id:
        return None
    base = interactive_argv(adapter, kind, model=model, effort=effort, cwd=cwd, include_dirs=include_dirs, output=output)
    if base is None:
        return None
    args, herdr_kind = base
    return args + [str(a).replace("{session_id}", session_id) for a in form], herdr_kind


def interactive_argv(adapter: dict, kind: str, *, model: str, effort: str, cwd: Path,
                     include_dirs: list[Path] | None = None, output: Path | None = None,
                     session_id: str | None = None) -> tuple[list[str], str] | None:
    """(agent args, herdr kind) for a pane-hosted interactive session, or None
    when the profile has no interactive form. The args follow `herdr agent
    start ... --`, so the executable itself is not included."""
    prof = profile(adapter, kind) or {}
    inter = prof.get("interactive") or {}
    if not prof.get("herdr_kind") or not inter.get("argv"):
        return None
    form = {"argv": inter["argv"], "include_arg": prof.get("include_arg")}
    if "routes" in prof:
        form["routes"] = prof["routes"]  # the pane form keeps the profile's route scope (H4, #1178)
    argv, _ = build_argv({**adapter, "office_profiles": {kind: form}}, kind,
                         model=model, effort=effort, cwd=cwd, include_dirs=include_dirs, output=output,
                         session_id=session_id)
    return argv[1:], prof["herdr_kind"]
