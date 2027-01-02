"""Runtime-built route requests.

In v3 the orchestrator assembled route requests by hand. Here the runtime builds
them from the pinned catalog, installed adapters, derived capability proofs and
a live quota probe, then hands them to office.routing.route unchanged.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import yaml

from office import adapters, executor_slates, greenfield, harness_preference, hydrogen_trials, model_lineages, paths, portable, route_policy, routing, shipped_catalog, state, task_sizing
from office import config as office_config

KIND_FOR_ROLE = {
    "planner": "worker",
    "executor": "worker",
    "worker": "worker",
    "plan_reviewer": "reviewer",
    "code_reviewer": "reviewer",
    "integration_reviewer": "reviewer",
    "closeout_verifier": "reviewer",
    "visual_reviewer": "vision",
}
# Routing policy for a role that has no row of its own in config.
ROLE_POLICY_FALLBACK = {"integration_reviewer": "code_reviewer"}

_QUOTA_CACHE: dict[str, tuple[float, dict]] = {}
_QUOTA_TTL = 60.0


def catalog_rows() -> list[dict]:
    data = shipped_catalog.load()
    from office import user_catalog
    return inherit_benchmarks(model_lineages.annotate(resolve_aliases(user_catalog.apply(list(data.get("models") or [])))))


# Harnesses that re-launch a model another harness already benchmarked: their rows carry no scores of their own.
BENCHMARK_INHERITORS = frozenset({"hermes"})


def inherit_benchmarks(rows: list[dict]) -> list[dict]:
    """Give each inheriting row the benchmark fields of its canonical model at the same effort.

    The canonical row is a non-inheriting, non-alias row of the same model (an alias resolves to its target) with
    scores. A row with no such source keeps what it has, so a missing source shows as an unscored route.
    """
    canonical: dict[tuple, dict] = {}
    for r in rows:
        if r.get("invocation_harness") not in BENCHMARK_INHERITORS and not r.get("alias_family") and r.get("benchmark_indexes"):
            canonical.setdefault((r.get("model_id"), r.get("effort")), r)
    out = []
    for r in rows:
        source = canonical.get((r.get("alias_resolved_to") or r.get("model_id"), r.get("effort"))) \
            if r.get("invocation_harness") in BENCHMARK_INHERITORS else None
        out.append({**r, "benchmark_indexes": source["benchmark_indexes"], "task_benchmarks": source.get("task_benchmarks")}
                   if source else r)
    return out


_ALIAS_FIELDS = ("benchmark_indexes", "task_benchmarks", "price_fields", "speed_fields", "release_date",
                 "free_model", "max_concurrent")


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version))


def _legacy_custom_alias(row: dict, own: dict, concrete: list[dict]) -> list[dict]:
    """Compatibility for explicit user/test regex aliases absent from shipped lineage map.

    This does not classify or retire *canonical* named model generations. A later
    catalog migration can require their identity/provenance before publication.
    """
    pattern = row.get("alias_family")
    best = None
    for route in concrete:
        match = re.match(pattern, route.get("model_id") or "")
        if not match or route.get("invocation_harness") != row.get("invocation_harness"):
            continue
        key = _version_key(match.group("version"))
        if best is None or key > best[0]:
            best = (key, route["model_id"])
    by_effort = {r.get("effort"): r for r in concrete
                 if best and r.get("model_id") == best[1] and
                    r.get("invocation_harness") == row.get("invocation_harness")}
    out = []
    for effort in dict.fromkeys([*own, *by_effort]):
        base = own.get(effort) or {**row, "effort": effort, "effort_confidence": "mapped"}
        target = by_effort.get(effort)
        if target is None:
            out.append(base)
            continue
        resolved = dict(base)
        if target.get("dispatchable") is False or base.get("dispatchable") is False:
            resolved["dispatchable"] = False
            if base.get("dispatchable") is not False:
                for field in ("discovery", "discovery_reason"):
                    if target.get(field):
                        resolved[field] = target[field]
            else:
                resolved.pop("discovery", None)
            resolved["status_reason"] = route_policy.alias_status(resolved, target)["reason"]
        resolved["invocation_model_id"] = target.get("invocation_model_id") or target["model_id"]
        source = str(target.get("invocation_source") or "")
        if source.startswith(("local-evidence:", "documented:")):
            resolved["invocation_source"] = source
        for field in _ALIAS_FIELDS:
            if target.get(field):
                resolved[field] = target[field]
        resolved["source_effort"] = target.get("source_effort") or resolved.get("source_effort")
        resolved["alias_resolved_to"] = target["model_id"]
        out.append(resolved)
    return out


def resolve_aliases(rows: list[dict], *, manifest: dict[str, dict] | None = None,
                    aliases: dict[str, str] | None = None) -> list[dict]:
    """Bind known aliases to concrete *explicitly released* lineage generations.

    Existing alias regex is retained as seed metadata, not as authority to infer
    an unverified vendor release. Aliases never resurrect an archived third
    generation or leap to an ambiguous preview. Per-effort technical gates and
    invocation provenance are copied from the exact concrete route.
    """
    manifest = model_lineages.load() if manifest is None else manifest
    aliases = model_lineages.alias_lineages() if aliases is None else aliases
    concrete = [r for r in rows if not r.get("alias_family")]
    out = []
    expanded: set[tuple] = set()
    # Keep exactly the newest two released identities per named lineage.
    window = model_lineages.partition(concrete, manifest=manifest)["active"]
    for row in rows:
        if not row.get("alias_family"):
            out.append(row)
            continue
        lineage = aliases.get(row.get("model_id"))
        group = (row.get("model_id"), row.get("invocation_harness"), row.get("alias_family"))
        if group in expanded:
            continue
        expanded.add(group)
        own = {r.get("effort"): r for r in rows
               if (r.get("model_id"), r.get("invocation_harness"), r.get("alias_family")) == group}
        if not lineage:
            out.extend(_legacy_custom_alias(row, own, concrete))
            continue
        eligible = [r for r in window if r.get("lineage_key") == lineage and
                    r.get("invocation_harness") == row.get("invocation_harness")]
        if not eligible:
            out.extend(own.values())
            continue
        latest = max(model_lineages.version_parts(r["generation_version"]) for r in eligible)
        current = {r.get("effort"): r for r in eligible
                   if model_lineages.version_parts(r["generation_version"]) == latest}
        for effort in dict.fromkeys([*own, *current]):
            original = own.get(effort) or row
            target = current.get(effort)
            if target is None:
                # Preserve a previously declared effort as-is; never fabricate
                # a newer model's missing effort or bypass its conformance gate.
                if effort in own:
                    out.append(original)
                continue
            resolved = dict(original)
            for key in _ALIAS_FIELDS + ("invocation_model_id", "invocation_source", "source_identifier",
                                         "dispatchable", "discovery", "discovery_reason", "status_reason"):
                if key in target:
                    resolved[key] = target[key]
                else:
                    resolved.pop(key, None)
            # A user-disabled alias or a technically gated target must remain
            # gated. The alias cannot launder either denial into availability.
            if original.get("dispatchable") is False:
                resolved["dispatchable"] = False
                resolved.pop("discovery", None)
                resolved.pop("discovery_reason", None)
            elif target.get("dispatchable") is False:
                resolved["dispatchable"] = False
            if target.get("dispatchable") is False:
                resolved["status_reason"] = route_policy.alias_status(resolved, target)["reason"]
            source = str(target.get("invocation_source") or "")
            if not source.startswith(("local-evidence:", "documented:")):
                resolved["invocation_source"] = original.get("invocation_source")
            resolved["source_effort"] = target.get("source_effort") or resolved.get("source_effort")
            resolved["effort"] = effort
            resolved["alias_resolved_to"] = target["model_id"]
            out.append(resolved)
    return out


_POLICY_CACHE: dict = {}


_REPO_ROOTS: dict[str, Path] = {}


def _repo_root_here() -> Path | None:
    """The repository holding the cwd, remembered per directory so routing does not fork git each call."""
    try:
        here = os.getcwd()
    except OSError:
        return None
    if here not in _REPO_ROOTS:
        ident = paths.repo_identity(here)
        if ident is None:
            return None  # not remembered: a repository may be created here later
        _REPO_ROOTS[here] = ident[0]
    return _REPO_ROOTS[here]


def live_user_policies(repo_root=None) -> list[dict]:
    """The user's denied/overkill policy as the user and repo config files say now.

    A denial applies the moment the user writes it, even to a run pinned earlier, so
    it can never be bypassed by a stale pin. `repo_root` defaults to the cwd's
    repository. Returns [] when nothing is set (the shipped default). Raises
    OSError, ValueError or yaml.YAMLError when the config cannot be read, so a
    caller that must fail closed (the probe) can tell that from "no denials"."""
    from office import config as cfg
    repo_root = repo_root if repo_root is not None else _repo_root_here()
    # Read here, not through `cfg.read_files`: this feeds only the denial lookup and must not
    # add a second read to the snapshot `office start` pins and baselines its drift check on.
    files = {tier: (path.read_text(encoding="utf-8") if path.is_file() else None)
             for tier, path in cfg.config_paths(repo_root).items()}
    cache_key = (str(repo_root), tuple(sorted(files.items(), key=lambda kv: kv[0])))
    policy = _POLICY_CACHE.get(cache_key)
    if policy is None:  # held in a local: concurrent probes share this cache and may clear it
        effective, warnings = cfg.resolve(repo_root, files=files)
        ignored = [w for w in warnings if w["reason"] == "type-mismatch-ignored"
                   and (w["key"] in ("routing", "routing.user_policy") or w["key"].startswith("routing.user_policy."))]
        if ignored:  # a malformed routing value is dropped by the merge: it may have been a denial
            raise ValueError(f"{ignored[0]['tier']} config {ignored[0]['key']} has the wrong type "
                             f"(expected {ignored[0]['expected']}, got {ignored[0]['got']})")
        policy = route_policy.user_policy(effective)
        _POLICY_CACHE.clear()
        _POLICY_CACHE[cache_key] = policy
    return [policy] if policy["denied"] or policy["overkill"] or policy["ceilings"] or policy["role_rules"] or policy["strict_roles"] else []


def required_user_policies(repo_root=None) -> list[dict]:
    """`live_user_policies`, refusing when the config cannot be read: a route the
    unreadable policy might deny is never offered, declared or discovered."""
    try:
        return live_user_policies(repo_root)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise state.Refused("policy-unreadable", f"the user or repo routing policy cannot be read ({exc})",
                            next_step="fix the config (office config --user / --repo) and retry") from exc


def current_user_policies(repo_root=None) -> list[dict]:
    """`live_user_policies`, or [] when the config cannot be read: an unreadable
    config already stops `office` elsewhere."""
    try:
        return live_user_policies(repo_root)
    except (OSError, ValueError, yaml.YAMLError):
        return []


def role_policy(config: dict, role: str) -> dict:
    roles = config.get("roles") or {}
    return roles.get(role) or roles.get(ROLE_POLICY_FALLBACK.get(role, ""), {}) or {}


def probe_quota(adapter: dict) -> dict:
    """Tightest remaining quota percent, or unknown/unavailable with a safe cause.

    A timed-out probe falls back to the harness's last good reading within
    `OFFICE_QUOTA_LAST_GOOD_TTL` (#941). Other failures stay unknown/unavailable.

    An adapter that sets `quota_probe.unknown_is_unlimited: true` declares a harness with no quota to
    exhaust: an unknown result (no probe command, or a probe that cannot tell) reads as full headroom,
    so routing does not set the route aside as quota-unknown (#1002). An unavailable result stays as is."""
    return _unknown_as_unlimited(adapter, _stale_fallback(adapter.get("id"), _probe_quota(adapter)))


UNLIMITED_CAUSE = "quota_probe.unknown_is_unlimited"


def _unknown_as_unlimited(adapter: dict, result: dict) -> dict:
    if result.get("status") != "unknown" or (adapter.get("quota_probe") or {}).get("unknown_is_unlimited") is not True:
        return result
    return {**result, "status": "ok", "tightest_remaining_percent": 100.0, "unlimited": True,
            "cause": f"{UNLIMITED_CAUSE} (probe: {result.get('cause') or 'unknown'})"}


def _probe_quota(adapter: dict) -> dict:
    """The cached probe. A successful result is cached per harness (`quota_cache_ttl`); a
    failed one is cached only briefly and stays unknown/unavailable, never ok (#450)."""
    harness = adapter.get("id")
    fixed = os.environ.get("OFFICE_QUOTA_FIXTURE")
    disabled = os.environ.get("OFFICE_QUOTA_PROBE") == "off"
    shared = _shared_cache_get(harness) if not fixed and not disabled else None
    if shared is not None:
        _QUOTA_CACHE[harness] = (time.time(), shared)
        return shared
    cached = _QUOTA_CACHE.get(harness)
    if not fixed and not disabled and cached and time.time() - cached[0] < _QUOTA_TTL:
        return cached[1]

    def unknown(cause: str) -> dict:
        return {"status": "unknown", "tightest_remaining_percent": None, "cause": cause}

    command = (adapter.get("quota_probe") or {}).get("command")
    result = unknown("no command configured")
    if fixed:
        # Test/eval fixture: {"codex": 40, "claude": null} — never a live probe.
        value = json.loads(fixed).get(harness)
        if isinstance(value, dict):
            result = _normalize_probe_result(value, unknown)
        else:
            result = (_normalize_probe_result({"tightest_remaining_percent": value}, unknown) if value is not None
                      else unknown("fixture returned null"))
        _QUOTA_CACHE[harness] = (time.time(), result)
        return result
    if disabled:
        result = unknown("probe disabled")
        _QUOTA_CACHE[harness] = (time.time(), result)
        return result
    if command:
        argv = [str(paths.resources_root() / c) if c.startswith("scripts/") else c for c in command]
        result = _run_probe(argv, unknown)
        _shared_cache_put(harness, result)
    _QUOTA_CACHE[harness] = (time.time(), result)
    return result


PROBE_TIMEOUT_S = 20
PROBE_RETRY_BACKOFF_S = 2.0


def _run_probe(argv: list[str], unknown) -> dict:
    """Run one probe command. Any timeout is retried once after a backoff (#941). A
    second timeout is marked `timed_out` so it can fall back to the last good reading.
    While the host is overloaded (gates.host_overloaded) it is `unavailable` with the load
    as its cause; on a quiet host it stays a plain unknown."""
    from office import gates
    for attempt in (1, 2):
        try:
            # stdin is closed, so a probe that reads it gets EOF rather than blocking (#941).
            proc = subprocess.run(portable.resolve_argv(argv), capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=PROBE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            if attempt == 1:
                time.sleep(PROBE_RETRY_BACKOFF_S)
                continue
            loaded = gates.host_overloaded()
            if not loaded:
                return {**unknown(f"command timed out after {PROBE_TIMEOUT_S} seconds"), "timed_out": True}
            return {"status": "unavailable", "tightest_remaining_percent": None, "timed_out": True,
                    "cause": f"command timed out twice after {PROBE_TIMEOUT_S} seconds; {loaded}"}
        except (OSError, subprocess.SubprocessError, TypeError, ValueError):
            return unknown("command could not be run or parsed")
        if proc.returncode != 0:
            return unknown(f"command exited with code {proc.returncode}")
        try:
            data = json.loads(proc.stdout)
        except (ValueError, RecursionError):
            return unknown("command returned invalid JSON")
        return _normalize_probe_result(data, unknown)
    return unknown("command could not be run or parsed")  # pragma: no cover


def _verified_pool(data: dict) -> dict:
    """Carry only an explicitly verified provider/account/pool identity from a live probe.

    A harness id, matching model family or similar percentage is NOT proof of
    a shared account. Never turn absent metadata into shared quota identity.
    """
    fields = ("provider", "account_id", "pool_id")
    if not isinstance(data, dict) or data.get("shared_pool_verified") is not True:
        return {}
    if not all(isinstance(data.get(f), str) and 0 < len(data[f].strip()) <= 160 for f in fields):
        return {}
    return {**{f: data[f].strip() for f in fields}, "shared_pool_verified": True}


# A probe window's remaining percent and the keys that may carry its reset time: claude-usage.py (`*_resets_at`) and
# codex-usage.py (`*_reset_at`), session first. A probe that reports one `reset_time` (or `window_reset_at`) is taken as is.
_PROBE_WINDOWS = (("session_remaining_percent", ("session_resets_at", "session_reset_at")),
                  ("weekly_remaining_percent", ("weekly_resets_at", "weekly_reset_at")))


def _reset_value(value):
    """A reset time a probe may report: a non-empty string (ISO) or a number (epoch seconds); never a bool."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value.strip() or None
    return value if _is_number(value) else None


def _probe_reset_time(data: dict):
    """The reset time of the probe's tightest window, as the probe reports it, or None. With several windows the one
    with the least remaining governs, and a tie goes to the later window (weekly): a harness out of both is out until
    the weekly reset. The caller parses it (`cooldowns.parse_reset`)."""
    if (direct := _reset_value(data.get("reset_time"))) is not None or \
            (direct := _reset_value(data.get("window_reset_at"))) is not None:
        return direct
    best, best_left = None, None
    for left_key, reset_keys in _PROBE_WINDOWS:
        reset = next((r for k in reset_keys if (r := _reset_value(data.get(k))) is not None), None)
        if reset is None:
            continue
        left = float(data[left_key]) if _is_number(data.get(left_key)) else math.inf
        if best_left is None or left <= best_left:
            best, best_left = reset, left
    return best


def _normalize_probe_result(data: dict, unknown) -> dict:
    if not isinstance(data, dict) or "tightest_remaining_percent" not in data:
        return unknown("command response missing tightest_remaining_percent")
    if data["tightest_remaining_percent"] is None:
        result = unknown(str(data.get("cause") or "command returned null tightest_remaining_percent"))
        if isinstance(data.get("families"), dict):  # a known family can still gate its own models
            result["families"] = {str(f): _normalize_family(str(f), raw) for f, raw in data["families"].items()}
        return {**result, **_verified_pool(data)}
    if isinstance(data["tightest_remaining_percent"], bool):
        return unknown("command returned a boolean tightest_remaining_percent")
    try:
        percent = float(data["tightest_remaining_percent"])
    except (TypeError, ValueError, OverflowError):
        return unknown("command could not be run or parsed")
    if not math.isfinite(percent):  # json accepts NaN and Infinity; neither is a reading
        return unknown("command returned a non-finite tightest_remaining_percent")
    result = {"status": "ok", "tightest_remaining_percent": percent, **_verified_pool(data)}
    if (reset := _probe_reset_time(data)) is not None:
        result["reset_time"] = reset
    if isinstance(data.get("families"), dict):
        result["families"] = {str(f): _normalize_family(str(f), raw) for f, raw in data["families"].items()}
    return result


def _normalize_family(family: str, raw) -> dict:
    """One probe family result; anything but a readable ok percent is unknown."""
    raw = raw if isinstance(raw, dict) else {}
    try:
        remaining = float(raw["tightest_remaining_percent"]) if raw.get("status") == "ok" else None
    except (KeyError, TypeError, ValueError, OverflowError):
        remaining = None
    if remaining is None or not math.isfinite(remaining) or isinstance(raw.get("tightest_remaining_percent"), bool):
        return {"status": "unknown", "tightest_remaining_percent": None,
                "reset_time": raw.get("reset_time"), "cause": f"{family} family quota not reported",
                **_verified_pool(raw)}
    return {"status": "ok", "tightest_remaining_percent": remaining, "reset_time": raw.get("reset_time"),
            **_verified_pool(raw)}


# Quota moves slowly relative to a dispatch; one successful probe result serves every
# short-lived office process for a few minutes (some probes take ~20s). OFFICE_QUOTA_CACHE_TTL
# (seconds) overrides it. A failed probe is remembered only for a short while, so a harness
# whose probe always times out does not cost every launch 20s; it is never reported as ok.
_SHARED_TTL = 300.0
_FAILED_TTL = 60.0


def _shared_ttl() -> float:
    try:
        ttl = float(os.environ.get("OFFICE_QUOTA_CACHE_TTL", _SHARED_TTL))
    except ValueError:
        return _SHARED_TTL
    return max(0.0, ttl) if math.isfinite(ttl) else _SHARED_TTL


# A timed-out probe (#941) uses the last successful reading for this long. The reading is
# marked stale with its age, so `office status` shows the route chosen on it. 0 disables.
_LAST_GOOD_TTL = 600.0


def _last_good_ttl() -> float:
    try:
        ttl = float(os.environ.get("OFFICE_QUOTA_LAST_GOOD_TTL", _LAST_GOOD_TTL))
    except ValueError:
        return _LAST_GOOD_TTL
    return max(0.0, ttl) if math.isfinite(ttl) else _LAST_GOOD_TTL


def _shared_cache_path() -> Path:
    return paths.state_home() / "quota-cache.json"


def _shared_entry(harness: str) -> dict | None:
    try:
        entry = json.loads(_shared_cache_path().read_text()).get(harness)
    except (OSError, ValueError, AttributeError, RecursionError):
        return None
    return entry if isinstance(entry, dict) else None


def _stamp(value) -> float | None:
    """A cache timestamp, or None when the file holds a corrupt one. A NaN or infinite stamp
    fails the `0 <= now - at < ttl` checks at each use, so it needs no check here."""
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _shared_cache_get(harness: str) -> dict | None:
    entry = _shared_entry(harness)
    if not entry or not isinstance(entry.get("result"), dict):
        return None
    result = entry["result"]
    ok = result.get("status") == "ok"
    if ok and not _valid_reading(result):
        return None
    ttl = _shared_ttl() if ok else min(_FAILED_TTL, _shared_ttl())
    at = _stamp(entry.get("at"))
    if at is not None and 0 <= time.time() - at < ttl:
        return result
    return None


def _is_number(value) -> bool:
    """A finite real number. Bools, numeric strings and integers too large for a float are not."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_reading(reading: dict) -> bool:
    """A stored ok reading whose percents are numbers. The cache file is not trusted: a bad value
    would otherwise reach the reserve check as a crash or as a reading that is not a number."""
    families = reading.get("families")
    fams = [f for f in families.values() if isinstance(f, dict) and f.get("status") == "ok"] \
        if isinstance(families, dict) else []
    try:
        return reading.get("status") == "ok" and all(
            _is_number(r["tightest_remaining_percent"]) for r in [reading, *fams])
    except KeyError:
        return False


def _shared_last_good(harness: str) -> tuple[float, dict] | None:
    """(age seconds, reading) of the last ok probe for this harness, if within the TTL."""
    last = (_shared_entry(harness) or {}).get("last_good")
    if not isinstance(last, dict) or not isinstance(last.get("result"), dict) \
            or not _valid_reading(last["result"]):
        return None
    at = _stamp(last.get("at"))
    if at is None:
        return None
    age = time.time() - at
    # A future stamp means the clock moved back: the reading's age is unknowable, so it is not used.
    return (age, last["result"]) if 0 <= age < _last_good_ttl() else None


def _stale_fallback(harness: str, result: dict) -> dict:
    """A timed-out probe becomes the harness's last good reading, marked stale, with each ok agy
    family marked too (quota_for_candidate hands a family result on alone). Any other result is
    returned without the internal `timed_out` marker. A stale value never stands in for an auth
    or parse failure."""
    last = _shared_last_good(harness) if result.get("timed_out") else None
    if last is None:
        return {k: v for k, v in result.items() if k != "timed_out"}
    age, reading = last
    stale = {"stale": True, "stale_age_s": round(age),
             "cause": f"probe timed out; last good reading {round(age)}s old"}
    families = reading.get("families")
    if isinstance(families, dict):
        reading = {**reading, "families": {
            name: {**fam, **stale} if isinstance(fam, dict) and fam.get("status") == "ok" else fam
            for name, fam in families.items()}}
    return {**reading, **stale}


def _shared_cache_put(harness: str, result: dict) -> None:
    """Read-modify-write under an flock so concurrent office processes do not
    drop each other's harness entries; the file itself is replaced atomically. A
    failed result keeps the harness's last good reading for `_shared_last_good`."""
    path = _shared_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "a") as lock:
            portable.lock_exclusive(lock)
            try:
                data = json.loads(path.read_text()) if path.exists() else {}
                if not isinstance(data, dict):
                    data = {}
            except (OSError, ValueError, RecursionError):
                data = {}
            now = time.time()
            prior = data.get(harness) if isinstance(data.get(harness), dict) else {}
            entry = {"at": now, "result": result}
            if result.get("status") == "ok":
                entry["last_good"] = {"at": now, "result": result}
            elif isinstance(prior.get("last_good"), dict):
                entry["last_good"] = prior["last_good"]
            data[harness] = entry
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data))
            portable.replace(tmp, path)
    except OSError:
        pass


