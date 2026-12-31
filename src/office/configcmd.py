"""`office config` (git-config style editing) and `office setup` (its interactive form).

Both edit the user file (paths.user_config_path(): ~/.config/auto-office/config.yaml unless XDG_CONFIG_HOME or
OFFICE_USER_CONFIG says otherwise) or, with --repo, the
repo file (.auto-office/config.yaml). They write only what the person set, never
the shipped defaults, so a later release can still change a default. Every edit
is resolved and validated before it is written, and a running run keeps the
policy it pinned at start.
"""
from __future__ import annotations

import difflib
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import yaml

from office import adapters, candidates, db, paths, portable, route_policy, state
from office import config as cfg
from office.result import Result
from office.state import OfficeError, Refused

SEED_KEY = re.compile(r"^roles\.([^.]+)\.preferred_seed$")
ROUTE_SPEC = re.compile(r"^(?:(?P<harness>[A-Za-z0-9_.-]+)/)?(?P<model>[A-Za-z0-9_.-]+)(?:@(?P<effort>[a-z]+))?$")
# The roles setup asks about, in the order a run uses them.
SETUP_ROLES = (
    ("planner", "Planner (writes the plan)"),
    ("plan_reviewer", "Plan reviewer"),
    ("executor", "Executor (soft preference; floors and quota still apply)"),
    ("code_reviewer", "Code reviewer"),
    ("visual_reviewer", "Visual reviewer"),
)


def _usage(message: str, next_step: str | None = None) -> OfficeError:
    return OfficeError("usage", message, next_step=next_step, exit_code=2)


# ------------------------------------------------------------------ routes

def parse_route(spec: str) -> dict:
    """`[harness/]model[@effort]`, the same form `office dispatch --as` takes."""
    m = ROUTE_SPEC.match(spec.strip())
    if not m:
        raise _usage(f"not a route: {spec!r} (expected [harness/]model[@effort], e.g. claude/sonnet@high)")
    out = {"model_id": m["model"]}
    if m["harness"]:
        out["harness"] = m["harness"]
    if m["effort"]:
        out["effort"] = m["effort"]
    return out


def format_route(entry: dict) -> str:
    return (f"{entry['harness']}/" if entry.get("harness") else "") + str(entry["model_id"]) \
        + (f"@{entry['effort']}" if entry.get("effort") else "")


def parse_seed(text: str) -> list[dict]:
    return [parse_route(part) for part in text.split(",") if part.strip()]


def _simple_seed(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(e, dict) and "model_id" in e
                                           and set(e) <= {"model_id", "harness", "effort"} for e in value)


def _role_requires(config: dict | None, role: str | None) -> set[str]:
    """The capabilities a route must declare to serve `role` (config roles.<role>.required_capabilities).
    `vision` is left out: routing adds it only once proven for the candidate, never from the adapter."""
    if not role:
        return set()
    return set(candidates.role_policy(config or {}, role).get("required_capabilities") or []) - {"vision"}


def _row_serves(row: dict, required: set[str]) -> bool:
    """Whether the harness behind a catalog row declares every capability the role needs."""
    if not required:
        return True
    adapter = adapters.load_all().get(row.get("invocation_harness") or "")
    return required <= set((adapter or {}).get("capabilities") or [])


def _user_allowed_seed(entry: dict, role: str | None, config: dict | None) -> bool:
    """Whether the user's own exact allow covers this exact seed route for this role.

    An allow lifts a catalog `dispatchable: false` at routing time (#845), so a seed may order such a
    route too (H3, #1168: the user-allowed agy/gemini-4-hydrogen@high code reviewer). Routing still
    applies every gate, including the Hydrogen exact-probe veto; the seed only sets order."""
    if not role or not config or not (entry.get("harness") and entry.get("effort")):
        return False
    from office import route_policy, route_probe
    try:
        cand = route_probe.candidate_from_spec(format_route(entry))
    except Exception:  # noqa: BLE001 - an unresolvable spec is simply not allowed
        return False
    rule = route_policy.user_allows(cand, role, [route_policy.user_policy(config)])
    return bool(rule and route_policy._is_exact_spec(rule.get("rule")))


