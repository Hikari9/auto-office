"""Effective configuration and gate resolution.

Precedence is prompt/CLI > repo > user > shipped for ordinary preferences.
Role-specific policy decisions belong to the global user, not an implicit repo override.
A run pins the resolved result in runs.db at start; later reads come from the
pinned snapshot, never from the live files.
"""
from __future__ import annotations

import functools
import json
import math
from pathlib import Path
from typing import Any

import yaml

from office import model_lineages, paths, route_policy, shipped_catalog
from office.util import sha256_file, sha256_obj

NON_CONFIGURABLE_KEYS = {"schema_version", "config_precedence", "hard_invariants",
                         route_policy.PROVENANCE_KEY, route_policy.DIGEST_KEY}
RUN_GEARS = ("XS", "S", "M", "L", "XL")
# Explicit opt-in for new work (a new project, or a new component with nothing it must fit into). Never auto-fit.
SPECIAL_GEARS = ("greenfield",)
GEARS = (*RUN_GEARS, *SPECIAL_GEARS)
PLAYBOOKS = ("Change", "Restructure", "Investigate", "Prototype", "Visual")
BLAST_RADIUS = ("local", "repo", "production", "production-data")
SIZE_CLASSES = RUN_GEARS
# claude.executor_permission_mode values (docs in config.default.yaml). User tier only: a repo or a run's
# --set cannot move how unattended a Claude executor runs.
CLAUDE_PERMISSION_KEY = "claude"
CLAUDE_PERMISSION_MODES = ("bypass", "auto")
# claude.auto_trust (#1350): Office answers Claude Code's folder-trust prompts for its own launches.
AUTO_TRUST_KEY = "auto_trust"

CANARY_DEFAULTS = {"base_seconds": 180, "base_seconds_by_harness": {"codex": 300}, "max_seconds": 900}


def _canary_problems(value: Any, *, check_bounds: bool = True) -> list[str]:
    if not isinstance(value, dict):
        return ["review.canary must be a mapping"]
    problems = []

    def valid_number(number: Any) -> bool:
        if not isinstance(number, (int, float)) or isinstance(number, bool) or number < 0:
            return False
        try:
            return math.isfinite(number)
        except OverflowError:
            return False

    for key in ("base_seconds", "max_seconds"):
        if key in value and not valid_number(value[key]):
            problems.append(f"review.canary.{key} must be a finite non-negative number")
    bases = value.get("base_seconds_by_harness", CANARY_DEFAULTS["base_seconds_by_harness"])
    if not isinstance(bases, dict):
        problems.append("review.canary.base_seconds_by_harness must be a mapping")
    else:
        for key, number in bases.items():
            if not isinstance(key, str) or not valid_number(number):
                problems.append(f"review.canary.base_seconds_by_harness.{key} must be a finite non-negative number")
    if check_bounds and not problems:
        maximum = value.get("max_seconds", CANARY_DEFAULTS["max_seconds"])
        base = value.get("base_seconds", CANARY_DEFAULTS["base_seconds"])
        if maximum < max([base, *bases.values()]):
            problems.append("review.canary.max_seconds must be at least every base")
    return problems


def review_canary_settings(value: Any) -> dict:
    """Return valid pinned canary settings, or shipped defaults for an invalid block."""
    if value is None:
        value = {}
    if _canary_problems(value):
        value = {}
    return {"base_seconds": value.get("base_seconds", CANARY_DEFAULTS["base_seconds"]),
            "base_seconds_by_harness": dict(value.get("base_seconds_by_harness", CANARY_DEFAULTS["base_seconds_by_harness"])),
            "max_seconds": value.get("max_seconds", CANARY_DEFAULTS["max_seconds"])}


def require_supported_gear(gear: str | None) -> None:
    """Refuse a gear this release no longer has (a run pinned before the old presets were removed)."""
    if gear and gear not in GEARS:
        from office.state import Usage
        raise Usage("gear-removed",
                    f"this run is pinned to gear {gear!r}, which Office no longer has; pick XS/S/M/L/XL",
                    next_step="start a new run with --gear XS|S|M|L|XL, and end this one with "
                              "office close --abandon '<reason>'")