_NOT_PROBED = (None, "no command configured", "probe disabled")


def quota_unknown_record(candidate: dict | None) -> dict | None:
    """Why a chosen route's quota was not read, or None when it was. Kept on the
    dispatch's route record and shown in `office status` (#450)."""
    quota = (candidate or {}).get("quota") or {}
    stale = bool(quota.get("stale"))
    if quota.get("status") == "ok" and quota.get("tightest_remaining_percent") is not None and not stale:
        return None
    if quota.get("cause") in _NOT_PROBED:
        return None  # no probe ran: nothing failed, so nothing to flag on every live task
    return {"harness": (candidate or {}).get("adapter_id") or (candidate or {}).get("harness"),
            "status": "stale" if stale else quota.get("status") or "unknown",
            "cause": quota.get("cause") or "quota not probed"}


def vision_proven(con: sqlite3.Connection, candidate: dict, adapter: dict) -> bool:
    from office import conformance
    return conformance.proof_status(con, candidate, adapter, "vision") == "pass"


def vision_note(con: sqlite3.Connection, candidate: dict) -> str:
    """Why a visual route has no `vision` capability yet. A proof binds to the
    exact harness version and adapter, so an upgrade leaves it unproven (#211)."""
    row = con.execute("SELECT harness_version, result, proved_at FROM capability_proofs WHERE capability='vision' "
                      "AND harness=? AND model=? AND effort IS ? ORDER BY proved_at DESC LIMIT 1",
                      (candidate.get("harness"), candidate.get("invocation_model_id"), candidate.get("effort"))).fetchone()
    how = "the first visual gate probes it, or office doctor --probe-vision"
    if row is None:
        return f"vision never probed on this route; {how}"
    return (f"vision unproven for {candidate.get('harness')} {candidate.get('harness_version')} "
            f"(last {row['result']} on {row['harness_version']}, {row['proved_at'][:10]}); {how}")