def validate_seed(entries: list[dict], *, role: str | None = None, config: dict | None = None) -> list[str]:
    """Problems with seed entries against the shipped catalog (empty when valid).
    With a role, an entry must also be a route that role can actually use: a
    builder-only harness is not a planner or reviewer preference."""
    rows = candidates.catalog_rows()
    models = sorted({r["model_id"] for r in rows})
    required = _role_requires(config, role)
    problems = []
    for e in entries:
        if not isinstance(e, dict) or not e.get("model_id"):
            problems.append(f"{e!r}: each entry needs a model_id")
            continue
        label = format_route(e)
        same_model = [r for r in rows if r["model_id"] == e["model_id"]]
        if not same_model:
            near = difflib.get_close_matches(e["model_id"], models, n=3)
            problems.append(f"{label}: unknown model {e['model_id']!r}" + (f" (did you mean {', '.join(near)}?)" if near else ""))
            continue
        if e.get("harness") and not any(r.get("invocation_harness") == e["harness"] for r in same_model):
            have = sorted({r.get("invocation_harness") for r in same_model if r.get("invocation_harness")})
            problems.append(f"{label}: {e['model_id']} runs on {', '.join(have)}, not {e['harness']}")
            continue
        # An alias (opus, sonnet) follows the newest concrete model, so any effort that harness offers is valid.
        pool = same_model
        if any(r.get("alias_family") for r in same_model):
            pool = [r for r in rows if r.get("invocation_harness") in {x.get("invocation_harness") for x in same_model}]
        pool = [r for r in pool if e.get("harness") in (None, r.get("invocation_harness"))]
        if not any(r.get("dispatchable") is not False for r in pool) and not _user_allowed_seed(e, role, config):
            problems.append(f"{label}: {e['model_id']} is not dispatchable (its catalog row is disabled or superseded)")
            continue
        if required and not any(_row_serves(r, required) for r in pool):
            have = sorted({r.get("invocation_harness") for r in pool})
            problems.append(f"{label}: {', '.join(have)} cannot serve role {role} "
                            f"(needs capabilities {sorted(required)})")
            continue
        if not e.get("effort"):
            continue
        if not any(r.get("effort") == e["effort"] for r in pool):
            have = sorted({r.get("effort") for r in pool if r.get("effort")})
            problems.append(f"{label}: no {e['effort']} effort for {e['model_id']} (known: {', '.join(have)})")
    return problems


# ------------------------------------------------------------------ files

def _tier_path(tier: str, cwd: Path | None) -> Path:
    if tier == "user":
        return paths.user_config_path()
    ident = paths.repo_identity(cwd)
    if ident is None:
        raise _usage("--repo needs a git repository", next_step="cd into the repository, or edit the user file (--user)")
    return cfg.config_paths(ident[0])["repo"]


def _repo_root(cwd: Path | None) -> Path | None:
    ident = paths.repo_identity(cwd)
    return ident[0] if ident else None


def _load(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise OfficeError("config-unreadable", f"{path} is not valid YAML ({str(exc).splitlines()[0]})",
                          next_step="fix it by hand: office config --edit")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise OfficeError("config-unreadable", f"{path} must be a YAML mapping",
                          next_step="fix it by hand: office config --edit")
    return data


def _write(path: Path, data: dict) -> str | None:
    """Write atomically. YAML round-tripping drops comments, so a file that has
    any is copied to <name>.bak first. Returns the backup path, if one was made."""
    backup = None
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        if any(line.lstrip().startswith("#") for line in text.splitlines()):
            backup = f"{path}.bak"
            shutil.copy2(path, backup)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, default_flow_style=False) if data else "{}\n", encoding="utf-8")
    portable.replace(tmp, path)
    return backup


def _get_path(data: Any, parts: list[str]) -> tuple[bool, Any]:
    for part in parts:
        if not isinstance(data, dict) or part not in data:
            return False, None
        data = data[part]
    return True, data


def _set_path(data: dict, parts: list[str], value: Any) -> None:
    node = data
    for part in parts[:-1]:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