def default_config_path() -> Path:
    return paths.resources_root() / "config" / "config.default.yaml"


def load_yaml(path: Path) -> Any:
    """The parsed file, read once per (path, mtime_ns, size) per process; the caller gets its own copy."""
    data = paths.read_yaml(path)
    _expand_seed_lineages(data)
    return data


def _expand_seed_lineages(data: Any) -> None:
    """Replace a lineage `model_id` in a role's `preferred_seed` with the newest generation its harness serves."""
    roles = data.get("roles") if isinstance(data, dict) else None
    # A malformed preferred_seed is left for validation to name.
    entries = [entry for spec in (roles.values() if isinstance(roles, dict) else ())
               if isinstance(spec, dict) and isinstance(spec.get("preferred_seed"), list)
               for entry in spec["preferred_seed"]
               if isinstance(entry, dict) and model_lineages.is_lineage_ref(entry.get("model_id"))]
    if not entries:
        return
    rows, manifest = model_lineages.shipped()
    for entry in entries:
        model = model_lineages.newest_served(entry["model_id"], entry.get("harness"), rows, manifest,
                                             effort=entry.get("effort"))
        if model is None:
            raise model_lineages.LineageError(f"preferred_seed: no released generation of {entry['model_id']} "
                                              f"is served by {entry.get('harness') or 'any harness'}")
        entry["model_id"] = model


def deep_merge(base: Any, over: Any, tier: str, warnings: list, path: str = "") -> Any:
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            loc = f"{path}.{k}" if path else k
            out[k] = deep_merge(base[k], v, tier, warnings, loc) if k in base else v
        return out
    if base is not None and over is not None and not _same_shape(base, over):
        warnings.append({"tier": tier, "key": path, "reason": "type-mismatch-ignored",
                         "expected": type(base).__name__, "got": type(over).__name__})
        return base
    return over