_FAMILY_VERSION = re.compile(r"^([a-z]+)-(\d+(?:\.\d+)*)")


def below_family_floor(model_id: str | None, floors: dict | None) -> str | None:
    """The floor a model_id like gemini-3.6-flash falls under, else None."""
    match = _FAMILY_VERSION.match(model_id or "")
    if not match or not floors or match.group(1) not in floors:
        return None
    floor = str(floors[match.group(1)])
    version = tuple(int(p) for p in match.group(2).split("."))
    if version < tuple(int(p) for p in floor.split(".")):
        return floor
    return None


def _probe_view(rec: dict | None) -> dict | None:
    if not rec:
        return None
    return {"result": rec.get("result"), "reason_class": rec.get("reason_class"), "detail": rec.get("detail"),
            "probed_at": rec.get("probed_at"), "fresh": True, "attempt_id": rec.get("attempt_id")}


def build_candidates(con: sqlite3.Connection, role: str, *, probe: bool = True,
                     family_floors: dict | None = None,
                     quota_snapshot: dict[str, dict] | None = None,
                     discovery: dict | None = None,
                     user_policies: list[dict] | None = None,
                     allow_policies: list[dict] | None = None, manual_models: frozenset[str] = frozenset(),
                     task_size: str | None = None, vision_probe: bool = False) -> tuple[list[dict], list[dict]]:
    """Return (candidates, skipped). Every active catalog row lands in exactly one of
    them: `skipped` names each row that is not a candidate, with a `category`
    (denied, not-eligible, untried, floor, not-installed, no-profile) and a reason.

    `discovery` is the run's pinned `routing.discovery` settings when discovery
    applies to this call (#494). Rows that are not dispatchable but are explicitly
    discovery-eligible then become candidates carrying `route_status` and, when
    `con` has one, the fresh exact probe record. They are never available routes;
    routing keeps them out of the eligible slate. `user_policies` (default: the
    user's current policy) removes denied routes; routing passes [] and rejects
    denied routes itself, with the policy source, at stage 1.

    `allow_policies` (default: `user_policies`) are the policies whose role allow makes a route
    dispatchable (#845): an allowed route is a candidate even when its catalog row, a user catalog
    overlay or the family floor says otherwise, and it needs no probe. Routing still applies deny,
    capability, quota and independence rules to it.

    `vision_probe` (office doctor --probe-vision) lists the visual reviewer's exact Hydrogen and Helium routes without
    the user's allow so their vision proofs can be recorded. The proof alone never dispatches them: routing still needs
    the user's exact allow (hydrogen_trials.route_refusal).
    """
    from office import onboarding, route_probe
    kind = KIND_FOR_ROLE.get(role, "worker")
    sources = adapters.load_sources()
    all_adapters = {aid: entry[0] for aid, entry in sources.items()}
    policies = current_user_policies() if user_policies is None else user_policies
    allow_pols = policies if allow_policies is None else allow_policies
    candidates, skipped, not_routable = [], [], []
    free_models_allowed = onboarding.free_models_enabled()
    for row in catalog_rows():
        harness = row.get("invocation_harness")
        adapter = all_adapters.get(harness)
        label = f"{harness}/{row.get('model_id')}@{row.get('effort')}"
        state = route_policy.row_status(row)
        # A generic user allow or discovery cannot promote a planner-only model.
        if block := route_policy.hard_model_block(row, role, task_size):
            skipped.append({"candidate": label, "category": "role-deny", "reason": block})
            continue
        is_free_model = route_policy.is_free_model(row)
        if is_free_model and not free_models_allowed:
            skipped.append({"candidate": label, "category": "free-model-opt-in",
                            "reason": "free model excluded because user opt-in is disabled"})
            continue
        if row.get("status_reason"):
            state = {**state, "reason": row["status_reason"]}
        if adapter and adapters.installed(adapter) and (why := route_policy.provider_unreachable(row)):
            skipped.append({"candidate": label, "category": route_policy.PROVIDER_UNREACHABLE, "reason": why})
            continue
        floor = below_family_floor(row.get("model_id"), family_floors)
        allowed = None
        identity = {"harness": harness, "model_id": row.get("model_id"),
                    "invocation_model_id": row.get("invocation_model_id") or row.get("model_id"),
                    "alias_resolved_to": row.get("alias_resolved_to"), "effort": row.get("effort")}
        if (row.get("dispatchable") is False or floor) and allow_pols and adapter and adapters.installed(adapter):
            identity["harness_version"] = adapters.route_version(harness, adapter, sources)
            allowed = route_policy.user_allows(identity, role, allow_pols)
        is_vision_probe = False
        if gated := hydrogen_trials.gated_model(row):
            if role == "executor" and gated in manual_models:
                allowed = {"source": "hydrogen-manual", "rule": label}
            else:
                if (vision_probe and role == "visual_reviewer" and harness == "agy"
                        and row.get("effort") == hydrogen_trials.REVIEW_EFFORTS["visual_reviewer"]):
                    is_vision_probe = True
                sizes = [size for size in route_policy.SIZES
                         if hydrogen_trials.user_allowed(route_policy.effective_role_state(identity, role, allow_pols, size))
                         and hydrogen_trials.route_refusal(identity, role=role, size=size, manual=False,
                                                           user_allowed=True) is None]
                if not allowed or (task_size is not None and task_size not in sizes) or not sizes:
                    allowed = None
                else:
                    # Every size covered is an unsized allow: no user_allow_sizes, so a role that routes with
                    # no task size (a code reviewer, H4 #1178) is not refused as "an unknown size".
                    allowed = {**allowed, "sizes": None if len(sizes) == len(route_policy.SIZES) else sizes}
        if (allowed or is_vision_probe) and row.get("dispatchable") is False:
            # The user's allow outranks the catalog or an overlay: no proof, qualification or trust gate (#845).
            why = "a user catalog overlay disabled it" if row.get("user_disabled") else (
                row.get("invocation_source") or "the catalog row is not dispatchable")
            prefix = (f"dispatchable by role {role} allow ({allowed['source']}: {allowed.get('rule')})"
                      if allowed else f"listed for {role} vision probe (vision-probe: {label})")
            state = {"status": "available", "discovery_eligible": False, "reason": f"{prefix}; {why}"}
        elif row.get("dispatchable") is False and not (discovery and state["discovery_eligible"]):
            if state["discovery_eligible"]:
                not_routable.append({"candidate": label, "category": "untried",
                                     "reason": "discovery-eligible but discovery is off for this role or run: "
                                               + state["reason"]})
            else:
                not_routable.append({"candidate": label, "category": "not-eligible",
                                     "reason": f"not a candidate: {state['reason']}"})
            continue
        if floor and not (allowed or is_vision_probe):
            skipped.append({"candidate": label, "category": "floor", "reason": f"below model family floor {floor}"})
            continue
        if not adapter or not adapters.profile_for(adapter, kind, row.get("invocation_model_id") or row.get("model_id"),
                                                   row.get("effort")):
            skipped.append({"candidate": label, "category": "no-profile", "reason": f"no {kind} launch profile"})
            continue
        if not adapters.installed(adapter):
            skipped.append({"candidate": label, "category": "not-installed", "reason": f"{harness} not installed"})
            continue
        version = adapters.route_version(harness, adapter, sources)
        cand = {
            "harness": harness,
            "harness_version": version,
            "model_id": row.get("model_id"),
            "lineage_key": row.get("lineage_key"),
            "generation_version": row.get("generation_version"),
            "invocation_model_id": row.get("invocation_model_id") or row.get("model_id"),
            "invocation_source": row.get("invocation_source"),
            "effort": row.get("effort"),
            "benchmark_indexes": row.get("benchmark_indexes") or {},
            "task_benchmarks": row.get("task_benchmarks") or [],
            "capabilities": sorted(set(adapter.get("capabilities") or [])),
            "adapter_id": adapter.get("id"),
            "adapter_hash": adapters.adapter_hash(adapter),
            "cost": _cost(row),
            "price_fields": row.get("price_fields") or {},
            "speed_fields": row.get("speed_fields") or {},
            "route_status": state["status"], "status_reason": state["reason"],
            "free_model": is_free_model,
            "max_concurrent": _max_concurrent(row, adapter, is_free_model),
            "discovery": state["discovery_eligible"], "probe_key": None,
        }
        if allowed:
            cand["user_allowed"] = True
            if row.get("dispatchable") is False and allowed.get("sizes") is not None:
                # Admitted over a catalog or overlay disable by an allow scoped to these sizes only (#850).
                cand["user_allow_sizes"] = allowed["sizes"]
        if is_vision_probe:
            # Dedicated marker for doctor --probe-vision; never read by routing/dispatch decisions (#1774).
            cand["vision_probe"] = True
        if row.get("alias_resolved_to"):
            cand["alias_resolved_to"] = row["alias_resolved_to"]
        # Role-aware (#837): a role allow outranks a legacy global deny, a role deny stays role-scoped.
        role_rule = route_policy.effective_role_state(cand, role, policies) if policies else None
        if role_rule and role_rule["state"] == "deny":
            skipped.append({"candidate": label, "category": "denied",
                            "reason": role_rule.get("reason") or f"{role} is denied by {role_rule['source']}: {role_rule.get('rule')}"})
            continue
        if state["discovery_eligible"]:
            cand["probe_key"] = route_probe.key(cand, adapter)
            fresh = route_probe.status(con, cand, adapter=adapter, ttl_days=discovery["probe_ttl_days"],
                                       timeout_s=discovery["probe_timeout_s"]) if con is not None else None
            cand["probe"] = _probe_view(fresh)
            refined = route_policy.row_status(row, fresh)
            cand["route_status"], cand["status_reason"] = refined["status"], refined["reason"]
        if kind == "vision" and vision_proven(con, cand, adapter):
            cand["capabilities"] = sorted(set(cand["capabilities"]) | {"vision"})
        cand["quota"] = {"status": "unknown", "tightest_remaining_percent": None}
        candidates.append(cand)
    skipped.extend(not_routable)
    # An allow naming a route the catalog does not have cannot dispatch: say so, never drop it silently (#845).
    rows_all = catalog_rows()
    for spec in route_policy.allow_specs(role, allow_pols):
        harness_, model_, effort_ = route_policy.spec_parts(spec)
        if not model_ or not harness_:
            continue
        if not any(r.get("invocation_harness") == harness_ and model_ in (r.get("model_id"), r.get("invocation_model_id"))
                   and (not effort_ or r.get("effort") == effort_) for r in rows_all):
            skipped.append({"candidate": spec, "category": "not-in-catalog",
                            "reason": f"allowed for {role}, but the catalog has no such route; add it: "
                                      f"office model add {harness_}/{model_} --effort {effort_ or '<effort>'}"})
    if quota_snapshot is not None:
        for c in candidates:
            c["quota"] = quota_for_candidate(c, quota_snapshot.get(c["adapter_id"], c["quota"]))
    elif probe and candidates:
        # One probe per harness that has a candidate, all at once.
        needed = sorted({c["adapter_id"] for c in candidates})
        with ThreadPoolExecutor(max_workers=len(needed)) as pool:
            quotas = dict(zip(needed, pool.map(lambda h: probe_quota(all_adapters[h]), needed)))
        for c in candidates:
            c["quota"] = quota_for_candidate(c, quotas[c["adapter_id"]])
    return candidates, skipped