def _unset_path(data: dict, parts: list[str]) -> bool:
    stack: list[tuple[dict, str]] = []
    node = data
    for part in parts[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            return False
        stack.append((node, part))
        node = nxt
    if parts[-1] not in node:
        return False
    del node[parts[-1]]
    for parent, part in reversed(stack):  # prune parents the unset emptied
        if parent[part]:
            break
        del parent[part]
    return True


def _leaves(data: Any, prefix: str = "") -> list[tuple[str, Any]]:
    if isinstance(data, dict) and data:
        return [leaf for k, v in data.items() for leaf in _leaves(v, f"{prefix}.{k}" if prefix else str(k))]
    return [(prefix, data)]


# ------------------------------------------------------------------ validation

def _check_key(key: str, tier: str, force: bool) -> None:
    parts = key.split(".")
    default = cfg.load_yaml(cfg.default_config_path()) or {}
    if parts[0] in cfg.NON_CONFIGURABLE_KEYS:
        raise _usage(f"{parts[0]} is not configurable")
    if parts[0] not in default:
        near = difflib.get_close_matches(parts[0], [k for k in default if k not in cfg.NON_CONFIGURABLE_KEYS], n=3)
        raise _usage(f"unknown config key {parts[0]!r}" + (f" (did you mean {', '.join(near)}?)" if near else ""),
                     next_step="office config --list --all")
    if tier == "repo" and key == "paths.runs_db":
        raise _usage("paths.runs_db is machine-level; a repo may not move it", next_step="office config --user paths.runs_db <path>")
    if tier == "repo" and parts[0] == cfg.CLAUDE_PERMISSION_KEY:
        raise _usage(f"{key} is user-level; a repo may not set it",
                     next_step=f"office config --user {key} <value>")
    if tier == "repo" and parts[0] == "onboarding":
        raise _usage("onboarding state is user-level; a repo may not set it", next_step="office onboard")
    if force:
        return
    node: Any = default
    for i, part in enumerate(parts):
        if not isinstance(node, dict):
            break  # below a scalar or list: the value check decides
        if part not in node:
            if i == 2 and parts[0] == "roles" and part in ("preferred_seed", "preferred_seed_by_size"):
                break  # any role may carry a seed, though only some ship one
            near = difflib.get_close_matches(part, list(node), n=3)
            where = ".".join(parts[:i]) or "the top level"
            raise _usage(f"unknown config key {key!r}: {where} has no {part!r}"
                         + (f" (did you mean {', '.join(near)}?)" if near else ""),
                         next_step="office config --list --all, or --force to set it anyway")
        node = node[part]


def _validate(new: dict, tier: str, cwd: Path | None) -> list[str]:
    """Resolve the files as they would be after the edit; return warnings the
    edited tier produced. Raises OfficeError when the result is invalid."""
    root = _repo_root(cwd)
    files = cfg.read_files(root)
    try:
        old = yaml.safe_load(files.get(tier) or "") or {}
    except yaml.YAMLError:
        old = {}
    old_roles = (old.get("roles") or {}) if isinstance(old, dict) and isinstance(old.get("roles"), dict) else {}
    files[tier] = yaml.safe_dump(new, sort_keys=False)
    try:
        effective, warnings = cfg.resolve(root, files=files)
    except ValueError as exc:
        raise _usage(f"that value is invalid: {exc}")
    bad = [w for w in warnings if w.get("tier") == tier and w.get("reason") == "type-mismatch-ignored"]
    if bad:
        w = bad[0]
        raise _usage(f"{w['key']} must be a {w['expected']}, not a {w['got']}")
    policy = effective.get("cost_policy") or {}
    if policy.get("default") not in (policy.get("available") or []):
        raise _usage(f"cost_policy.default must be one of {', '.join(policy.get('available') or [])}")
    # Only what this edit changes: a shipped default, or a seed this edit leaves
    # as it was, is not the edit's to reject (#874). Otherwise one stale entry
    # blocks every write, including the write that removes it.
    stale = []
    for role, conf in (new.get("roles") or {}).items():
        seed = (conf or {}).get("preferred_seed") or [] if isinstance(conf, dict) else []
        problems = validate_seed(seed, role=role, config=effective) if seed else []
        if not problems:
            continue
        before = old_roles.get(role)
        if isinstance(before, dict) and (before.get("preferred_seed") or []) == seed:
            stale.append(f"roles.{role}.preferred_seed: " + "; ".join(problems)
                         + f" (already set; office config --{tier} roles.{role}.preferred_seed <routes> replaces it)")
            continue
        raise _usage(f"roles.{role}.preferred_seed: " + "; ".join(problems),
                     next_step=f"office config --{tier} roles.{role}.preferred_seed <routes> with only known routes; "
                               "office setup lists them (type ? at a prompt)")
    return stale + [f"{w['key']}: {w['reason']}" for w in warnings if w.get("tier") == tier]


def _coerce(key: str, raw: str) -> Any:
    if SEED_KEY.match(key) and not raw.lstrip().startswith(("[", "{")):
        return parse_seed(raw)
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw


def _show(key: str, value: Any) -> str:
    if SEED_KEY.match(key) and _simple_seed(value):
        return ",".join(format_route(e) for e in value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (dict, list)):
        return yaml.safe_dump(value, default_flow_style=True, width=10**6).strip()
    return str(value)


# ------------------------------------------------------------------ office config

def config(*, key: str | None, value: str | None, tier: str | None, unset: bool = False, list_: bool = False,
           all_: bool = False, edit: bool = False, path: bool = False, origin: bool = False, force: bool = False,
           cwd: Path | None = None) -> Result:
    cwd = cwd or Path.cwd()
    if path:
        tiers = [tier] if tier else ["user", "repo"]
        lines = []
        for t in tiers:
            try:
                p = _tier_path(t, cwd)
            except OfficeError:
                if tier:
                    raise
                continue
            lines.append(f"{t}\t{p}" if len(tiers) > 1 else str(p))
        return Result(lines=lines, data={"paths": lines})
    if edit:
        target = _tier_path(tier or "user", cwd)
        if not (editor := os.environ.get("VISUAL") or os.environ.get("EDITOR")):
            raise _usage("set $EDITOR to use --edit", next_step=f"edit {target} by hand")
        target.parent.mkdir(parents=True, exist_ok=True)
        notes = paths.stranded_user_config_notes()
        subprocess.run([*shlex.split(editor), str(target)], check=False)
        _validate(_load(target), tier or "user", cwd)
        return Result(lines=[f"edited {target}"], next="office config --list", notices=notes)
    if list_:
        return _list(tier, all_, origin, cwd)
    if unset:
        if key is None or value is not None:
            raise _usage("usage: office config --unset <key>")
        return _unset(key, tier or "user", cwd)
    if key is None:
        raise _usage("usage: office config <key> [<value>] | --list | --unset <key> | --edit | --path",
                     next_step="office config --list")
    if value is None:
        return _get(key, tier, origin, cwd)
    return _set(key, value, tier or "user", force, cwd)


def _effective_with_origin(key: str, tier: str | None, cwd: Path) -> tuple[bool, Any, str]:
    parts = key.split(".")
    root = _repo_root(cwd)
    if tier:
        ok, v = _get_path(_load(_tier_path(tier, cwd)), parts)
        return ok, v, tier
    files = cfg.read_files(root)
    effective, _ = cfg.resolve(root, files=files)
    ok, v = _get_path(effective, parts)
    where = "default"
    for t in ("repo", "user"):  # the repo file wins over the user file
        if files.get(t) is not None and _get_path(yaml.safe_load(files[t]) or {}, parts)[0]:
            where = t
            break
    return ok, v, where


RESERVE_KEY = "quota.reserve_percent"


def _pct(value) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def _reserve_lines(by_role: dict, origins: dict[str, str]) -> list[str]:
    """One line per reserve family: the protected percent and the layer it came from."""
    roles = {fam: sorted(r for r, f in cfg.RESERVE_KEY_BY_ROLE.items() if f == fam) for fam in cfg.RESERVE_FAMILIES}
    return [f"{fam}: {_pct(by_role.get(fam))}%  ({origins[fam]}; roles {', '.join(roles[fam])})" for fam in cfg.RESERVE_FAMILIES]


def _get_reserves(cwd: Path) -> Result:
    root = _repo_root(cwd)
    files = cfg.read_files(root)
    effective, _ = cfg.resolve(root, files=files)
    by_role = (effective.get("quota") or {}).get("reserve_percent_by_role") or {}
    origins = cfg.reserve_origins(files)
    other = (effective.get("quota") or {}).get("reserve_percent")
    lines = _reserve_lines(by_role, origins) + [f"other roles: {_pct(other)}%  (quota.reserve_percent)"]
    return Result(lines=lines, data={"key": RESERVE_KEY, "value": other, "by_role": by_role, "origins": origins})


def _get(key: str, tier: str | None, origin: bool, cwd: Path) -> Result:
    if key == RESERVE_KEY and tier is None:
        return _get_reserves(cwd)
    ok, value, where = _effective_with_origin(key, tier, cwd)
    if not ok:
        raise OfficeError("not-set", f"{key} is not set" + (f" in the {tier} file" if tier else ""), exit_code=1,
                          next_step="office config --list --all")
    text = _show(key, value)
    return Result(lines=[f"{where}\t{text}" if origin else text], data={"key": key, "value": value, "origin": where})


def _list(tier: str | None, all_: bool, origin: bool, cwd: Path) -> Result:
    root = _repo_root(cwd)
    rows: list[tuple[str, str, Any]] = []
    if all_ and not tier:
        effective, _ = cfg.resolve(root)
        files = {t: _load_quiet(p) for t, p in cfg.config_paths(root).items()}
        for k, v in _leaves({k: v for k, v in effective.items() if k not in cfg.NON_CONFIGURABLE_KEYS}):
            where = next((t for t in ("repo", "user") if t in files and _get_path(files[t], k.split("."))[0]), "default")
            rows.append((where, k, v))
    else:
        for t in ([tier] if tier else ["user", "repo"]):
            try:
                data = _load(_tier_path(t, cwd))
            except OfficeError:
                if tier:
                    raise
                continue
            rows += [(t, k, v) for k, v in _leaves(data) if k]
    lines = [f"{w}\t{k}={_show(k, v)}" if origin else f"{k}={_show(k, v)}" for w, k, v in rows]
    return Result(lines=lines or ["(nothing set)"], next=None if lines else "office config <key> <value>, or office setup",
                  data={"settings": [{"origin": w, "key": k, "value": v} for w, k, v in rows]})


def _load_quiet(path: Path) -> dict:
    try:
        return _load(path)
    except OfficeError:
        return {}


def _set(key: str, raw: str, tier: str, force: bool, cwd: Path) -> Result:
    _check_key(key, tier, force)
    target = _tier_path(tier, cwd)
    data = _load(target)
    value = _coerce(key, raw)
    _set_path(data, key.split("."), value)
    warnings = _validate(data, tier, cwd)
    notes = paths.stranded_user_config_notes()
    backup = _write(target, data)
    res = Result(lines=[f"set {key}={_show(key, value)} ({tier})", f"wrote {target}"], next=_applies_next(),
                 data={"key": key, "value": value, "tier": tier, "path": str(target)})
    res.notices += [f"warning: {w}" for w in warnings] + notes
    if backup:
        res.notices.append(f"note: comments in {target} are not kept; the original is at {backup}")
    return res


def _unset(key: str, tier: str, cwd: Path) -> Result:
    target = _tier_path(tier, cwd)
    data = _load(target)
    if not _unset_path(data, key.split(".")):
        raise OfficeError("not-set", f"{key} is not set in the {tier} file", exit_code=1,
                          next_step="office config --list")
    _validate(data, tier, cwd)
    notes = paths.stranded_user_config_notes()
    backup = _write(target, data)
    res = Result(lines=[f"unset {key} ({tier}); the default applies again unless another file sets it", f"wrote {target}"],
                 next=_applies_next(), data={"key": key, "tier": tier, "path": str(target)}, notices=notes)
    if backup:
        res.notices.append(f"note: comments in {target} are not kept; the original is at {backup}")
    return res


def _applies_next() -> str:
    return "new runs pick this up; a running run keeps the policy it pinned (office start)"


# ------------------------------------------------------------------ a run's routing (#308)

def _repin_target(con, run_arg: str | None, quote: str | None, flag: str) -> tuple[dict, Path, dict, dict]:
    """The running run a re-pin moves, with its repo, config files and live resolved config. Only the
    orchestrator re-pins, only on the user's words, and only a live run."""
    if os.environ.get("OFFICE_DISPATCH_ID") or os.environ.get("OFFICE_ROLE"):
        what = {"--apply-routing": "routing", "--apply-quota": "quota"}.get(flag, "verification limits")
        raise Refused(f"worker-cannot-{flag[2:]}", f"a worker cannot re-pin a run's {what}; the orchestrator does, on the user's words")
    if not run_arg:
        raise _usage(f"{flag} needs --run <id>", next_step="office list shows run ids")
    run = state.find_run(con, run_arg)
    if run is None:
        raise _usage(f"no run {run_arg!r}", next_step="office list shows run ids")
    if not (quote or "").strip():
        raise _usage(f'{flag} records the user\'s words (--quote "<words>")',
                     next_step=f"office config --run {run['id'][:8]} {flag} --quote \"<words>\"")
    if state.is_terminal(run):
        raise Refused("run-terminal", f"run is {run['phase']}; its pinned config is no longer used")
    root = Path(run["repo_root"]) if run.get("repo_root") else None
    if root is None or not root.is_dir():
        raise OfficeError("repo-missing", f"run {run['id'][:8]}'s repository ({root or 'unrecorded'}) is gone; its repo config cannot be read",
                          next_step="restore the repository, then retry")
    files = cfg.read_files(root)
    try:
        live, _ = cfg.resolve(root, files=files)
    except ValueError as exc:
        raise OfficeError("bad-config", f"config is invalid: {exc}", next_step="fix the config files, then retry")
    return run, root, files, live


def _block_diff(before: Any, after: Any, block: str) -> list[str]:
    """One `key: before -> after` line per leaf of `block` that a re-pin changes."""
    old, new = dict(_leaves(before, block)), dict(_leaves(after, block))
    return [f"{k}: {_show(k, old.get(k))} -> {_show(k, new.get(k))}" for k in [*old, *(k for k in new if k not in old)]
            if old.get(k) != new.get(k)]


def apply_run_routing(con, run_arg: str | None, quote: str | None) -> Result:
    """Re-pin a run's `roles` and `routing` from the current config files:
    the opt-in that moves a running run off the routing it pinned at start.
    Later dispatches route from the re-pinned policy; the drift notice then has
    nothing left to report for those blocks. The pinned `quota` is left alone:
    it moves only through `apply_run_quota`. `quote` is the user's words authorizing it."""
    run, repo, files, live = _repin_target(con, run_arg, quote, "--apply-routing")
    cfg.require_supported_gear(run.get("gear"))
    policy = dict(run.get("policy") or {})
    blocks = ("roles", "routing")
    changed = [b for b in blocks if policy.get(b) != live.get(b)]
    if policy.get(route_policy.PROVENANCE_KEY) != live[route_policy.PROVENANCE_KEY] and "routing" not in changed:
        changed.append("routing")
    short = run["id"][:8]
    recorded = policy.get(cfg.FILE_BLOCKS_KEY)
    now = cfg.file_blocks(repo, files) if recorded is not None else None
    # The roles baseline is stale when a file edit resolves to the same roles (e.g. the pinned seed
    # written back): nothing re-pins, but config_drift still reads the file as drift until re-recorded.
    rebaseline = recorded is not None and any(
        (now.get(t) or {}).get("roles") != (recorded.get(t) or {}).get("roles") for t in ("user", "repo"))
    if not changed and not rebaseline:
        return Result(lines=[f"run {short} already routes from the current config files; nothing changed"])
    diff = [line for b in changed if b in blocks for line in _block_diff(policy.get(b), live.get(b), b)]
    if changed:
        policy.update({b: live.get(b) for b in blocks})
        policy[route_policy.PROVENANCE_KEY] = live[route_policy.PROVENANCE_KEY]
        policy[route_policy.DIGEST_KEY] = route_policy.policy_digest(policy)
    if rebaseline:
        # The drift baseline for roles follows the re-pin, so a later edit still reads as drift.
        for tier in ("user", "repo"):
            base = {k: v for k, v in (recorded.get(tier) or {}).items() if k != "roles"}
            if "roles" in now.get(tier, {}):
                base["roles"] = now[tier]["roles"]
            recorded[tier] = base
    if changed:
        msg = f"run {short} re-pinned {' and '.join(changed)} from the config files"
        line = f"run {short} re-pinned {' and '.join(changed)} from the config files (\"{quote.strip()}\")"
    else:
        msg = f"run {short} re-recorded its drift baseline from the config files; nothing re-pinned"
        line = f"run {short} re-recorded its drift baseline from the config files; its routing already matches (\"{quote.strip()}\")"
    with db.transaction(con, run["id"]):
        state.update_run(con, run["id"], policy=policy)
        state.emit(con, run, "run.routing_applied", msg,
                   payload={"quote": quote.strip(), "changed": changed})
    return Result(lines=[line, *(f"  {d}" for d in diff)],
                  next="later dispatches of this run route from the re-pinned policy" if changed else None,
                  data={"run": run["id"], "changed": changed, "diff": diff})


def apply_run_quota(con, run_arg: str | None, quote: str | None) -> Result:
    """Re-pin a run's `quota` (`reserve_percent`, `reserve_percent_by_role`, the daily dispatch budget)
    from the current config files, on the user's words. Separate from `apply_run_routing` (#1562): routing
    choices must not silently move the reserves a run pinned, and a lowered reserve still needs a way to
    reach a live run."""
    run, _repo, _files, live = _repin_target(con, run_arg, quote, "--apply-quota")
    cfg.require_supported_gear(run.get("gear"))
    policy = dict(run.get("policy") or {})
    short = run["id"][:8]
    if policy.get("quota") == live.get("quota"):
        return Result(lines=[f"run {short} already uses the current quota; nothing changed"])
    diff = _block_diff(policy.get("quota"), live.get("quota"), "quota")
    policy["quota"] = live.get("quota")
    policy[route_policy.DIGEST_KEY] = route_policy.policy_digest(policy)
    with db.transaction(con, run["id"]):
        state.update_run(con, run["id"], policy=policy)
        state.emit(con, run, "run.quota_applied", f"run {short} re-pinned quota from the config files",
                   payload={"quote": quote.strip(), "changed": ["quota"]})
    return Result(lines=[f"run {short} re-pinned quota from the config files (\"{quote.strip()}\")", *(f"  {d}" for d in diff)],
                  next="later dispatches of this run route from the re-pinned quota",
                  data={"run": run["id"], "changed": ["quota"], "diff": diff})


# The verification limits a running run may re-pin (#755): how long a check may run and how many run at once.
# Retry, recapture and round caps stay pinned: they decide verdicts, not whether a check can finish.
VERIFICATION_REPIN = ("check_timeout_seconds", "full_suite_timeout_seconds", "check_concurrency")


def apply_run_verification(con, run_arg: str | None, quote: str | None) -> Result:
    """Re-pin a run's check timeouts and check concurrency from the current config files, on the user's words.
    A suite that outgrew the timeout pinned at start (#755) otherwise exits 124 on every retry, and raising
    the value in a config file never reaches the run. Later checks of the run use the re-pinned values."""
    run, _repo, _files, live = _repin_target(con, run_arg, quote, "--apply-verification")
    cfg.require_supported_gear(run.get("gear"))
    policy = dict(run.get("policy") or {})
    pinned = dict(policy.get("verification") or {})
    want = live.get("verification") or {}
    # Only a limit the live config states moves: a key it leaves out never overwrites the pinned value with None.
    changed = {k: {"from": pinned.get(k), "to": want[k]} for k in VERIFICATION_REPIN
               if k in want and pinned.get(k) != want[k]}
    short = run["id"][:8]
    if not changed:
        return Result(lines=[f"run {short} already uses the current verification limits; nothing changed"])
    pinned.update({k: v["to"] for k, v in changed.items()})
    policy["verification"] = pinned
    moved = ", ".join(f"verification.{k} {v['from']} -> {v['to']}" for k, v in changed.items())
    with db.transaction(con, run["id"]):
        state.update_run(con, run["id"], policy=policy)
        state.emit(con, run, "run.verification_applied", f"run {short} re-pinned {moved} from the config files",
                   payload={"quote": quote.strip(), "changed": changed})
    return Result(lines=[f"run {short} re-pinned {moved} (\"{quote.strip()}\")"],
                  next="later checks of this run use the re-pinned limits; office status names how to re-run a timed-out gate",
                  data={"run": run["id"], "changed": changed})


def _run_reserves(run: dict, short: str, cwd: Path) -> Result:
    """The reserves a run pinned per family, and where the live config now differs."""
    pinned = state.pinned_config(run)
    quota = pinned.get("quota") or {}
    by_role = quota.get("reserve_percent_by_role") or {}
    origins = {fam: f"run {short} pinned" for fam in cfg.RESERVE_FAMILIES}
    lines = _reserve_lines(by_role, origins) + [f"other roles: {_pct(quota.get('reserve_percent'))}%  (run {short} pinned)"]
    res = Result(lines=lines, data={"key": RESERVE_KEY, "value": quota.get("reserve_percent"), "by_role": by_role,
                                    "origins": origins, "run": run["id"]})
    try:
        root = Path(run.get("repo_root") or cwd)
        files = cfg.read_files(root)
        live, _ = cfg.resolve(root, files=files)
    except (OSError, ValueError, yaml.YAMLError):
        return res
    live_by_role = (live.get("quota") or {}).get("reserve_percent_by_role") or {}
    live_origins = cfg.reserve_origins(files)
    moved = [f"{fam} {_pct(by_role.get(fam))}% -> {_pct(live_by_role.get(fam))}% ({live_origins[fam]})"
             for fam in cfg.RESERVE_FAMILIES if live_by_role.get(fam) != by_role.get(fam)]
    if moved:
        res.notices.append(f"note: the config files now say {'; '.join(moved)}; the run keeps its pinned value until "
                           f"office config --run {short} --apply-quota --quote \"<user's words>\"")
        res.data["live"] = {"by_role": live_by_role, "origins": live_origins}
    return res


def run_get(con, run_arg: str, key: str, origin: bool, cwd: Path) -> Result:
    """`office config --run <id> <key>`: the value the run pinned at start, which is what its gates use (#755).
    When the config files now say something else, a notice names the live value and how it would reach the run."""
    run = state.find_run(con, run_arg)
    if run is None:
        raise _usage(f"no run {run_arg!r}", next_step="office list shows run ids")
    cfg.require_supported_gear(run.get("gear"))
    short = run["id"][:8]
    if key == RESERVE_KEY:
        return _run_reserves(run, short, cwd)
    ok, value = _get_path(state.pinned_config(run), key.split("."))
    if not ok:
        raise OfficeError("not-set", f"{key} is not pinned in run {short}", exit_code=1,
                          next_step=f"office config {key} shows the live config value")
    text = _show(key, value)
    where = f"run {short} (pinned)"
    res = Result(lines=[f"{where}\t{text}" if origin else text],
                 data={"key": key, "value": value, "origin": where, "run": run["id"]})
    try:
        live_ok, live_value, live_where = _effective_with_origin(key, None, Path(run.get("repo_root") or cwd))
    except (OfficeError, OSError, ValueError, yaml.YAMLError):
        return res
    if live_ok and live_value != value:
        top, _, leaf = key.partition(".")
        how = (f"office config --run {short} --apply-verification --quote \"<user's words>\""
               if top == "verification" and leaf in VERIFICATION_REPIN
               else f"office config --run {short} --apply-routing --quote \"<user's words>\""
               if top in ("roles", "routing") else f"office config --run {short} --apply-quota --quote \"<user's words>\""
               if top == "quota" else "office resume" if key == "worktree.setup" else None)
        res.notices.append(f"note: the config files now say {_show(key, live_value)} ({live_where}); the run keeps its "
                           "pinned value" + (f" until {how}" if how else ""))
        res.data["live"] = {"value": live_value, "origin": live_where}
    return res


# The keys `office config --run <id> <key> <value>` may set on a live run: run-scoped choices that decide
# nothing about routing, verdicts or authority (#1350).
RUN_SETTABLE = {f"{cfg.CLAUDE_PERMISSION_KEY}.{cfg.AUTO_TRUST_KEY}": bool}


def run_set(con, run_arg: str, key: str, raw: str, quote: str | None) -> Result:
    """`office config --run <id> claude.auto_trust true|false --quote "<words>"`: change one run's pinned
    value, on the user's words. Later launches of the run read it; the config files are not touched."""
    if os.environ.get("OFFICE_DISPATCH_ID") or os.environ.get("OFFICE_ROLE"):
        raise Refused("worker-cannot-set-run-config", "a worker cannot change a run's config; the orchestrator does, on the user's words")
    kind = RUN_SETTABLE.get(key)
    if kind is None:
        raise _usage(f"a run's pinned {key} is read-only; only {', '.join(sorted(RUN_SETTABLE))} can be set on a run",
                     next_step="office config --run <id> --apply-routing, --apply-quota or --apply-verification re-pins from the config files; "
                               "office resume takes the current worktree.setup")
    run = state.find_run(con, run_arg)
    if run is None:
        raise _usage(f"no run {run_arg!r}", next_step="office list shows run ids")
    short = run["id"][:8]
    if not (quote or "").strip():
        raise _usage(f'setting {key} on a run records the user\'s words (--quote "<words>")',
                     next_step=f"office config --run {short} {key} {raw} --quote \"<words>\"")
    if state.is_terminal(run):
        raise Refused("run-terminal", f"run is {run['phase']}; its pinned config is no longer used")
    value = _coerce(key, raw)
    if not isinstance(value, kind):
        raise _usage(f"{key} must be true or false, not {raw!r}")
    policy = dict(run.get("policy") or {})
    top, leaf = key.split(".", 1)
    block = dict(policy.get(top) or {})
    before = block.get(leaf)
    if before == value:
        return Result(lines=[f"run {short} already has {key} {_show(key, value)}; nothing changed"],
                      data={"run": run["id"], "key": key, "value": value, "changed": False})
    block[leaf] = value
    policy[top] = block
    with db.transaction(con, run["id"]):
        state.update_run(con, run["id"], policy=policy)
        state.emit(con, run, "run.config_set", f"run {short} set {key} {_show(key, before)} -> {_show(key, value)}",
                   payload={"key": key, "from": before, "to": value, "quote": quote.strip()})
    return Result(lines=[f"run {short} set {key} {_show(key, value)} (\"{quote.strip()}\")"],
                  next="later launches of this run use it",
                  data={"run": run["id"], "key": key, "value": value, "changed": True})


# ------------------------------------------------------------------ office setup

def _installed() -> dict[str, bool]:
    # Derived from the adapters the catalog routes to, not a hand-kept list (#499).
    all_adapters = adapters.load_all()
    return {h: adapters.installed(all_adapters[h]) for h in adapters.harness_ids(routed=True)}


def known_routes(role: str | None = None, *, config: dict | None = None) -> list[str]:
    """One line per harness/model with its efforts, for the `?` prompt. With a
    role, only routes that role can use: a builder-only harness is never offered
    as a planner or reviewer preference, and a disabled row is never offered."""
    required = _role_requires(config, role)
    by: dict[tuple[str, str], set[str]] = {}
    for r in candidates.catalog_rows():
        if r.get("invocation_harness") and r.get("effort") and r.get("dispatchable") is not False \
                and _row_serves(r, required):
            by.setdefault((r["invocation_harness"], r["model_id"]), set()).add(r["effort"])
    order = ["none", "low", "medium", "high", "xhigh", "max"]
    return [f"{h}/{m}@{{{','.join(sorted(e, key=lambda x: order.index(x) if x in order else 99))}}}"
            for (h, m), e in sorted(by.items())]


def setup(*, tier: str, yes: bool = False, cwd: Path | None = None,
          input_fn: Callable[[str], str] = input, out: Callable[[str], None] = print,
          interactive: bool | None = None) -> Result:
    """Walk through the settings people usually change and write the answers."""
    cwd = cwd or Path.cwd()
    if interactive is None:
        interactive = sys.stdin is not None and sys.stdin.isatty() and sys.stdout.isatty()
    if not interactive:
        raise _usage("office setup is interactive and needs a terminal",
                     next_step="office config <key> <value> sets one value without prompts")
    target = _tier_path(tier, cwd)
    data = _load(target)
    effective, _ = cfg.resolve(_repo_root(cwd))
    installed = _installed()
    out(f"Auto Office setup: editing the {tier} config ({target})")
    out("Installed harnesses: " + ", ".join(f"{h} {'yes' if ok else 'NO'}" for h, ok in installed.items()))
    out("Enter keeps the current value. `-` resets a role to the shipped default. `?` lists known routes.")
    out("Routes are [harness/]model[@effort], comma-separated, most preferred first.\n")

    changes: list[tuple[str, Any]] = []  # (key, new value; None unsets)

    def ask(prompt: str) -> str:
        try:
            return input_fn(prompt).strip()
        except EOFError:
            raise OfficeError("cancelled", "setup cancelled; nothing was written", exit_code=1)

    for role, label in SETUP_ROLES:
        key = f"roles.{role}.preferred_seed"
        current = (((effective.get("roles") or {}).get(role) or {}).get("preferred_seed")) or []
        mine = _get_path(data, key.split("."))[0]
        out(f"{label}\n  now: {','.join(format_route(e) for e in current) or '(no preference: automatic routing)'}"
            + ("  [set in this file]" if mine else ""))
        while True:
            answer = ask("  routes> ")
            if answer == "?":
                out("\n".join(f"    {r}" for r in known_routes(role, config=effective)))
                continue
            if not answer:
                break
            if answer == "-":
                if mine:
                    changes.append((key, None))
                break
            try:
                seed = parse_seed(answer)
                problems = validate_seed(seed, role=role, config=effective)
            except OfficeError as exc:
                seed, problems = [], [exc.message]
            if problems or not seed:
                out("  " + "; ".join(problems or ["name at least one route"]))
                continue
            missing = sorted(h for h in {e.get("harness") for e in seed} - {None} if installed.get(h) is False)
            if missing:
                out(f"  note: {', '.join(missing)} is not installed here; routes on it are skipped until it is")
            changes.append((key, seed))
            break

    policy = effective.get("cost_policy") or {}
    options = policy.get("available") or []
    out(f"\nCost policy ({'/'.join(options)})\n  now: {policy.get('default')}")
    while True:
        answer = ask("  policy> ")
        if not answer:
            break
        if answer in options:
            if answer != policy.get("default"):
                changes.append(("cost_policy.default", answer))
            break
        out(f"  choose one of: {', '.join(options)}")

    if not changes:
        return Result(lines=["no changes"], data={"changed": []})
    out("\nChanges:")
    for key, value in changes:
        out(f"  {key} = {'(reset to default)' if value is None else _show(key, value)}")
    if not yes and ask(f"Write to {target}? [Y/n] ").lower() not in ("", "y", "yes"):
        return Result(lines=["nothing written"], data={"changed": []})
    return apply_changes(tier, changes, cwd)


def apply_changes(tier: str, changes: list[tuple[str, Any]], cwd: Path | None = None) -> Result:
    """Write (key, value) pairs to one tier's file in a single validated, atomic
    write; a None value unsets its key. Nothing is written when validation fails."""
    target = _tier_path(tier, cwd)
    data = _load(target)
    for key, value in changes:
        if value is None:
            _unset_path(data, key.split("."))
        else:
            _set_path(data, key.split("."), value)
    _validate(data, tier, cwd)
    notes = paths.stranded_user_config_notes()
    backup = _write(target, data)
    res = Result(lines=[f"wrote {len(changes)} setting(s) to {target}"], next=_applies_next(),
                 data={"changed": [k for k, _ in changes], "tier": tier, "path": str(target)}, notices=notes)
    if backup:
        res.notices.append(f"note: comments in {target} are not kept; the original is at {backup}")
    return res


def role_preferences(roles: list[str], cwd: Path | None = None) -> dict[str, dict]:
    """Each role's effective preferred_seed and where it comes from: what the
    user and repo files set (None when unset) and the shipped default."""
    root = _repo_root(cwd)
    files = cfg.read_files(root)
    effective, _ = cfg.resolve(root, files=files)
    default = cfg.load_yaml(cfg.default_config_path()) or {}
    tiers = {t: (yaml.safe_load(files[t]) or {}) if files.get(t) is not None else {} for t in ("user", "repo")}
    out = {}
    for role in roles:
        parts = ["roles", role, "preferred_seed"]
        row = {"effective": _get_path(effective, parts)[1] or [], "default": _get_path(default, parts)[1] or []}
        for t, data in tiers.items():
            ok, value = _get_path(data, parts) if isinstance(data, dict) else (False, None)
            row[t] = value if ok else None
        row["origin"] = "repo" if row["repo"] is not None else "user" if row["user"] is not None else "default"
        out[role] = row
    return out