def _same_shape(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return True
    return type(a) is type(b)


def read_files(repo_root: Path | None) -> dict[str, str | None]:
    """One snapshot of the user and repo config files: each file's text, read
    once, or None when absent. Values derived together (a run's pinned policy
    and its drift baseline) must come from the same snapshot, or an edit
    between two reads pins one value and records another."""
    return {tier: (path.read_text(encoding="utf-8") if path.is_file() else None)
            for tier, path in config_paths(repo_root).items()}


def config_paths(repo_root: Path | None) -> dict[str, Path]:
    """The user and repo config file paths, by tier."""
    default = load_yaml(default_config_path()) or {}
    files = {"user": paths.user_config_path()}
    if repo_root is not None:
        files["repo"] = Path(repo_root) / (default.get("paths") or {}).get("repo", ".auto-office/config.yaml")
    return files


def _policy_leaves(data: Any, path: str = "") -> dict[str, Any]:
    if isinstance(data, dict):
        return {key: value for k, v in data.items()
                for key, value in _policy_leaves(v, f"{path}.{k}" if path else k).items()}
    if path == route_policy.CEILING_KEY or path.startswith(("routing.discovery.", "routing.user_policy.")):
        return {path: data}
    return {}


def resolve(repo_root: Path | None, sets: list[str] | None = None,
            files: dict[str, str | None] | None = None) -> tuple[dict, list]:
    """Return (effective config, warnings). `files` is a read_files() snapshot;
    without one the files are read now."""
    default = load_yaml(default_config_path()) or {}
    allowed = set(default) - NON_CONFIGURABLE_KEYS
    files = read_files(repo_root) if files is None else files
    layers: list[tuple[str, Any]] = [(tier, yaml.safe_load(files[tier]) or {})
                                     for tier in ("user", "repo") if files.get(tier) is not None]
    cli: dict = {}
    for expr in sets or []:
        if "=" not in expr:
            raise ValueError(f"--set expects key.path=value, got {expr!r}")
        key, raw = expr.split("=", 1)
        try:
            value = yaml.safe_load(raw)
        except yaml.YAMLError:
            value = raw
        node = cli
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    if cli:
        layers.append(("prompt_cli", cli))
    warnings: list = []
    effective = default
    provenance = {key: "shipped" for key in _policy_leaves(default)}
    user_reserves: dict[str, float] = {}
    for tier, data in layers:
        if not isinstance(data, dict):
            raise ValueError(f"{tier} config must be a mapping")
        review = data.get("review")
        if isinstance(review, dict) and "canary" in review:
            problems = _canary_problems(review["canary"], check_bounds=False)
            if problems:
                raise ValueError("; ".join(problems))
        if isinstance(review, dict) and review.get("repair_mode") is not None:
            # Checked per layer: the merge below would drop a wrong type with only a warning.
            from office import contract
            if review["repair_mode"] not in contract.REPAIR_MODES:
                raise ValueError(f"review.repair_mode must be lane or task (got {review['repair_mode']!r})")
        kept = {}
        for k, v in (data or {}).items():
            if k == "schema_version":
                if v != default.get("schema_version"):
                    warnings.append({"tier": tier, "key": k, "reason": "schema-version-mismatch-ignored"})
            elif k in NON_CONFIGURABLE_KEYS:
                warnings.append({"tier": tier, "key": k, "reason": "not-configurable-ignored"})
            elif k not in allowed:
                warnings.append({"tier": tier, "key": k, "reason": "unknown-key-ignored"})
            elif tier == "prompt_cli" and k == "routing" and isinstance(v, dict) and "user_policy" in v:
                # Orchestrator `--set` is a run preference, not an authenticated
                # change to the global user's persistent routing firewall.
                raise ValueError("routing.user_policy belongs to the user config; --set cannot override user authority")
            elif tier == "repo" and k == "routing" and isinstance(v, dict) and isinstance(v.get("user_policy"), dict) and (
                    "role_rules" in v["user_policy"] or "strict_allow_roles" in v["user_policy"]):
                # Do not silently grant a repository authority over the user's
                # firewall-style role policy. Refuse rather than discard a deny.
                raise ValueError("repository routing.user_policy.role_rules/strict_allow_roles is not authoritative; move role rules into the user config")
            elif tier == "user" and k == CLAUDE_PERMISSION_KEY and isinstance(v, dict) and AUTO_TRUST_KEY in v \
                    and not isinstance(v[AUTO_TRUST_KEY], bool):
                # A mistyped off switch must not silently leave Office answering trust prompts (#1350).
                raise ValueError(f"claude.auto_trust must be true or false, not {v[AUTO_TRUST_KEY]!r}")
            elif tier != "user" and k == CLAUDE_PERMISSION_KEY:
                # How unattended a Claude executor runs is the user's choice, never a repo's or a run's.
                warnings.append({"tier": tier, "key": k, "reason": "user-level-key-not-repo-configurable"})
            elif tier == "repo" and k == "onboarding":
                # Onboarding completion is the user's, not a repository's (#484).
                warnings.append({"tier": tier, "key": k, "reason": "user-level-key-not-repo-configurable"})
            elif tier == "repo" and k == "paths" and isinstance(v, dict) and "runs_db" in v:
                # The authority is machine-level; a repo may not move it.
                warnings.append({"tier": tier, "key": "paths.runs_db", "reason": "authority-path-not-repo-configurable"})
                kept[k] = {pk: pv for pk, pv in v.items() if pk != "runs_db"}
            else:
                kept[k] = v
        before_warnings = len(warnings)
        effective = deep_merge(effective, kept, tier, warnings)
        ignored = [w["key"] for w in warnings[before_warnings:] if w["reason"] == "type-mismatch-ignored"]
        for key in _policy_leaves(kept):
            if not any(key == k or key.startswith(k + ".") for k in ignored):
                provenance[key] = "run" if tier == "prompt_cli" else tier
        _record_user_reserves(kept, user_reserves)
    _resolve_quota_reserves(effective, default, user_reserves)
    effective[route_policy.PROVENANCE_KEY] = {k: provenance.get(k, "shipped") for k in _policy_leaves(effective)}
    from office import adaptive
    from office import harness_preference, hydrogen_trials
    problems = (adaptive.validate(effective) + hydrogen_trials.validate(effective) + harness_preference.validate(effective)
                + _validate_claude_permission(effective) + _validate_frontend_gemini(effective)
                + _canary_problems((effective.get("review") or {}).get("canary", {}))
                + route_policy.validate_discovery(effective)
                + route_policy.validate_user_policy(effective) + route_policy.validate_ceiling(effective))
    if problems:
        raise ValueError("; ".join(problems))
    effective[route_policy.DIGEST_KEY] = route_policy.policy_digest(effective)
    return effective, warnings


def _validate_frontend_gemini(effective: dict) -> list[str]:
    value = (effective.get("routing") or {}).get("frontend_gemini", True)
    return [] if isinstance(value, bool) else [f"routing.frontend_gemini must be true or false, not {value!r}"]


def _validate_claude_permission(effective: dict) -> list[str]:
    mode = (effective.get(CLAUDE_PERMISSION_KEY) or {}).get("executor_permission_mode")
    if mode not in CLAUDE_PERMISSION_MODES:
        return [f"claude.executor_permission_mode must be one of {', '.join(CLAUDE_PERMISSION_MODES)}, not {mode!r}"]
    return []


def auto_trust(run: dict | None) -> bool:
    """Whether Office may answer Claude Code folder-trust prompts for this run's launches (#1350): the value
    the run pinned (or set with `office config --run`), else the user config read now, else the shipped
    default (true). A run pinned before the key existed reads the user config."""
    block = ((run or {}).get("policy") or {}).get(CLAUDE_PERMISSION_KEY)
    if isinstance(block, dict) and AUTO_TRUST_KEY in block:
        return block[AUTO_TRUST_KEY] is True  # a value that is not a boolean fails closed
    try:
        data = yaml.safe_load(read_files(None).get("user") or "") or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        data = {}
    user = data.get(CLAUDE_PERMISSION_KEY) if isinstance(data, dict) else None
    if isinstance(user, dict) and AUTO_TRUST_KEY in user:
        return user[AUTO_TRUST_KEY] is True
    shipped = ((load_yaml(default_config_path()) or {}).get(CLAUDE_PERMISSION_KEY) or {}).get(AUTO_TRUST_KEY)
    return shipped if isinstance(shipped, bool) else True


def claude_executor_permission_mode() -> str:
    """`claude.executor_permission_mode` from the user config file, read now (at launch), else the shipped
    default. An unreadable file or an unknown value reads as the default, which keeps today's launch."""
    default = ((load_yaml(default_config_path()) or {}).get(CLAUDE_PERMISSION_KEY) or {}).get("executor_permission_mode")
    try:
        data = yaml.safe_load(read_files(None).get("user") or "") or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return default
    block = data.get(CLAUDE_PERMISSION_KEY) if isinstance(data, dict) else None
    mode = block.get("executor_permission_mode") if isinstance(block, dict) else None
    return mode if mode in CLAUDE_PERMISSION_MODES else default


DRIFT_BLOCKS = ("quota", "roles")
FILE_BLOCKS_KEY = "_file_blocks_at_start"


def file_blocks(repo_root: Path | None, files: dict[str, str | None] | None = None) -> dict:
    """The raw quota/roles blocks of the user and repo config files, without
    defaults or --set: what a person edited, independent of the runtime.
    `files` is a read_files() snapshot; without one the files are read now."""
    files = read_files(repo_root) if files is None else files
    out: dict = {}
    for tier, text in files.items():
        try:
            data = yaml.safe_load(text) if text is not None else None
        except yaml.YAMLError:
            data = None
        data = data if isinstance(data, dict) else {}
        out[tier] = {b: data[b] for b in DRIFT_BLOCKS if b in data}
    return out


def _leaf_diffs(pinned: Any, live: Any, path: str) -> list[tuple[str, Any, Any]]:
    """(dotted key, pinned, live) for each differing leaf; a key missing on
    either side counts as a difference."""
    if isinstance(pinned, dict) and isinstance(live, dict):
        return [d for k in sorted(set(pinned) | set(live), key=str)
                for d in _leaf_diffs(pinned.get(k), live.get(k), f"{path}.{k}")]
    return [] if pinned == live else [(path, pinned, live)]


def _describe(diffs: list[tuple[str, Any, Any]], limit: int = 3) -> str:
    def show(v: Any) -> str:
        return "unset" if v is None else (json.dumps(v, sort_keys=True) if isinstance(v, (dict, list)) else str(v))
    parts = [f"{k} pinned {show(a)}, live {show(b)}" for k, a, b in diffs[:limit]]
    if len(diffs) > limit:
        parts.append(f"{len(diffs) - limit} more")
    return "; ".join(parts)


def _unreadable(short: str, where: Any, err: Exception) -> str:
    detail = " ".join(str(getattr(err, "strerror", None) or err).split())[:200]
    return (f"live config could not be read or parsed ({where}: {type(err).__name__}: {detail}); drift is unknown, "
            f"and run {short} stays on its pinned values")


def config_drift(run: dict) -> str | None:
    """A notice when live config differs from what a running run pinned; the
    live values never reach that run.

    A run that recorded its files' raw quota/roles blocks at start compares
    files to files, so a --set at start or a changed shipped default does not
    warn. A durable root may have different files from the original linked
    caller, so a difference alone does not prove an edit. An older run has no such baseline: its
    pinned quota/roles are compared to the live resolved values, and the
    notice does not claim a cause."""
    pinned = run.get("policy") or {}
    root = run.get("repo_root")
    repo = Path(root) if root and Path(root).is_dir() else None
    short = run["id"][:8]
    try:
        where = config_paths(repo)
        files = read_files(repo)
        for tier, text in files.items():
            try:
                yaml.safe_load(text or "")
            except yaml.YAMLError as e:
                return _unreadable(short, where[tier], e)
        live, _ = resolve(repo, files=files)
        diffs = [d for b in DRIFT_BLOCKS for d in _leaf_diffs(pinned.get(b), live.get(b), b)]
        recorded = pinned.get(FILE_BLOCKS_KEY)
        if recorded is not None:
            now = file_blocks(repo, files)
            differ = [b for b in DRIFT_BLOCKS
                      if any((now.get(t) or {}).get(b) != (recorded.get(t) or {}).get(b) for t in ("user", "repo"))]
            if not differ:
                return None
            diffs = [d for d in diffs if d[0].split(".", 1)[0] in differ]
            return (f"config differs from files pinned at run start; not applied to running run {short} "
                    f"({', '.join(differ)} differ{': ' + _describe(diffs) if diffs else ''})")
    except OSError as e:
        return _unreadable(short, e.filename or "the config files", e)
    except (ValueError, yaml.YAMLError) as e:
        return _unreadable(short, "the config files", e)
    if not diffs:
        return None
    return (f"config differs from run {short}'s pinned values (pinned before Office recorded a baseline, so the "
            "cause is unknown: a file edit, a --set at start, or a changed default); "
            f"not applied to this run ({_describe(diffs)})")


def routing_inputs_drift(run: dict, hashes: dict | None = None) -> str | None:
    """A warning when the catalog (seed plus user overlay) or the adapter set
    (seed plus user adapters) no longer hashes to what `run` pinned at start.
    Warn-only, like config_drift: candidate building reads the live files."""
    if not run.get("catalog_hash") and not run.get("adapter_hash"):
        return None
    try:
        now = hashes or snapshot_hashes()
    except (OSError, ValueError, yaml.YAMLError):
        return None
    changed = [name for name, key in (("catalog", "catalog_hash"), ("adapters", "adapter_hash"))
               if run.get(key) and run.get(key) != now.get(key)]
    if not changed:
        return None
    return (f"routing {' and '.join(changed)} changed since run {str(run.get('id', ''))[:8]} started "
            "(office model/harness edits or an upgrade); later dispatches route from the current files")


_HASHES_CACHE: dict[tuple, dict] = {}


def snapshot_hashes() -> dict:
    """policy/catalog/adapter hashes a run pins. Never raises on a user file:
    only user adapters that load (adapters.load_sources) are hashed, and an
    unparseable catalog overlay is hashed by its bytes. With no user files the
    hashes are the seed-only values earlier runs recorded. Cached per process,
    keyed on the input files' mtimes and sizes."""
    root = paths.resources_root()
    from office import adapters as adapter_mod, user_catalog
    key = (adapter_mod.files_stamp(),
           adapter_mod._file_stamp([*shipped_catalog.files(root), root / "catalog" / "lineages.yaml",
                                    user_catalog.path(), default_config_path()]))
    cached = _HASHES_CACHE.get(key)
    if cached is not None:
        return dict(cached)
    adapters = {p.name: load_yaml(p) for p in sorted((root / "adapters" / "seed").glob("*.yaml"))}
    for aid, (data, origin, p) in sorted(adapter_mod.load_sources().items()):
        if origin != "seed" and data.get("office_profiles"):
            adapters["user/" + p.name] = data
    catalog = shipped_catalog.load(root)
    lineages = load_yaml(root / "catalog" / "lineages.yaml")
    overlay = user_catalog.raw()
    out = {
        "policy_hash": sha256_file(default_config_path()),
        "catalog_hash": sha256_obj({"seed": catalog, "lineages": lineages, "user": overlay}),
        "adapter_hash": sha256_obj(adapters),
    }
    _HASHES_CACHE.clear()
    _HASHES_CACHE[key] = out
    return dict(out)


def resolve_risk(config: dict, blast_radius: str | None, size_class: str | None,
                 irreversible: bool) -> dict:
    """Absence is never risk, and never low risk either: unknown stays unknown."""
    signals = config.get("risk_signals") or {}
    high_blast = set(signals.get("high_blast_radius") or ["production", "production-data"])
    high_size = set(signals.get("high_size_class") or ["L", "XL"])
    high = bool(irreversible) or blast_radius in high_blast or size_class in high_size
    from office import risk
    # `integration` (#422) is the part of `high` that is integration risk: size is not.
    return {"blast_radius": blast_radius, "size_class": size_class,
            "irreversible": bool(irreversible), "high": high,
            "integration": bool(irreversible) or blast_radius in high_blast,
            **risk.classify(blast_radius, size_class, bool(irreversible), high)}


def fit_gear(requested: str | None, risk: dict, volume: bool = False, interview: bool = False,
             adversarial: bool = False) -> str:
    """Pin complexity gear independently of blast-radius and irreversibility risk.

    Unknown complexity is M, not guessed XS.
    """
    if requested:
        return requested
    size = risk.get("size_class")
    if size in RUN_GEARS:
        return size
    if sum((volume, interview, adversarial)) >= 2:
        return "L"
    return "M"


def gear_rationale(gear: str, risk: dict, *, volume: bool = False, interview: bool = False,
                   adversarial: bool = False) -> str:
    """Human-readable, immutable at intake. Risk is explained by separate gates."""
    if gear == "greenfield":
        return ("explicit greenfield build: one strong executor owns 2-3 large phases in one task; "
                "one independent end-of-build convergence review, with risk and release gates intact")
    if risk.get("size_class") in RUN_GEARS:
        return (f"intake complexity {risk['size_class']}: scope, coupling and coordination are "
                "funded at this gear; safety review floors remain independent")
    signals = [name for name, on in (("multiwave volume", volume), ("discovery/interview", interview),
                                      ("adversarial uncertainty", adversarial)) if on]
    return (f"{' and '.join(signals)} warrant coordinated planning" if len(signals) >= 2 else
            "no reliable task-size evidence at intake: conservative M pending planning")


def resolve_gates(gear: str, risk, config: dict, fastlane: dict | None = None) -> dict:
    """`risk` is the run's risk record (a bare bool is the pre-#420 high flag: no floor applies).
    Gear tunes ceremony; it never drops independent code review below what the risk classification implies."""
    from office import risk as risk_mod
    record = risk if isinstance(risk, dict) else {}
    risk_high = bool(record.get("high")) if isinstance(risk, dict) else bool(risk)
    preset = (config.get("gear_presets") or {}).get(gear, {})
    ad_hoc = config.get("ad_hoc_review_max_rounds")

    def value(v):
        return bool(risk_high) if v == "risk_forced" else v

    plan_review = value(preset.get("plan_review", False))
    if gear == "greenfield" and not (risk_mod.classification(record) == risk_mod.LOW and record.get("classified_by") == "intake"):
        # Only a low risk the user declared at intake skips plan review. Unknown risk, and risk the planner
        # classifies itself, keep one independent review: a planner may not exempt its own plan (#936).
        plan_review = True
    code_review = value(preset.get("independent_code_review", False))
    if fastlane is not None:
        # #1297: fastlane always gets one independent code review, at every gear (XS's preset funds it only on risk).
        code_review = True
    code_review, floor = risk_mod.floor_gates(record, code_review)
    plan_rounds = preset.get("plan_review_max_rounds")
    code_rounds = preset.get("code_review_max_rounds")
    if plan_review and plan_rounds is None:
        plan_rounds = ad_hoc
    if code_review and code_rounds is None:
        code_rounds = ad_hoc
    planner = preset.get("dedicated_planner", False)
    verification = config.get("verification") or {}
    from office import contract
    review_contract = contract.default_for(config)
    if gear == "greenfield" and review_contract != contract.CONVERGENCE:
        raise ValueError("greenfield requires the convergence-v1 review contract; do not use v3.1 per-task review")
    if review_contract == contract.CONVERGENCE:
        # #337: every RECHECK sequence stops at three substantive rounds.
        plan_rounds = code_rounds = contract.MAX_ROUNDS
    gates = {
        "run_gear": gear,
        "gear_model_version": "run-gear-1",
        # Pinned per run (#337): the review contract this run keeps for its life.
        "review_contract": review_contract,
        # `policy_optional` / `shallow` / `cost_bounded` fund the gate; they
        # shape its depth, they do not remove it.
        "plan_review": bool(plan_review),
        "plan_review_depth": plan_review if isinstance(plan_review, str) else "full",
        "code_review": bool(code_review),
        "code_review_depth": code_review if isinstance(code_review, str) else "full",
        # #420: the review floor risk implies, and why review is or is not required.
        "risk_classification": risk_mod.classification(record),
        "review_floor": floor,
        "review_basis": risk_mod.review_basis(gear, risk_mod.classification(record), bool(code_review), floor),
        "visual": value(preset.get("funded_browser_verification", False)),
        "plan_review_max_rounds": plan_rounds or 1,
        "code_review_max_rounds": code_rounds or 1,
        "visual_review_max_rounds": (contract.MAX_ROUNDS if review_contract == contract.CONVERGENCE
                                     else verification.get("visual_review_max_rounds", code_rounds or 1)),
        "environment_retry_max": int(verification.get("environment_retry_max", 2)),
        "recapture_max": int(verification.get("recapture_max", 1)),
        "review_reprompt_max": int(verification.get("review_reprompt_max", 3)),
        "dedicated_planner": planner is True,
        "frontend_folders": True,  # #1879: declared folders count in the frontend rule; a run without it keeps the old one
    }
    # #1233: the gears whose tasks get Office's own per-task audit (`review.self_review_audit_gears`, XL by
    # default), pinned for this run's life like the round cap.
    from office import self_review_subagents
    gates[self_review_subagents.AUDIT_GEARS_KEY] = self_review_subagents.audit_gears(
        (config.get("review") or {}).get(self_review_subagents.AUDIT_GEARS_KEY))
    if review_contract == contract.CONVERGENCE:
        # #423: the configurable substantive-round cap for lane and shared-scope
        # reviews, pinned at start so resume and recovery keep it.
        gates["convergence_max_rounds"] = contract.check_round_cap(
            (config.get("review") or {}).get("max_rounds", contract.MAX_ROUNDS))
        gates["visual_review_max_rounds"] = gates["convergence_max_rounds"]  # one cap for every lane gate
        # #422: integrated-review triggers apply only to runs that pinned them at start.
        gates["integrated_review"] = contract.INTEGRATED_REVIEW
        # #1719: pinned at start too, so a started run keeps reviewing every move of the default branch.
        carry = (config.get("review") or {}).get("rebase_carry", True)
        if not isinstance(carry, bool):
            raise ValueError(f"review.rebase_carry must be true or false (got {carry!r})")
        if carry:
            gates["rebase_carry"] = contract.REBASE_CARRY
        # #1719: how a lane RECHECK is repaired, pinned at start; a started run keeps repairing task by task.
        if (config.get("review") or {}).get("repair_mode") == "lane":
            gates["lane_repair"] = contract.LANE_REPAIR
    return gates


# quota.reserve_percent_by_role key that protects each routed role. Roles not listed fall back to quota.reserve_percent.
RESERVE_KEY_BY_ROLE = {"executor": "executor", "worker": "executor", "planner": "executor",
                       "plan_reviewer": "reviewer", "code_reviewer": "reviewer"}
RESERVE_FAMILIES = ("executor", "reviewer")


def _record_user_reserves(kept: dict, into: dict) -> None:
    """Record the reserve numbers a non-shipped layer sets: `reserve_percent` and each `reserve_percent_by_role` family.
    A blank or non-numeric value is unset, as deep_merge treats it."""
    quota = kept.get("quota")
    if not isinstance(quota, dict):
        return
    scalar = quota.get("reserve_percent")
    if _is_percent(scalar):
        into["reserve_percent"] = float(scalar)
    by_role = quota.get("reserve_percent_by_role")
    if isinstance(by_role, dict):
        for family, value in by_role.items():
            if _is_percent(value):
                into[f"reserve_percent_by_role.{family}"] = float(value)


def reserve_origins(files: dict[str, str | None]) -> dict[str, str]:
    """Which layer (user, repo or shipped) supplies each family's protected reserve, by the same
    precedence `_resolve_quota_reserves` applies: a by-role value of any layer, then a scalar, then shipped."""
    per_tier: dict[str, dict[str, float]] = {}
    for tier in ("user", "repo"):
        if files.get(tier) is not None:
            per_tier[tier] = {}
            data = yaml.safe_load(files[tier])
            _record_user_reserves(data if isinstance(data, dict) else {}, per_tier[tier])
    out = {}
    for family in RESERVE_FAMILIES:
        for key in (f"reserve_percent_by_role.{family}", "reserve_percent"):
            tier = next((t for t in ("repo", "user") if key in per_tier.get(t, {})), None)
            if tier:
                out[family] = f"{tier} {'quota.' + key}"
                break
        else:
            out[family] = "shipped default"
    return out


def _is_percent(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _resolve_quota_reserves(effective: dict, default: dict, user_set: dict[str, float]) -> None:
    """Pin each family's reserve as a number. Precedence, highest first: a user by-role value, a user
    quota.reserve_percent (0 included), the shipped by-role value, the shipped quota.reserve_percent.
    A run pins what this returns, so a read never consults the installed default."""
    quota = effective.get("quota")
    if not isinstance(quota, dict):
        return
    shipped = default.get("quota") or {}
    shipped_by_role = shipped.get("reserve_percent_by_role") or {}
    by_role = {k: v for k, v in (quota.get("reserve_percent_by_role") or {}).items() if v is not None}
    for family in RESERVE_FAMILIES:
        candidates = (user_set.get(f"reserve_percent_by_role.{family}"), user_set.get("reserve_percent"),
                      shipped_by_role.get(family), shipped.get("reserve_percent", 5))
        by_role[family] = next(v for v in candidates if v is not None)
    quota["reserve_percent_by_role"] = by_role


def quota_reserve_percent(config: dict | None, role: str | None = None) -> float:
    """The protected quota reserve for `role`, read from a config or a pinned run policy:
    quota.reserve_percent_by_role under the role's key, else quota.reserve_percent.
    resolve() has already pinned both families to numbers; the scalar is read only for roles outside them."""
    quota = (config or {}).get("quota") or {}
    by_role = quota.get("reserve_percent_by_role")
    key = RESERVE_KEY_BY_ROLE.get(role or "")
    if key is not None and isinstance(by_role, dict) and by_role.get(key) is not None:
        return float(by_role[key])
    return float(quota.get("reserve_percent", 5))


@functools.lru_cache(maxsize=None)
def shipped_quota_reserve_percent(role: str | None = None) -> float:
    """The shipped default reserve for `role`, for callers that hold no pinned policy."""
    return quota_reserve_percent(load_yaml(default_config_path()) or {}, role)


def balanced_money_band_percent(config: dict) -> float:
    return float(((config.get("cost_policy") or {}).get("balanced_money_band_percent", 20)))