def probe_quota_snapshot(con: sqlite3.Connection, roles: list[str], *, family_floors: dict | None = None) -> dict[str, dict]:
    """Probe each adapter represented in the plan's routing roles once."""
    needed = set()
    for role in roles:
        built, _ = build_candidates(con, role, probe=False, family_floors=family_floors)
        needed.update(c["adapter_id"] for c in built)
    all_adapters = adapters.load_all()
    needed = sorted(needed)
    if not needed:
        return {}
    with ThreadPoolExecutor(max_workers=len(needed)) as pool:
        return dict(zip(needed, pool.map(lambda h: probe_quota(all_adapters[h]), needed)))


def _cost(row: dict) -> dict:
    price = row.get("price_fields") or {}
    out = price.get("output_per_mtok")
    return {"money_estimate": float(out) if isinstance(out, (int, float)) else None}


def _max_concurrent(row: dict, adapter: dict, is_free_model: bool) -> int | None:
    """Resolve a catalog row cap before the adapter default for free models."""
    cap = row.get("max_concurrent")
    return cap if cap is not None else (adapter.get("free_model_max_concurrent") if is_free_model else None)


def parse_route_override(text: str) -> dict:
    """'harness/model@effort' (any part optional except model)."""
    harness = None
    rest = text
    if "/" in text:
        harness, rest = text.split("/", 1)
    model, _, effort = rest.partition("@")
    return {"harness": harness or None, "model_id": model, "effort": effort or None}


# Aliases that name a family without its vendor prefix.
_FAMILY_ALIASES = {"opus": "claude", "sonnet": "claude", "haiku": "claude", "fable": "claude",
                   "luna": "gpt", "astra": "gpt", "sol": "gpt", "terra": "gpt"}


def model_family(model_id: str | None) -> str | None:
    """The vendor family a model belongs to (claude, gpt, gemini, ...): the
    independence unit for review. `claude-sonnet-5-5` and `sonnet` are both claude."""
    head = (model_id or "").lower().split("-", 1)[0]
    return _FAMILY_ALIASES.get(head, head) or None


def infer_route(size: str | None, role: str, harness: str | None = None, model: str | None = None,
                family: str | None = None, *, policy: dict | None = None) -> dict:
    """The exact route a route without an effort names for a task of `size` (#1378).

    Returns {harness, model_id, effort, why}. The size's executor-policy rung entry whose harness and model
    (or model family) match gives the effort; a conditional or canary rung still gives its own. A
    harness/model with no rung entry takes the lowest catalog effort that meets the size floor. Harness-only
    and family-only names resolve from rung entries alone. A missing or ambiguous match is refused with the
    choices. Only executor and worker routes are sized."""
    policy = policy or executor_slates.POLICY
    spec = f"{harness or '*'}/{model or family or '*'}"
    if role not in routing.ADAPTIVE_ROLES:
        raise state.Refused("effort-not-inferable", f"{spec} names no effort, and only executor and worker routes "
                            f"infer one from the task size ({role} has none)",
                            next_step=f"name the effort: {harness or '<harness>'}/{model or '<model>'}@<effort>")
    if size not in policy["floors"]:
        raise state.Refused("effort-not-inferable", f"{spec} names no effort, and the task has no size to infer it from",
                            next_step="name the effort (<harness>/<model>@<effort>) or give the task a task_size")
    entries = executor_slates.ideal_seed(size, policy, role=role)
    catalog = catalog_rows() if harness and model else []
    rows = [r for r in catalog if r.get("invocation_harness") == harness
            and model in (r.get("model_id"), r.get("invocation_model_id"))]
    names = {model} | {n for r in rows for n in (r.get("model_id"), r.get("alias_resolved_to")) if n}
    found: dict[tuple, dict] = {}
    for entry in entries:
        if ((not harness or entry.get("harness") in (None, harness))
                and (not model or entry["model_id"] in names)
                and (not family or model_family(entry["model_id"]) == family)):
            found.setdefault((entry.get("harness") or harness, entry["model_id"], entry["effort"]), entry)
    if len(found) == 1:
        (h, m, effort), entry = next(iter(found.items()))
        return {"harness": h, "model_id": m, "effort": effort,
                "why": f"effort inferred from size {size} (executor-policy rung {entry.get('rung', '-')} {h}/{m}@{effort})"}
    if found:
        listed = ", ".join(f"{h or '*'}/{m}@{e}" for h, m, e in found)
        raise state.Refused("effort-ambiguous", f"{spec} matches several {size} executor-policy rungs: {listed}",
                            next_step="name one exact route: <harness>/<model>@<effort>")
    index, floor = policy["benchmark_index"], policy["floors"][size]
    if rows:
        from office import onboarding
        order = onboarding.EFFORT_ORDER
        rows.sort(key=lambda r: order.index(r["effort"]) if r.get("effort") in order else len(order))
        def scored(row: dict) -> dict:
            # The model's score at that effort, from any harness that publishes it (pi rows carry none of their own).
            if isinstance((row.get("benchmark_indexes") or {}).get(index), (int, float)):
                return row
            same = (row.get("alias_resolved_to") or row.get("model_id"), row.get("effort"))
            score = next((s for r in catalog if (r.get("alias_resolved_to") or r.get("model_id"), r.get("effort")) == same
                          and isinstance(s := (r.get("benchmark_indexes") or {}).get(index), (int, float))), None)
            return {**row, "benchmark_indexes": {**(row.get("benchmark_indexes") or {}), index: score}}
        rows = [scored(r) for r in rows]
        for row in rows:
            if (executor_slates.benchmark_gate(row, size, policy) is None
                    or executor_slates.floor_exception(row, size, role, policy)):
                return {"harness": harness, "model_id": model, "effort": row["effort"],
                        "why": f"effort inferred from size {size} (lowest catalog effort meeting {index} >= {floor})"}
        listed = ", ".join(f"@{r.get('effort')} ({(r.get('benchmark_indexes') or {}).get(index) or 'unscored'})"
                           for r in rows)
        raise state.Refused("effort-not-inferable",
                            f"{spec} has no {size} executor-policy rung and no catalog effort meets {index} >= {floor}: "
                            f"{listed}", next_step=f"name the effort: {harness}/{model}@<effort>")
    listed = ", ".join(f"{e.get('harness') or '*'}/{e['model_id']}@{e['effort']}" for e in entries)
    raise state.Refused("effort-not-inferable", f"{spec} matches no {size} executor-policy rung"
                        + ("" if family or not model else " and no catalog row") + f"; {size} rungs: {listed}",
                        next_step="name one of those routes, or an exact <harness>/<model>@<effort>")


# agy's "Claude and GPT models" group shares one allowance.
_AGY_QUOTA_FAMILY = {"gpt": "claude"}


def quota_for_candidate(candidate: dict, quota: dict | None = None) -> dict:
    """Return an Agy candidate's model-family quota, or the harness-wide result.

    Probes without a ``families`` mapping keep the pre-family contract and apply
    to every candidate on the harness.
    """
    result = quota if quota is not None else candidate.get("quota") or {}
    if candidate.get("adapter_id") != "agy" and candidate.get("harness") != "agy":
        return result
    families = result.get("families") if isinstance(result, dict) else None
    family = model_family(candidate.get("model_id"))
    family = _AGY_QUOTA_FAMILY.get(family, family)
    # A Gemini generation the probe reports on its own (gemini-4: Hydrogen, #1339)
    # gates on that number; older probe output without it keeps the family reading.
    generation = re.match(r"gemini-\d+", (candidate.get("model_id") or "").lower())
    keys = ([generation.group(0)] if generation else []) + [family]
    family_result = next((families[k] for k in keys if isinstance(families.get(k), dict)), None) \
        if isinstance(families, dict) else None
    if isinstance(family_result, dict):
        # Provider-account metadata from the parent is only inherited when the
        # family does not publish its own identity. Do not merge unverified IDs.
        return {**_verified_pool(result), **family_result}
    return result


SLUG_HARNESSES = frozenset({"pi"})  # harnesses whose --model only accepts a provider/model slug


def _provider_slug(harness: str, model: str, rows: list[dict]) -> str:
    """The invocation slug a bare alias names on a slug-only harness (#1185). A model with a
    catalog row of its own keeps that row; otherwise its lineage must reach exactly one slug."""
    from office.state import Refused
    if any(model == r.get("model_id") for r in rows):
        return model
    lineage = model_lineages.alias_lineages().get(model) or (model_lineages.identify(model) or {}).get("lineage_key")
    slugs = sorted({r["invocation_model_id"] for r in rows if lineage and r.get("lineage_key") == lineage
                    and "/" in (r.get("invocation_model_id") or "")})
    if len(slugs) == 1:
        return slugs[0]
    found = f"matches {', '.join(slugs)}" if slugs else "matches no registered row"
    raise Refused("model-needs-provider", f"{harness} needs a provider-qualified model, and {model!r} {found}",
                  next_step=f"name the route as {harness}/<provider>/{model}@<effort>, "
                            f"e.g. office model add {harness}/<provider>/{model} --effort medium")


def declared_candidate(harness: str, model: str, effort: str | None = None, *, repo_root=None, role: str = "executor",
                       run_id: str | None = None, scope: str | None = None, claim: bool = False) -> dict:
    """A candidate the user named with --as/--review-as. It bypasses the
    registry, trust, and floors, but still resolves through the catalog when a
    row matches, so `agy/gemini-3.8-flash@medium` invokes the combined slug
    `gemini-3.8-flash-medium` the harness actually accepts. `harness@2` pins the
    installed major the way Office status prints it."""
    from office import onboarding, scoring
    from office.state import Refused, Usage
    harness, pin_sep, pinned_major = harness.partition("@")
    adapter = adapters.load_all().get(harness)
    if adapter is None:
        raise Usage("unknown-harness", f"--as names harness {harness!r}, which has no adapter",
                    next_step="use one of: " + ", ".join(sorted(adapters.load_all())))
    all_rows = [r for r in catalog_rows() if r.get("invocation_harness") == harness]
    if harness in SLUG_HARNESSES and "/" not in model:
        model = _provider_slug(harness, model, all_rows)
    rows = [r for r in all_rows if model in (r.get("model_id"), r.get("invocation_model_id"))]
    if effort:
        rows = [r for r in rows if r.get("effort") == effort] or rows
    # A row named exactly what the user typed beats an alias that invokes it.
    rows.sort(key=lambda r: r.get("model_id") != model)
    row = rows[0] if len(rows) == 1 or (rows and effort) else None
    # Only a route the catalog does not know at all can be judged by its slug; any catalog
    # match, even an ambiguous one, keeps the catalog's answer.
    named_free = not rows and route_policy.is_explicit_free_slug(harness, model)
    # An ambiguous match (several rows, no effort) is free if any matching row is, so an
    # omitted effort cannot step around the opt-in.
    free_model = (route_policy.is_free_model(row) if row is not None
                  else any(route_policy.is_free_model(r) for r in rows)) or named_free
    if free_model and not onboarding.free_models_enabled():
        why = "names itself free" if named_free else "is marked free"
        raise Refused("free-model-opt-in", f"{harness}/{model} {why} and requires explicit opt-in",
                      next_step="office onboard --enable-free-models")
    # A user-denied route is not selectable by any manual route either (--as, --review-as,
    # amend route). Overkill is automatic-only and never blocks a declared route (#494).
    version = adapters.route_version(harness, adapter)
    installed = scoring.harness_major(version)
    if pin_sep and (not pinned_major.isdigit() or installed != str(int(pinned_major))):
        raise Refused("harness-major-mismatch",
                      f"{harness}@{pinned_major} pins a major, but the installed {harness} major is {installed}",
                      next_step=f"office route policy --effective --role {role} shows each route under the installed {harness}")
    named = {"harness": harness, "harness_version": version, "model_id": (row or {}).get("model_id") or model,
             "invocation_model_id": (row or {}).get("invocation_model_id") or model,
             "alias_resolved_to": (row or {}).get("alias_resolved_to"),
             "effort": effort or (row or {}).get("effort") or "none",
             "lineage_key": (row or {}).get("lineage_key"),
             "generation_version": (row or {}).get("generation_version")}
    # Do not let direct --as, --review-as or a signed ordinary deny override
    # bypass a planner-only technical qualification boundary.
    if block := route_policy.fable_role_block(named, role):
        raise Refused("route-denied", block, scope=role,
                      next_step="complete exact Claude Code planner-role qualification before Fable activation")
    # The task's size, so a size-scoped allow or deny reads here as it does at routing time (#850, #1428).
    task_size = _recorded_task_size(run_id, scope)
    # Helium executes XS-L tasks at low, medium or high (never XL) and reviews code and plans at high and visuals at
    # low: hydrogen_trials then decides the task or review, like Hydrogen's. Every other pin stays held.
    if route_policy.is_helium(named):
        # The gate's own refusal for an XL task or a missing effort, so the code names the model.
        gate = hydrogen_trials.executor_refusal(named, size=task_size or "S", manual=True) if role == "executor" and (
            task_size == "XL" or named["effort"] in (None, "", "none")) else None
        if gate:
            raise Refused(gate[0], gate[1], scope=role, next_step=gate[2])
        if role in hydrogen_trials.REVIEW_ROLES and named["effort"] in (None, "", "none"):
            want = hydrogen_trials.REVIEW_EFFORTS[role]
            raise Refused(hydrogen_trials.code(hydrogen_trials.HELIUM, "effort-missing"),
                          f"--review-as {hydrogen_trials.HELIUM} names no effort, and Helium reviews {role} at @{want} only",
                          scope=role, next_step=f"use agy/{hydrogen_trials.HELIUM}@{want} with a fresh exact probe pass")
        if block := route_policy.hard_model_block(named, role, task_size):
            raise Refused("route-denied", block, scope=role,
                          next_step=("route this role or task elsewhere; Helium covers XS-L executors at low, medium "
                                     "or high, code and plan review at high, and visual review at low"))
    active_policy = route_policy.effective_role_state(named, role, required_user_policies(repo_root), task_size)
    policy_override = None
    if active_policy["state"] == "deny":
        from office import route_override
        receipt = route_override.find_valid(run_id, role, named, size=task_size)
        context = f"{role} {harness}/{named['model_id']}@{named['effort']}"
        # Validation only checks the receipt is free for this scope; a launch (claim=True) takes it atomically.
        if receipt and (route_override.record_use(receipt, context, scope=scope) if claim
                        else route_override.available_for(receipt, scope)):
            # A genuine, signed user receipt overrides policy only; the capability, sandbox and
            # independence checks the caller applies next are untouched.
            policy_override = {"receipt": receipt["id"], "overrides": active_policy}
        else:
            denied = active_policy.get("reason") or f"{role} is denied by {active_policy['source']}: {active_policy.get('rule')}"
            way_back = ("it stays denied until you change the policy: office config routing.user_policy.denied_models "
                        f"--user (or --repo) to remove {harness}/{model}"
                        if active_policy["source"] == "legacy-user-deny" else
                        f"it stays denied until you change the policy: office route neutral|allow {harness}/{model}@{named['effort']} --role {role}")
            raise state.Refused("route-denied", denied, next_step=(
                f"office route policy --effective --role {role} shows the verdict for every route; {way_back}. "
                "A quote or orchestrator pin cannot override a deny; the user can issue a one-off override "
                f"in their own terminal: office route override {harness}/{model}@{named['effort']} --role {role} "
                "--run <run> --reason \"<why>\""))
    # A declared visual reviewer is the user's own allow, so the route's vision launch profile is the capability.
    # The proof routed candidates need is not asked of it; a harness with no such profile still lacks `vision`.
    capabilities = set(adapter.get("capabilities") or [])
    if KIND_FOR_ROLE.get(role) == "vision" and adapters.profile_for(adapter, "vision", named["invocation_model_id"],
                                                                    named["effort"]):
        capabilities.add("vision")
    return {
        "harness": harness,
        "harness_version": version,
        "model_id": (row or {}).get("model_id") or model,
        "invocation_model_id": (row or {}).get("invocation_model_id") or model,
        "invocation_source": "user-override",
        "effort": effort or (row or {}).get("effort") or "none",
        "benchmark_indexes": (row or {}).get("benchmark_indexes") or {},
        "task_benchmarks": (row or {}).get("task_benchmarks") or [],
        "capabilities": sorted(capabilities),
        "adapter_id": adapter.get("id"),
        "adapter_hash": adapters.adapter_hash(adapter),
        "cost": _cost(row or {}),
        "price_fields": (row or {}).get("price_fields") or {},
        "speed_fields": (row or {}).get("speed_fields") or {},
        "free_model": free_model,
        "quota": {"status": "unknown", "tightest_remaining_percent": None},
        "override": True,
        **({"policy_override": policy_override} if policy_override else {}),
    }


def _recorded_task_size(run_id: str | None, task_id: str | None) -> str | None:
    """The task's own planned size (XS-XL), or None: a receipt without an effort infers it from this (#1378)."""
    if not run_id or not task_id:
        return None
    from contextlib import closing
    from office import db
    try:
        with closing(db.connect()) as con:
            return state.task_size(state.get_task(con, run_id, task_id))
    except sqlite3.Error:
        return None


def route_cooldown_until(con: sqlite3.Connection, candidate: dict) -> str | None:
    """Expiry of the latest live quota or runtime cooldown on this candidate's route, or None (#958).

    Checks the keys routing.route checks: the invocation across efforts (a quota wall), and its demotion,
    harness-wide and shared-pool keys. A user-declared route bypasses routing, so it needs this check of its own."""
    model = candidate.get("invocation_model_id") or candidate.get("model_id")
    keys = {routing.cooldown_key(candidate.get("harness"), model), *routing._demotion_keys(candidate)}
    marks = ",".join("?" for _ in keys)
    return con.execute(f"SELECT MAX(expires_at) FROM route_cooldowns WHERE expires_at>? AND route IN ({marks})",
                       (datetime.now(timezone.utc).isoformat(), *keys)).fetchone()[0]


def reserve_block(candidate: dict, config: dict | None, role: str) -> str | None:
    """Why a user-declared route may not launch for `role` under the run's protected quota reserve, or None.

    A declared route skips routing, so it needs the check routing applies to every candidate: the harness's
    quota is probed (as route_role does) and read through the same gate against the role's pinned reserve."""
    adapter = adapters.load_all().get(candidate.get("adapter_id") or candidate.get("harness") or "")
    if adapter is None or os.environ.get("OFFICE_QUOTA_PROBE") == "off":
        return None
    quota = quota_for_candidate(candidate, probe_quota(adapter))
    gate = routing._quota_gate({**candidate, "quota": quota}, office_config.quota_reserve_percent(config, role))
    return gate[1] if gate else None


def declared_decision(text: str, *, flag: str = "--as", role: str | None = None,
                      config: dict | None = None, repo_root=None, run_id: str | None = None,
                      scope: str | None = None, claim: bool = False) -> dict:
    """A routing decision for a user-declared `harness/model[@effort]`.

    A user override bypasses the registry, trust and floors, but not what the
    harness can do: with `role`, the declared route must satisfy that role's
    `required_capabilities` (the same gate routed candidates clear at selection),
    so a builder-only harness is never dispatched as a planner or reviewer."""
    from office.state import Refused, Usage
    want = parse_route_override(text)
    if not want["harness"] or not want["model_id"]:
        raise Usage("invalid-override", f"{flag} {text!r}: expected <harness>/<model>[@effort]")
    cand = declared_candidate(want["harness"], want["model_id"], want["effort"], repo_root=repo_root, role=role or "executor",
                          run_id=run_id, scope=scope, claim=claim)
    # #1143 is a hard exception to the legacy #845 quoted allow: even the
    # user's --as cannot skip exact Hydrogen (or Helium) identity qualification or
    # select XL. No run/scope means there is no trustworthy size classification.
    # #1282: --as picks the effort for an XS-L task; every refusal names its own cause and next step.
    if model := hydrogen_trials.gated_model(cand):
        from contextlib import closing
        from office import db
        # A pinned Hydrogen reviewer has no task size (H4, #1178; H5): dispatch --review-as, review --as, rerun and the
        # gate's pin checks name only the run. An executor still needs the task that classifies its size.
        if not run_id or (not scope and (role or "executor") not in hydrogen_trials.REVIEW_ROLES):
            raise Refused(hydrogen_trials.code(model, "no-task-size"),
                          f"{hydrogen_trials.label(model)} manual routing needs a run and task that classify its size",
                          next_step="name the run and task so its size is known, or route it to another harness")
        with closing(db.connect()) as proof_con:
            pinned = state.get_run(proof_con, run_id)
            task = state.get_task(proof_con, run_id, scope)
            size = ((task or {}).get("descriptor") or {}).get("task_size") or ((pinned or {}).get("risk") or {}).get("size_class")
            # A manual --review-as is not the exact user allow a Hydrogen review needs (H4, #1178).
            allowed = (role in hydrogen_trials.REVIEW_ROLES and hydrogen_trials.user_allowed(
                route_policy.effective_role_state(cand, role, required_user_policies(repo_root), size)))
            denial = hydrogen_trials.manual_denial(proof_con, cand, role=role or "executor", size=size,
                                                   user_allowed=allowed)
            if denial:
                code, message, next_step = denial
                raise Refused(code, message, next_step=next_step)
    if role:
        required = set(role_policy(config or {}, role).get("required_capabilities") or [])
        missing = sorted(required - set(cand.get("capabilities") or []))
        if missing:
            raise Refused(
                "capability-missing",
                f"{flag} {text!r}: {want['harness']} declares capabilities {cand.get('capabilities') or []}, "
                f"which lacks {missing} that role {role} requires",
                scope=role,
                next_step=f"use a route whose harness declares {', '.join(missing)} for {role}",
            )
    triple = routing.candidate_id(cand)
    return {"status": "selected", "selected": triple, "candidate": cand, "override": True,
            "selection_disclosure": {"triple": triple, "reason": f"user override ({flag} {text})", "override": True},
            "skipped": []}


def _slate_gear(run: dict) -> str | None:
    """The gear the size slate and its floors read. A greenfield build is one XL executor task (#936)."""
    return "XL" if greenfield.enabled(run) else run.get("gear")


def _uses_size_slate(policy_cfg: dict, run: dict, task_size: str | None, role: str,
                     executor_policy: dict | None = None) -> bool:
    """True when the #809 ideal slate, not a user seed, nominates this sized XS-XL run's routes (#846)."""
    executor_policy = executor_policy or executor_slates.POLICY
    sizes = executor_policy["floors"]
    return (role in routing.ADAPTIVE_ROLES and _slate_gear(run) in sizes
            and task_size in sizes
            and task_size not in (policy_cfg.get("preferred_seed_by_size") or {}))


def uses_size_slate(config: dict, run: dict, task_size: str | None) -> bool:
    """Whether an executor task of this size is routed by the shipped lists, the frontend ones included."""
    return _uses_size_slate(role_policy(config, "executor"), run, task_size, "executor")


def _preferred_seed(policy_cfg: dict, run: dict, task_size: str | None = None,
                    role: str = "executor", executor_policy: dict | None = None):
    """A per-size seed wins, then the #809 ideal size slate for a sized XS-XL run (the gear's planner table for an
    explicit planner), then a flat seed.
    The slate is the default, so a flat seed (an old `roles.executor.preferred_seed`) cannot shadow it;
    a legacy run without a size still reads the flat seed. Qualification is independently enforced
    downstream at actual dispatch."""
    executor_policy = executor_policy or executor_slates.POLICY
    size = task_size or (run.get("risk") or {}).get("size_class")
    by_size = policy_cfg.get("preferred_seed_by_size") or {}
    if size in by_size:
        return by_size[size]
    if _uses_size_slate(policy_cfg, run, size, role, executor_policy):
        return executor_slates.ideal_seed(size, executor_policy, role=role)
    if role == "planner" and run.get("gear") in executor_policy["planner_preferred"]:
        # By run gear, not task size: an explicitly requested planner (#850 §4).
        return executor_slates.planner_seed(run["gear"], executor_policy)
    return policy_cfg.get("preferred_seed") or None


def protected_quota_remedy(run: dict, role: str, task_id: str | None = None) -> str:
    """What to do when routing `role` stopped on the protected quota reserve.
    Only a role with a user route override gets a command: the executor
    (dispatch --as), task code review (dispatch --review-as), and a task's
    visual review (approve visual). Plan and integration review have none.
    The reserve is pinned at `office start`, so a config edit does not apply."""
    reserve = office_config.quota_reserve_percent(run.get("policy") or {}, role)
    pinned = (f"the {role} quota reserve is pinned at {reserve:g}% for this run (set at office start), "
              "config edits do not apply to it")
    route = "<harness>/<model>[@effort]"
    if role == "executor" and task_id:
        fix = f'office dispatch {task_id} --as {route} --quote "<user\'s words>"'
    elif role == "code_reviewer" and task_id:
        fix = f"office dispatch {task_id} --review-as {route}"
    elif role == "visual_reviewer" and task_id:
        fix = (f"a user may record a visual review they ran: office approve visual {task_id} --by {route} "
               "--report <review file> --quote \"<user's words>\"")
    else:
        return f"wait for quota, choose a cheaper strategy, or obtain explicit user authority; {pinned}"
    return f"fix: {fix}; {pinned}"


def _effective_task_descriptor(run: dict, task: dict | None) -> dict:
    """Route on a task's effective size, even for a partially migrated descriptor.

    Historical pinned-run descriptors remain untouched. Classification is
    side-effect-free for planning previews, reroutes and retries.
    """
    if not task:
        return {}
    d = task.get("descriptor") or {}
    if ((run.get("gates") or {}).get("gear_model_version") == "run-gear-1"
            and (not d.get("task_size") or not d.get("profile_version"))):
        return {**d, **task_sizing.classify({**task, "descriptor": d}, run_gear=run.get("gear"))}
    return d


def seeded_fallback_blockers(decision: dict) -> str:
    """Legacy compatibility hook: trust-only fallback blocks do not exist after #837.

    All current failures appear in the ordinary per-route `rejected` reasons.
    Never suggest a second trust approval ceremony.
    """
    return ""


def adaptive_inputs(con: sqlite3.Connection, config: dict, run: dict, role: str, candidates: list[dict], *,
                    task_id: str | None, dispatch_kind: str,
                    wave_load: dict | None = None, as_of: str | None = None, pending_explorations: int = 0) -> dict:
    """Learner evidence and reproducibility inputs for an executor/worker request (#300).

    Everything the adaptive scorer reads is computed here, so `routing.route`
    stays offline and a recorded request replays to the same decision."""
    from datetime import datetime, timezone
    from office import route_learning
    from office.util import sha256_obj
    s = config.get("routing") or {}
    adaptive_cfg = s.get("adaptive") or {}
    ceiling = None
    if route_policy.PROVENANCE_KEY in config:
        # A #494-era run: only a user-set ceiling is hard, and its source is disclosed. A run
        # pinned before provenance existed keeps its own ceiling (or the old default) untouched.
        ceiling = route_policy.budget_ceiling(config)
        adaptive_cfg = {**adaptive_cfg, "budget_ceiling_usd": ceiling["usd"]}
    task = state.get_task(con, run["id"], task_id) if task_id and run.get("id") else None
    desc = _effective_task_descriptor(run, task)
    task_size = desc.get("task_size") or (run.get("risk") or {}).get("size_class")
    context = {"role": role, "playbook": run.get("playbook"), "size_class": task_size,
               "gear": _slate_gear(run), "dispatch_kind": dispatch_kind,
               "task_size_rationale": desc.get("task_size_rationale"),
               "dispatch_profile": desc.get("profile"),
               "dispatch_profile_version": desc.get("profile_version")}
    if desc:
        context["task_descriptor"] = desc
    as_of = as_of or datetime.now(timezone.utc).isoformat()
    route_learning.ensure_schema(con)
    # Executor and worker dispatches are the same kind of work; they pool.
    outcomes = route_learning.derive_outcomes(con)
    evidence = route_learning.evidence_for(outcomes, candidates, context, as_of=as_of,
                                           config=adaptive_cfg.get("learning"))
    explored = con.execute("SELECT COUNT(*) FROM route_audit WHERE run_id=? AND role=? AND explored=1",
                           (run.get("id"), role)).fetchone()[0]
    return {
        **({"budget_ceiling": ceiling} if ceiling else {}),
        "context": context, "evidence": evidence, "adaptive_config": adaptive_cfg,
        "learned_eligibility": route_learning.current_eligibility(con, role),
        "exploration_history": route_learning.recent_exploration(con, role),
        "run_explorations": explored + pending_explorations, "wave_load": dict(wave_load or {}),
        # No plan_version: an amendment must not redraw the close call of a task it does not touch (#816).
        "routing_seed": sha256_obj({"run": run.get("id"), "task": task_id, "role": role, "kind": dispatch_kind}),
    }


def discovery_inputs(con: sqlite3.Connection, run: dict, role: str, candidates: list[dict], settings: dict,
                     task: dict | None = None) -> dict:
    """The recorded, replayable inputs the discovery allocation reads (#494): caps by
    read-only count, task risk, and which routes are known-working (proven or
    learned-eligible) or quarantined. `routing.route` stays offline."""
    from office import route_learning, route_probe, scoring
    scoring.ensure_trust_schema(con)
    learned = route_learning.current_eligibility(con, role)
    known, quarantined = [], []
    for c in candidates:
        cid = routing.candidate_id(c)
        # Known working is a factual available invocation, not an old trust grant.
        # Confirmed-unsupported and fresh failed probes stay outside this list.
        if c.get("route_status", "available") == "available":
            known.append(cid)
    risk = run.get("risk") or {}
    return {"settings": settings, "allocation": route_probe.allocation(con, run.get("id"), settings),
            "known_working": sorted(known), "quarantined": sorted(quarantined),
            "risk": {"size_class": risk.get("size_class"), "blast_radius": risk.get("blast_radius"),
                     "irreversible": bool(risk.get("irreversible")),
                     "task": {k: task_sizing.planner_declared((task or {}).get("descriptor")).get(k)
                              for k in ("task_size", "bounds", "domain")}}}


def frontend_gemini(run: dict, config: dict) -> bool:
    """`routing.frontend_gemini` from the live user and repo config, so switching it off also reaches open runs.
    When the live config cannot be read, the run's pinned value decides."""
    root = run.get("repo_root")
    try:
        config, _ = office_config.resolve(Path(root) if root else None)
    except Exception:  # noqa: BLE001 - an unreadable config is reported by the policy read, not here
        pass
    return (config.get("routing") or {}).get("frontend_gemini", True) is not False


def route_role(con: sqlite3.Connection, config: dict, run: dict, role: str, *,
               task_id: str | None = None, override: str | None = None,
               exclude: set[str] | None = None, probe: bool = True, exact: str | None = None,
               dispatch_kind: str = "fresh", wave_load: dict | None = None, pending_explorations: int = 0,
               quota_snapshot: dict[str, dict] | None = None,
               quota_event_seen: set[str] | None = None, discovery_input: dict | None = None,
               manual: bool = False, declared: str | None = None, observe: bool = False) -> dict:
    """Build the request and route. Returns the routing result plus request.
    `declared` is a user-declared route identity that passes unverified adapter trust.
    `discovery_input` is the dispatch preflight's recompute handle (#494); a manual
    `override` or a non-builder role never discovers. `manual` marks a recorded
    declared route being re-qualified: like `override` it is exempt from overkill
    rules, but it keeps the ordinary candidate set, floors and discovery inputs.
    `exact` keeps only the candidate with that route identity (harness@major/model@effort).
    Executor and worker requests carry the adaptive inputs (#300); `wave_load`
    counts routes already planned for other tasks of the same wave. `observe`
    reads the supplied evidence connection without emitting quota notices."""
    from office import onboarding

    try:
        executor_policy = executor_slates.load_policy()
    except executor_slates.ExecutorPolicyError as exc:
        raise state.Refused("executor-policy-invalid", str(exc),
                            next_step="repair the shipped executor policy/catalog and retry") from exc
    live = required_user_policies(run.get("repo_root"))
    policy_cfg = role_policy(config, role)
    # An explicit --route names its model, so it is not held to the family floor.
    floors = None if override else config.get("model_family_floors")
    settings = route_policy.discovery_settings(config)
    discovering = bool(settings["enabled"] and role in settings["roles"] and role in routing.ADAPTIVE_ROLES
                       and not override)
    task_for_route = state.get_task(con, run["id"], task_id) if task_id and run.get("id") else None
    descriptor_for_route = _effective_task_descriptor(run, task_for_route)
    sized_work = role in routing.ADAPTIVE_ROLES
    effective_task_size = (descriptor_for_route.get("task_size") if sized_work else None) or \
        (run.get("risk") or {}).get("size_class")
    frontend = None
    seed = None if override else _preferred_seed(policy_cfg, run, effective_task_size, role=role,
                                                   executor_policy=executor_policy)
    if seed and role == "executor" and _uses_size_slate(policy_cfg, run, effective_task_size, role, executor_policy):
        # #1852: a frontend-heavy M or L task has its own slate; S tries its agy gemini-* rung first. Same gates.
        scope = (task_for_route or {}).get("scope")
        if frontend_gemini(run, config):
            tree = executor_slates.frontend_tree(run)
            frontend = executor_slates.frontend_slate(effective_task_size, descriptor_for_route, scope, executor_policy, tree)
            seed = frontend or executor_slates.frontend_bias(seed, descriptor_for_route, scope, tree) or seed
    # A role allow, or an exact entry of the role's preferred list, makes a route dispatchable (#845).
    allow_policies = [route_policy.preferred_seed_policy(role, policy_cfg.get("preferred_seed") if seed else None),
                      *live]
    manual_models = frozenset(model for model in hydrogen_trials.GATED_MODELS
                              if manual and (model in (exact or "") or model in (override or "")))
    candidates, skipped = build_candidates(con, role, probe=probe, family_floors=floors,
                                           quota_snapshot=quota_snapshot,
                                           discovery=settings if discovering else None, user_policies=[],
                                           allow_policies=allow_policies, manual_models=manual_models,
                                           task_size=effective_task_size)
    for entry in seed or []:
        if not any(routing.preferred_rank(c, [entry]) is not None for c in candidates):
            wanted = f"{entry.get('harness') + '/' if entry.get('harness') else ''}{entry.get('model_id')}" \
                     f"{'@' + entry['effort'] if entry.get('effort') else ''}"
            skipped.append({"candidate": wanted, "reason": "preferred_seed entry matches no candidate"})
    if probe and not observe and os.environ.get("OFFICE_QUOTA_PROBE") != "off" and run.get("id"):
        # One notice per call, naming every harness whose quota could not be read. A probe the
        # operator switched off is a choice, not a failure, and says nothing.
        seen = quota_event_seen if quota_event_seen is not None else set()
        unknown: dict[str, str] = {}
        for c in candidates:
            quota = c.get("quota") or {}
            harness = c.get("adapter_id")
            if quota.get("status") in ("unknown", "unavailable") and quota.get("cause") and harness not in seen:
                unknown.setdefault(harness, quota["cause"])
        if unknown:
            seen.update(unknown)
            payload = ({"harness": next(iter(unknown)), "cause": next(iter(unknown.values()))} if len(unknown) == 1
                       else {"harnesses": unknown})
            state.emit(con, run, "quota-probe-unknown",
                       "Quota probe unknown for " + "; ".join(f"{h}: {why}" for h, why in unknown.items()),
                       task_id=task_id, payload=payload)
    from office import benchmarks
    snapshot = benchmarks.apply(run, candidates)
    if role == "executor" and not (frontend or override or exact or manual or declared):
        # A route named by hand or already chosen for this task keeps running; only a new automatic pick is held back.
        # So does one the user allowed or listed: their word outranks the shipped slate (#845).
        def users_own(c: dict) -> bool:
            rule = route_policy.effective_role_state(c, role, allow_policies, effective_task_size)
            return (rule["state"] == "allow" and rule["source"] not in ("shipped", "default")
                    or routing.preferred_rank(c, seed) is not None)

        held = [c for c in candidates if executor_slates.frontend_only(c, effective_task_size, executor_policy)
                and not users_own(c)]
        candidates = [c for c in candidates if c not in held]
        skipped.extend({"candidate": f"{c['harness']}/{c['model_id']}@{c['effort']}", "category": "frontend-only",
                        "reason": f"runs only on frontend-heavy {effective_task_size} tasks"} for c in held)
    considered, narrowed = candidates, None
    if exclude:
        # Entries: an exact triple, "model:<harness>/<model>" (every effort of a
        # model that misbehaved), or "harness:<name>" (a shared quota/auth wall).
        def excluded(c):
            return (routing.candidate_id(c) in exclude or f"harness:{c['harness']}" in exclude
                    or f"model:{c['harness']}/{c['invocation_model_id']}" in exclude)
        candidates = [c for c in candidates if not excluded(c)]
        narrowed = "excluded from this decision"
    if exact:
        narrowed = f"only the chosen route {exact} was checked again; its ranking is in the decision that chose it"
        candidates = [c for c in candidates if routing.candidate_id(c) == exact]
    if override:
        narrowed = f"only the named route {override} was checked"
        want = parse_route_override(override)
        candidates = [c for c in candidates
                      if (c["model_id"] == want["model_id"] or c["invocation_model_id"] == want["model_id"])
                      and (not want["harness"] or c["harness"] == want["harness"])
                      and (not want["effort"] or c["effort"] == want["effort"])]
    gear = (config.get("gear_presets") or {}).get(run.get("gear") or "", {})
    cost_policy = (config.get("cost_policy") or {}).get("default", "balanced")
    policy = {
        "required_capabilities": list(policy_cfg.get("required_capabilities") or []),
        "floor": policy_cfg.get("floor"),
        "quota_reserve_percent": office_config.quota_reserve_percent(config, role),
        "daily_dispatch_budget": dict((config.get("quota") or {}).get("daily_dispatch_budget") or {}),
        "balanced_money_band_percent": float((config.get("cost_policy") or {}).get(
            "balanced_money_band_percent", routing.DEFAULT_MONEY_BAND_PERCENT)),
        "cost_policy": cost_policy,
        "strict_seed": bool(policy_cfg.get("strict_seed")),
    }
    request = {
        "role": role,
        "playbook": run.get("playbook"),
        "policy": policy,
        "preferred_seed": seed,
        "cost_policy": cost_policy,
        "allow_free_models": onboarding.free_models_enabled(),
        "allow_advisory_undercut": bool(gear.get("allow_advisory_undercut", True)),
        "runs_db": str(paths.runs_db()),
        "run_id": run.get("id"),
        "family_id": run.get("family_id"),
        "task_id": task_id,
        "benchmark_snapshot": snapshot,
        "candidates": candidates,
        "require_classified_executor_size": ((run.get("gates") or {}).get("gear_model_version") == "run-gear-1"),
        "hydrogen_policy": {"routing": {"hydrogen_trials": (config.get("routing") or {}).get("hydrogen_trials") or {}}},
        "hydrogen_risk": run.get("risk") or {},
        "hydrogen_descriptor": descriptor_for_route,
        "hydrogen_independent_review": (run.get("gates") or {}).get("code_review") is True,
    }
    if (prefs := harness_preference.settings(config)) and harness_preference.applies_to(config, role):
        request["harness_preference"] = prefs
    if role == "executor" and not override:
        # Budget from the live config (a global runs.db cap); enabled and the user allow stay pinned.
        # Spend and the one-per-run limit are each model's own: the first model with canary left is preferred.
        budget = hydrogen_trials.live_budget(run)
        # Only a model whose route the user allowed (an available candidate) can take the preference: a model with
        # canary room and no allowed route must not hide the next model's.
        allowed = {model for c in candidates if (model := hydrogen_trials.gated_model(c))
                   and c.get("route_status", "available") == "available"}
        for model in hydrogen_trials.GATED_MODELS if budget else ():
            if model in allowed and hydrogen_trials.canary_active(
                    con, config, run, {"descriptor": descriptor_for_route}, budget, model):
                request["hydrogen_canary"] = {**hydrogen_trials.canary_progress(con, budget, model),
                                              **({"model": model} if model != hydrogen_trials.MODEL else {})}
                break
    if seed and _uses_size_slate(policy_cfg, run, effective_task_size, role, executor_policy):
        # A user's own flat or per-size seed keeps the ordinary advisory scoring.
        request["slate_anchor"] = True
    if manual and exact and manual_models:
        request["declared_route"] = exact
    if declared:
        request["declared_route"] = declared
    if exact:
        request["exact_route"] = exact
    if role in routing.ADAPTIVE_ROLES:
        request.update(adaptive_inputs(con, config, run, role, candidates, task_id=task_id,
                                       dispatch_kind=dispatch_kind,
                                       wave_load=wave_load, pending_explorations=pending_explorations))
    if discovering:
        request["discovery"] = discovery_inputs(
            con, run, role, candidates, settings,
            state.get_task(con, run["id"], task_id) if task_id and run.get("id") else None)
        if discovery_input:
            request["discovery_input"] = discovery_input
    policies = [pol for pol in live
                if pol["denied"] or pol["overkill"] or pol["ceilings"] or pol["role_rules"] or pol["strict_roles"]]
    if policies:
        request["user_policies"] = policies
        request["size_class"] = effective_task_size
        if (exact or override) and run.get("id"):
            from office import route_override
            granted = {}
            for c in candidates:
                if receipt := route_override.find_valid(run["id"], role, c, con=con,
                                                        size=state.task_size(task_for_route)):
                    # A planning/inspection call only checks the receipt is free for this task; a real
                    # routing call claims it atomically so a second task cannot reuse it.
                    free = (route_override.available_for(receipt, task_id, con=con) if observe else
                            route_override.record_use(receipt, f"{role} {routing.candidate_id(c)}", scope=task_id, con=con))
                    if free:
                        granted[routing.candidate_id(c)] = receipt["id"]
            if granted:
                request["policy_overrides"] = granted
        if any(role in pol["strict_roles"] for pol in policies):
            # Explicit user opt-in (#837): the seeded order is the whole order for this role.
            request["policy"]["strict_seed"] = True
            request["strict_seed_user_authorized"] = True
    if override or manual:
        request["manual_route"] = True
    with routing._using_executor_policy(executor_policy):
        result = routing.route(request, connection=con) if observe or con.in_transaction else routing.route(request)
    if role in routing.ADAPTIVE_ROLES and effective_task_size in executor_policy["floors"] and seed:
        ideal = executor_slates.route_summary(seed, candidates, result.get("rejected") or [],
                                              result.get("slate") or [], considered=considered,
                                              skipped=skipped, narrowed=narrowed)
        result["ideal_route_order"] = ideal
        if isinstance(result.get("selection_disclosure"), dict):
            result["selection_disclosure"]["ideal_route_order"] = ideal
        if isinstance(result.get("audit"), dict):
            result["audit"]["ideal_route_order"] = ideal
    result["benchmark_snapshot"] = snapshot
    result["skipped"] = skipped
    result["request"] = request
    return result


def learner_priors(con: sqlite3.Connection, config: dict) -> dict[str, dict[str, dict]]:
    """role -> evidence key -> {"prior_p"}: each installed route's benchmark prior,
    the base the learner's eligibility posterior starts from."""
    from office import adaptive, route_learning
    s = adaptive.settings(config)
    out = {}
    for role in route_learning.ADAPTIVE_ROLES:
        cands, _ = build_candidates(con, role, probe=False)
        out[role] = {route_learning.candidate_key(c): {"prior_p": adaptive.benchmark_prior(c, s)[0]} for c in cands}
    return out


def trust_report(con: sqlite3.Connection) -> tuple[list[str], list[str]]:
    """Historic derived trust evidence, kept for audits only after #837.

    These observations never admit or exclude a route; `office route policy`
    is the authoritative user policy inspection command.
    """
    from office import routing, scoring
    scoring.ensure_trust_schema(con)
    summary, detail = [], []
    for role in sorted(routing.MUTABLE_TRUST_ROLES):
        cands, _ = build_candidates(con, role, probe=False)
        if not cands:
            summary.append(f"trust {role}: no candidate routes")
            continue
        counts: dict[str, int] = {}
        for c in cands:
            triple = routing.candidate_id(c)
            _, state = scoring.evaluate_trust_state(con, triple)
            counts[state] = counts.get(state, 0) + 1
            line = f"legacy trust evidence (audit only) {role} {triple}: {state}"
            if KIND_FOR_ROLE.get(role) == "vision" and "vision" not in c["capabilities"]:
                line += f" | {vision_note(con, c)}"
            detail.append(line)
        tally = ", ".join(f"{n} {state}" for state, n in sorted(counts.items()))
        summary.append(f"legacy trust audit {role}: {len(cands)} routes ({tally}) | current policy: office route policy --effective --role {role}")
    return summary, detail


def canonical_trust_routes() -> list[str]:
    """All canonical route triples `harness@major/model_id@effort` across active catalog rows."""
    from office import scoring
    sources = adapters.load_sources()
    all_adapters = {aid: entry[0] for aid, entry in sources.items()}
    triples: set[str] = set()
    for row in catalog_rows():
        harness = row.get("invocation_harness")
        adapter = all_adapters.get(harness)
        if not adapter:
            continue
        version = adapters.route_version(harness, adapter, sources)
        cand = {
            "harness": harness,
            "harness_version": version,
            "model_id": row.get("model_id"),
            "effort": row.get("effort"),
        }
        triples.add(routing.candidate_id(cand))
    return sorted(triples)


def resolve_trust_targets(spec: str, con: sqlite3.Connection | None = None,
                          run: dict | None = None) -> tuple[list[str], list[str], str]:
    """Resolve a user-provided route `harness/model@effort` (alias or concrete, with or without
    @version) through the catalog expansion into canonical routing triples and any remaining gate notices.
    """
    import difflib
    from office import scoring
    clean_spec = (spec or "").strip()
    m = re.match(r"^(?P<harness>[^@/]+)(?:@(?P<version>[^/]*))?/(?P<model>[^@/]+)@(?P<effort>[^@/]+)$", clean_spec)
    canonical = canonical_trust_routes()
    if not m:
        nearest = difflib.get_close_matches(clean_spec, canonical, n=3, cutoff=0.3)
        msg = (f"unknown route {clean_spec!r}; nearest canonical routes: {', '.join(nearest)}"
               if nearest else f"unknown route {clean_spec!r}; see available routes with office inspect trust")
        raise state.Refused("unknown-route", msg, next_step="office inspect trust")

    harness = m.group("harness")
    spec_version = m.group("version")
    model = m.group("model")
    effort = m.group("effort")

    sources = adapters.load_sources()
    all_adapters = {aid: entry[0] for aid, entry in sources.items()}
    adapter = all_adapters.get(harness)
    if not adapter:
        nearest = difflib.get_close_matches(clean_spec, canonical, n=3, cutoff=0.3)
        msg = (f"unknown route {clean_spec!r}; nearest canonical routes: {', '.join(nearest)}"
               if nearest else f"unknown route {clean_spec!r}; see available routes with office inspect trust")
        raise state.Refused("unknown-route", msg, next_step="office inspect trust")

    harness_ver = adapters.route_version(harness, adapter, sources)
    installed_major = scoring.harness_major(harness_ver)
    if spec_version is not None and scoring.harness_major(spec_version) != installed_major:
        nearest = difflib.get_close_matches(clean_spec, canonical, n=3, cutoff=0.3)
        msg = (f"unknown route {clean_spec!r}; nearest canonical routes: {', '.join(nearest)}"
               if nearest else f"unknown route {clean_spec!r}; see available routes with office inspect trust")
        raise state.Refused("unknown-route", msg, next_step="office inspect trust")

    rows = catalog_rows()
    matching = [
        r for r in rows
        if r.get("invocation_harness") == harness
        and r.get("effort") == effort
        and (r.get("model_id") == model or r.get("invocation_model_id") == model)
    ]
    matching.sort(key=lambda r: r.get("model_id") != model)
    if not matching:
        nearest = difflib.get_close_matches(clean_spec, canonical, n=3, cutoff=0.3)
        msg = (f"unknown route {clean_spec!r}; nearest canonical routes: {', '.join(nearest)}"
               if nearest else f"unknown route {clean_spec!r}; see available routes with office inspect trust")
        raise state.Refused("unknown-route", msg, next_step="office inspect trust")

    primary_row = matching[0]
    triples: list[str] = []

    if primary_row.get("alias_resolved_to"):
        alias_cand = {
            "harness": harness,
            "harness_version": harness_ver,
            "model_id": primary_row["model_id"],
            "effort": effort,
        }
        alias_triple = routing.candidate_id(alias_cand)
        triples.append(alias_triple)
        target_model = primary_row["alias_resolved_to"]
        concrete_rows = [
            r for r in rows
            if r.get("invocation_harness") == harness
            and r.get("effort") == effort
            and r.get("model_id") == target_model
            and not r.get("alias_family")
        ]
        if concrete_rows:
            conc_cand = {
                "harness": harness,
                "harness_version": harness_ver,
                "model_id": target_model,
                "effort": effort,
            }
            conc_triple = routing.candidate_id(conc_cand)
            if conc_triple not in triples:
                triples.append(conc_triple)
    else:
        conc_cand = {
            "harness": harness,
            "harness_version": harness_ver,
            "model_id": primary_row["model_id"],
            "effort": effort,
        }
        triples.append(routing.candidate_id(conc_cand))

    # Evaluate remaining gates on the route
    gate_lines: list[str] = []
    remedy: str | None = None

    if primary_row.get("dispatchable") is False:
        discovery_eligible = bool(primary_row.get("discovery") == "eligible" and primary_row.get("invocation_model_id"))
        if not discovery_eligible:
            gate_lines.append("remaining gate: not dispatchable (remedy: route is non-dispatchable in catalog; select an available route)")
            remedy = remedy or "route is not dispatchable; select an available route"
        else:
            # Check discovery configuration
            repo = paths.repo_identity()
            repo_root = Path(run["repo_root"]) if (run and run.get("repo_root")) else (repo[0] if repo else None)
            from office.config import resolve
            config_error = None
            live_cfg = None
            try:
                live_cfg, _ = resolve(repo_root)
            except Exception as exc:
                config_error = str(exc)

            if config_error:
                gate_lines.append(f"remaining gate: config unreadable (remedy: repair the unreadable config: {config_error})")
                remedy = remedy or f"repair the unreadable config: {config_error}"
            else:
                is_existing_run = bool(run and (run.get("id") or run.get("policy")))
                if is_existing_run:
                    pinned_policy = run.get("policy")
                    if pinned_policy is None and con is not None and run.get("id"):
                        try:
                            loaded = state.get_run(con, run["id"])
                            if loaded:
                                pinned_policy = loaded.get("policy")
                        except Exception:
                            pass
                    run_disc = route_policy.discovery_settings(pinned_policy or {})
                    if not run_disc.get("enabled"):
                        gate_lines.append("remaining gate: discovery off or blocked (remedy: enable discovery at the applicable config tier and then authorize office config --run <id> --apply-routing --quote \"<words>\" for this run)")
                        remedy = remedy or "enable discovery at the applicable config tier and then authorize office config --run <id> --apply-routing --quote \"<words>\" for this run"
                else:
                    disc_settings = route_policy.discovery_settings(live_cfg or {})
                    if not disc_settings.get("enabled"):
                        gate_lines.append("remaining gate: discovery off or blocked (remedy: office config routing.discovery.enabled true)")
                        remedy = remedy or "office config routing.discovery.enabled true"

            # Check exact conformance probe status
            disc_settings = route_policy.discovery_settings(
                (run.get("policy") if (run and run.get("policy")) else live_cfg) or {}
            )
            probe_passed = False
            if con is not None:
                try:
                    from office import route_probe
                    probe_cand = {
                        "harness": harness,
                        "harness_version": harness_ver,
                        "model_id": primary_row.get("model_id"),
                        "invocation_model_id": primary_row.get("invocation_model_id") or primary_row.get("model_id"),
                        "effort": effort,
                        "adapter_id": adapter.get("id"),
                    }
                    status = route_probe.status(con, probe_cand, adapter=adapter,
                                                ttl_days=disc_settings.get("probe_ttl_days", 7),
                                                timeout_s=disc_settings.get("probe_timeout_s", 120))
                    if status and status.get("result") == "pass":
                        probe_passed = True
                except Exception:
                    probe_passed = False
            if not probe_passed:
                probe_spec = f"{harness}/{primary_row.get('model_id')}@{effort}"
                gate_lines.append(f"remaining gate: conformance probe required (remedy: office doctor --probe-route {probe_spec})")
                remedy = remedy or f"office doctor --probe-route {probe_spec}"

    next_action = remedy if gate_lines else "retry the dispatch that needed it"
    return triples, gate_lines, next_action
