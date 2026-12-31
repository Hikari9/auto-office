"""Pure route discovery and user policy contracts (#494).

Invocation conformance is independent of quality evidence and adapter trust.
Callers supply fresh, exact fingerprint probe records; this module never
infers a pass for a sibling route and never grants trust.
"""
from __future__ import annotations

from copy import deepcopy
import json
import math
import os
import re
import shutil
import time

from office.util import dumps, new_run_id, now_iso, sha256_obj
from office import hermes_access, model_lineages

POLICY_VERSION = "route-discovery-3"
# A route that fails at runtime is demoted for this long, never permanently (#845).
ROUTE_FAILURE_TTL_MINUTES = 30
PROVENANCE_KEY = "_provenance"
DIGEST_KEY = "_route_policy_digest"
CEILING_KEY = "routing.adaptive.budget_ceiling_usd"
ROUTE_STATUSES = ("available", "discovered-unconfirmed", "probe-pending", "probe-passed",
                  "temporarily-unavailable", "confirmed-unsupported")
DISCOVERY_DEFAULTS = {
    "enabled": False, "roles": ["executor", "worker"],
    "max_probes_per_run": 2, "max_trials_per_run": 1,
    "max_trial_percent_rolling_20": 15,
    "trial_size_classes": ["S", "M"], "trial_blast_radius": ["local", "repo"],
    "require_known_fallback": True, "probe_ttl_days": 7, "probe_timeout_s": 120,
    # Off here so a run pinned before this key existed never gains it; the shipped config turns it on for new runs.
    "trial_bounded_production_tasks": False,
}
_ROUTE = re.compile(r"(?:(?P<harness>[A-Za-z0-9_.-]+)/)?(?P<model>[A-Za-z0-9_.-]+)(?:@(?P<effort>[a-z]+))?\Z")
_HARNESSES = re.compile(r"harness:([A-Za-z0-9_.-]+)\Z")
# A family rule follows the newest released generation of a series alias in catalog/lineages.yaml. It is stored as
# written, in the exact-route shape, so a runtime that does not know it (3.61) accepts it and matches no model with it.
_FAMILY = re.compile(r"(?P<harness>[A-Za-z0-9_.-]+)/(?P<alias>[A-Za-z0-9_.-]+)-latest@(?P<effort>[a-z]+)\Z")
REVIEWER_ROLES = ("plan_reviewer", "code_reviewer", "integration_reviewer", "visual_reviewer")
OPUS_REVIEW_EFFORTS = ("low", "medium")
# Key of a role floor: {lineage, effort} entries whose newest served generation passes min_benchmark_index.
FLOOR_PASS_KEY = "newest_generation_passes"
EVENT_KINDS = ("probe-reserved", "probe-result", "probe-cache-hit", "probe-refused", "probe-expired",
               "probe-abandoned", "dispatch-linked", "trial-reserved", "trial-launched", "trial-launch-failed",
               "trial-fell-back", "trial-submitted", "trial-accepted", "trial-rejected", "trial-abandoned")
EVENT_ORIGINS = ("preflight", "manual", "dispatch", "recovery", "job")
_EVENT_FIELDS = ("run_id", "plan_version", "task_id", "dispatch_id", "role", "fingerprint_json",
                 "candidate_route", "primary_route", "fallback_route", "probe_freshness", "source_attempt_id",
                 "allocation_json", "outcome", "reason_class", "detail")


PROVIDER_UNREACHABLE = "provider-unreachable"
_PROVIDER_TTL_S = 30.0
_reachable_cache: tuple[float, frozenset[str]] | None = None
_hermes_cache: tuple[float, str, bool] | None = None


def reachable_hermes_providers() -> frozenset[str]:
    """Providers `hermes auth list` shows with a usable credential, read at most once per TTL (policy views ask per row)."""
    global _reachable_cache
    now = time.monotonic()
    if _reachable_cache is None or now - _reachable_cache[0] > _PROVIDER_TTL_S:
        _reachable_cache = (now, frozenset(hermes_access.reachable_providers()))
    return _reachable_cache[1]


def _hermes_installed() -> bool:
    """`hermes` is on PATH, looked up at most once per TTL and PATH: policy views ask per row, and on Windows each miss
    tries every PATHEXT suffix in every PATH directory (about 4 s for the Settings view's 295 rows)."""
    global _hermes_cache
    now, path = time.monotonic(), os.environ.get("PATH", "")
    if _hermes_cache is None or _hermes_cache[1] != path or now - _hermes_cache[0] > _PROVIDER_TTL_S:
        _hermes_cache = (now, path, bool(shutil.which("hermes")))
    return _hermes_cache[2]


def reset_provider_cache() -> None:
    global _reachable_cache, _hermes_cache
    _reachable_cache = _hermes_cache = None


def provider_unreachable(cand: dict) -> str | None:
    """Why a Hermes route cannot run here: its pinned provider has no usable credential. None otherwise.

    A bare model id pins no provider, and an absent Hermes is the not-installed case, so neither is blocked here.
    """
    if cand.get("harness", cand.get("invocation_harness")) != "hermes" or not _hermes_installed():
        return None
    provider, _ = hermes_access.expected_route(cand.get("invocation_model_id") or "")
    if provider and provider not in reachable_hermes_providers():
        return f"{PROVIDER_UNREACHABLE}: hermes auth list shows no usable {provider} credential"
    return None


def row_status(row: dict, probe: dict | None = None) -> dict:
    eligible = (row.get("dispatchable") is False and row.get("discovery") == "eligible"
                and bool(row.get("invocation_model_id")))
    reason = row.get("discovery_reason") or row.get("invocation_source") or "catalog invocation unconfirmed"
    if row.get("dispatchable") is not False:
        status, reason = "available", "catalog invocation available"
    elif not eligible:
        status = "discovered-unconfirmed"
    else:
        status = "discovered-unconfirmed"
        if probe:
            result, category = probe.get("result"), probe.get("reason_class")
            if result == "pending":
                status = "probe-pending"
            elif result == "pass":
                status = "probe-passed"
            elif result == "fail":
                status = ("confirmed-unsupported" if category in
                          ("unsupported-model-effort", "conformance-failed") else "temporarily-unavailable")
            if result in ("pending", "pass", "fail"):
                reason = ": ".join(str(v) for v in (result, category, probe.get("detail")) if v)
    return {"status": status, "reason": reason, "discovery_eligible": eligible}


def is_free_model(row: dict) -> bool:
    """Whether the catalog explicitly marks this route as a free model."""
    return row.get("free_model") is True


def is_explicit_free_slug(harness: str | None, *slugs: str | None) -> bool:
    """Whether an opencode slug names itself free (the `-free` suffix convention)."""
    return harness == "opencode" and any(isinstance(s, str) and s.strip().lower().endswith("-free") for s in slugs)


def alias_status(alias_row: dict, target_row: dict) -> dict:
    """Inherit the exact target's status, including its probe refinement."""
    inherited = row_status(target_row)
    if inherited["discovery_eligible"] and target_row.get("route_status") in ROUTE_STATUSES[1:]:
        inherited["status"] = target_row["route_status"]
        inherited["reason"] = target_row.get("status_reason") or inherited["reason"]
    target = target_row.get("model_id") or target_row.get("invocation_model_id")
    return {**inherited, "reason": f"alias {alias_row.get('model_id')} target {target}: {inherited['reason']}"}


def discovery_settings(config: dict) -> dict:
    settings = deepcopy(DISCOVERY_DEFAULTS)
    settings.update(deepcopy((config.get("routing") or {}).get("discovery") or {}))
    if PROVENANCE_KEY not in config:
        # A pinned pre-#494 policy must never opt in via changed defaults.
        settings["enabled"] = False
    return settings


def trial_risk_blocked(settings: dict, risk: dict, task: dict | None = None) -> bool:
    """Whether the run/task risk bars a discovery trial. One definition for routing and the dispatch recheck.

    The run-level gate is unchanged: an S/M run with a local/repo blast radius, nothing irreversible. A
    `production` run (never `production-data`, never irreversible) may still trial a builder on one task
    that is itself declared small and bounded: `task_size` S/M, `bounds: bounded`, and not infrastructure.
    Executor tasks run in an isolated worktree and never deploy or write production, review and landing
    floors are untouched, and the known-working fallback stays required (`no-fallback`)."""
    if risk.get("irreversible"):
        return True
    if risk.get("size_class") in settings["trial_size_classes"] and risk.get("blast_radius") in settings["trial_blast_radius"]:
        return False
    if not settings.get("trial_bounded_production_tasks") or risk.get("blast_radius") != "production":
        return True
    task = task or {}
    return not (task.get("task_size") in settings["trial_size_classes"] and task.get("bounds") == "bounded"
                and task.get("domain") != "infrastructure")


def validate_discovery(config: dict) -> list[str]:
    raw = (config.get("routing") or {}).get("discovery", {})
    if not isinstance(raw, dict):
        return ["routing.discovery must be a mapping"]
    settings = {**DISCOVERY_DEFAULTS, **raw}
    problems = []
    for key in ("enabled", "require_known_fallback", "trial_bounded_production_tasks"):
        if type(settings[key]) is not bool:
            problems.append(f"routing.discovery.{key} must be a boolean")
    for key, allowed in (("roles", {"executor", "worker"}), ("trial_size_classes", {"S", "M"}),
                         ("trial_blast_radius", {"local", "repo"})):
        value = settings[key]
        if not isinstance(value, list) or any(not isinstance(v, str) or v not in allowed for v in value):
            problems.append(f"routing.discovery.{key} must be a list containing only {', '.join(sorted(allowed))}")
    for key, low, high in (("max_probes_per_run", 0, 20), ("max_trials_per_run", 0, 20),
                           ("probe_ttl_days", 1, 365), ("probe_timeout_s", 1, 900)):
        value = settings[key]
        if type(value) is not int or not low <= value <= high:
            problems.append(f"routing.discovery.{key} must be an integer between {low} and {high}")
    value = settings["max_trial_percent_rolling_20"]
    if type(value) not in (int, float) or not 0 <= value <= 100 or not math.isfinite(value):
        problems.append("routing.discovery.max_trial_percent_rolling_20 must be between 0 and 100")
    return problems


def validate_ceiling(config: dict) -> list[str]:
    value = ((config.get("routing") or {}).get("adaptive") or {}).get("budget_ceiling_usd")
    if value is None:
        return []
    try:
        valid = type(value) in (int, float) and value > 0 and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        return [f"{CEILING_KEY} must be a finite positive number or null"]
    return []


def user_policy(config: dict) -> dict:
    raw = (config.get("routing") or {}).get("user_policy") or {}
    provenance = config.get(PROVENANCE_KEY) or {}
    return {"denied": deepcopy(raw.get("denied_models") or []),
            "role_rules": deepcopy(raw.get("role_rules") or []),
            "strict_roles": list(raw.get("strict_allow_roles") or []),
            "ceilings": deepcopy(raw.get("version_ceilings") or {}),
            "ceiling_sources": {lineage: provenance.get(f"routing.user_policy.version_ceilings.{lineage}")
                                for lineage in (raw.get("version_ceilings") or {})},
            "overkill": deepcopy(raw.get("overkill_rules") or []),
            "sources": {key: provenance.get(f"routing.user_policy.{key}")
                        for key in ("denied_models", "version_ceilings", "overkill_rules", "role_rules",
                                    "strict_allow_roles")}}


def _valid_spec(spec) -> bool:
    return isinstance(spec, str) and bool(_ROUTE.fullmatch(spec) or _HARNESSES.fullmatch(spec))


def validate_user_policy(config: dict) -> list[str]:
    raw = (config.get("routing") or {}).get("user_policy", {})
    if not isinstance(raw, dict):
        return ["routing.user_policy must be a mapping"]
    problems = []
    denied = raw.get("denied_models", [])
    if not isinstance(denied, list) or any(not _valid_spec(spec) for spec in denied):
        problems.append("routing.user_policy.denied_models must be a list of model, harness/model[@effort], or harness:<name>")
    ceilings = raw.get("version_ceilings", {})
    if not isinstance(ceilings, dict):
        problems.append("routing.user_policy.version_ceilings must be a mapping of provider/lineage to numeric version")
    else:
        for lineage, ceiling in ceilings.items():
            if not isinstance(lineage, str) or not model_lineages.LINEAGE_KEY_RE.fullmatch(lineage):
                problems.append(f"routing.user_policy.version_ceilings: invalid lineage {lineage!r}")
                continue
            try:
                model_lineages.version_parts(ceiling)
            except model_lineages.LineageError:
                problems.append(f"routing.user_policy.version_ceilings.{lineage} must be a quoted numeric generation")
    overkill = raw.get("overkill_rules", [])
    if not isinstance(overkill, list):
        return problems + ["routing.user_policy.overkill_rules must be a list"]
    for rule in overkill:
        if not isinstance(rule, dict) or not _valid_spec(rule.get("route")):
            problems.append("routing.user_policy.overkill_rules entries need a valid route")
            continue
        for key in ("roles", "size_classes"):
            if key in rule and (not isinstance(rule[key], list) or
                                any(not isinstance(v, str) or not v for v in rule[key])):
                problems.append(f"routing.user_policy.overkill_rules.{key} must be a list of nonempty strings")
    strict = raw.get("strict_allow_roles", [])
    if not isinstance(strict, list) or any(r not in POLICY_ROLES for r in strict):
        problems.append("routing.user_policy.strict_allow_roles must be a list of known roles")
    rules = raw.get("role_rules", [])
    if not isinstance(rules, list):
        return problems + ["routing.user_policy.role_rules must be a list"]
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) - {"role", "route", "state", "wildcard", "sizes"}:
            problems.append("routing.user_policy.role_rules entries must contain only role, route, state, wildcard, sizes")
            continue
        role, spec, state = rule.get("role"), rule.get("route"), rule.get("state")
        if role not in POLICY_ROLES and not (role == "*" and rule.get("wildcard") is True):
            problems.append(f"routing.user_policy.role_rules invalid role: {role!r}")
        if state not in ROLE_STATES:
            problems.append(f"routing.user_policy.role_rules invalid state: {state!r}")
        if not _valid_spec(spec) and not _canonical_spec(spec):
            problems.append(f"routing.user_policy.role_rules invalid route: {spec!r}")
        elif not _is_exact_spec(spec) and rule.get("wildcard") is not True:
            problems.append(f"routing.user_policy.role_rules broad route {spec!r} requires wildcard: true")
        elif family_spec(spec) and (why := family_refusal(role, spec, state)):
            problems.append(f"routing.user_policy.role_rules family rule {spec} for {role} ({state}): {why}")
        if "wildcard" in rule and type(rule["wildcard"]) is not bool:
            problems.append("routing.user_policy.role_rules wildcard must be a boolean")
        sizes = rule.get("sizes")
        if sizes is not None and (not isinstance(sizes, list) or not sizes or any(v not in SIZES for v in sizes)):
            problems.append(f"routing.user_policy.role_rules sizes must be a nonempty list of {', '.join(SIZES)}")
            sizes = None
        key = (role, spec, tuple(sorted(sizes)) if sizes else None)
        if key in seen:
            problems.append(f"routing.user_policy.role_rules duplicate rule: {role}/{spec}")
        seen.add(key)
    return problems


ROLE_STATES = ("allow", "neutral", "deny")
POLICY_ROLES = frozenset(("executor", "worker", "planner", "plan_reviewer", "code_reviewer",
                          "browser_verifier", "visual_reviewer", "closeout_verifier", "integration_reviewer"))
_CANONICAL = re.compile(r"(?P<harness>[A-Za-z0-9_.-]+)@(?P<major>[0-9]+)/(?P<model>[A-Za-z0-9_.-]+)@(?P<effort>[a-z]+)\Z")
ROLE_POLICY_FILE = ("catalog", "role-policy.yaml")
SIZES = ("XS", "S", "M", "L", "XL")
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")


def _expand_role_policy(data: dict, root=None) -> tuple[dict, ...]:
    """Flatten the compact catalog/role-policy.yaml into one rule per role, route, state and size scope.

    A key naming a lineage (`harness/provider/series`) allows the newest generation that harness serves and denies
    every generation, so registering a successor moves the preference and frees no predecessor.
    """
    rules = []
    shipped = None
    for role, routes in data.items():
        if role == "version":
            continue
        for key, states in routes.items():
            harnesses, model = key.split("/", 1)
            lineage = model if model_lineages.is_lineage_ref(model) else None
            if lineage and shipped is None:
                shipped = model_lineages.shipped(root)
            for harness in harnesses.split("|"):
                for state in ("allow", "deny"):
                    for effort, sizes in (states.get(state) or {}).items():
                        for e in (EFFORTS if effort == "*" else (effort,)):
                            if not lineage:
                                models = (model,)
                            elif state == "deny":
                                models = model_lineages.generations(lineage, shipped[1])
                            else:
                                newest = model_lineages.newest_served(lineage, harness.split("@")[0], *shipped, effort=e)
                                models = (newest,) if newest else ()
                            for name in models:
                                rule = {"role": role, "route": f"{harness}/{name}@{e}", "state": state}
                                if sizes != "all":
                                    rule["sizes"] = list(sizes)
                                rules.append(rule)
    return tuple(rules)


def _load_seed_role_rules(root=None) -> tuple[dict, ...]:
    from pathlib import Path
    import yaml
    from office import paths
    base = Path(root) if root is not None else paths.resources_root()
    return _expand_role_policy(yaml.safe_load(base.joinpath(*ROLE_POLICY_FILE).read_text(encoding="utf-8")), root)


# Only these reviewed default *preferences* ship. Legacy trust history does not grant admission.
SEED_ROLE_RULES = _load_seed_role_rules()


def _canonical_spec(spec) -> bool:
    return isinstance(spec, str) and bool(_CANONICAL.fullmatch(spec))


def _is_exact_spec(spec) -> bool:
    # Intentionally require both harness and effort for an unambiguous non-wildcard rule.
    if _canonical_spec(spec):
        return True
    match = _ROUTE.fullmatch(spec) if isinstance(spec, str) else None
    return bool(match and match["harness"] and match["effort"])


def _rule_matches(cand: dict, spec: str, *, state: str | None = None) -> bool:
    if not isinstance(spec, str):
        return False
    if match := _CANONICAL.fullmatch(spec):
        from office import scoring
        major = scoring.harness_major(cand.get("harness_version"))
        # A deny must not fail open because the installed major cannot be read.
        major_ok = major == match["major"] or (state == "deny" and not major.isdigit())
        return (cand.get("harness") == match["harness"] and major_ok and
                match["model"] in {cand.get("model_id"), cand.get("invocation_model_id"),
                                   cand.get("alias_resolved_to")} and
                cand.get("effort") == match["effort"])
    return _matches(cand, spec)


def _in_scope(rule: dict, size: str | None) -> bool:
    """A rule with `sizes` applies only to a known task size in that list; an unsized rule always applies."""
    return "sizes" not in rule or size in rule["sizes"]


# Qualification must be set in a separately reviewed, effort-specific planner
# activation change, after real Claude Code identity/tool/quota receipts. A role
# allow cannot promote this still-unqualified catalog registration (#1133).
FABLE_PLANNER_QUALIFIED_EFFORTS: frozenset[str] = frozenset()


def is_fable(cand: dict) -> bool:
    return "claude-fable-5-2" in {
        cand.get("model_id"), cand.get("invocation_model_id"),
        cand.get("alias_resolved_to"),
    } or cand.get("lineage_key") == "anthropic/claude-fable"


def fable_role_block(cand: dict, role: str) -> str | None:
    if not is_fable(cand):
        return None
    if role != "planner":
        return "Claude Fable 5.2 is planner-only; executor, worker and reviewer roles are prohibited"
    if cand.get("effort") not in FABLE_PLANNER_QUALIFIED_EFFORTS:
        return "Claude Fable 5.2 planner effort is not locally qualified or authorized"
    return None


def is_helium(cand: dict) -> bool:
    """Recognize canonical, aliased, provider-qualified and explicit Antigravity invocation names."""
    return cand.get("lineage_key") == "google/gemini-helium" or any(
        str(cand.get(field) or "").lower().split(":")[-1].split("/")[-1] in {
            "gemini-helium", "gemini-helium-low", "gemini-helium-medium",
            "gemini-helium-high", "gemini-helium-xhigh", "gemini-helium-minimal",
        } for field in ("model_id", "invocation_model_id", "alias_resolved_to"))


HELIUM_PROBE_ONLY = ("Gemini Helium is probe-only outside its admitted slots: it executes XS-L tasks at low, medium or "
                     "high behind the Hydrogen executor gate, and reviews code and plans at high and visuals at low "
                     "only under the user's exact allow and a fresh exact probe; it is held for integration review, "
                     "workers, planners, every other role, XL tasks and xhigh")
HELIUM_EXECUTOR_EFFORTS = ("low", "medium", "high")


def hard_model_block(cand: dict, role: str, size: str | None = None) -> str | None:
    """A model's hard role boundary: no user allow, override receipt or --as lifts it.

    Helium executes XS-L tasks at low, medium or high behind the Hydrogen executor gate, and reviews code and plans
    at high and visuals at low behind the same exact-allow and fresh-probe gate as Hydrogen. Whether it runs a given
    task or review is hydrogen_trials' decision."""
    if is_helium(cand):
        if role == "executor" and size != "XL" and cand.get("effort") in HELIUM_EXECUTOR_EFFORTS:
            return None
        from office import hydrogen_trials
        if (role in hydrogen_trials.REVIEW_ROLES
                and (cand.get("harness") or cand.get("invocation_harness")) == "agy"
                and cand.get("effort") == hydrogen_trials.REVIEW_EFFORTS[role]):
            return None
        return HELIUM_PROBE_ONLY
    return fable_role_block(cand, role)


def family_spec(spec) -> tuple[str, str, str] | None:
    """(harness, lineage, effort) of a family rule `<harness>/<alias>-latest@<effort>`, else None."""
    match = _FAMILY.fullmatch(spec) if isinstance(spec, str) else None
    lineage = model_lineages.alias_lineages().get(match["alias"]) if match else None
    return (match["harness"], lineage, match["effort"]) if lineage else None


def family_refusal(role: str, spec: str, state: str) -> str | None:
    """Why a family rule is not accepted, or None. A refused one never grants a route."""
    _, lineage, effort = family_spec(spec)
    if state != "allow":
        return "a family rule can only allow; deny or neutral an exact route, or clear the family rule"
    if role not in REVIEWER_ROLES:
        return f"a family rule is only for the reviewer roles {', '.join(REVIEWER_ROLES)}, not {role}"
    if effort not in EFFORTS:
        return f"unknown effort {effort!r} (known: {', '.join(EFFORTS)})"
    if lineage == "anthropic/claude-opus" and effort not in OPUS_REVIEW_EFFORTS:
        return f"Opus reviews by family rule only at {' and '.join(OPUS_REVIEW_EFFORTS)}"
    return None


def newest_model(lineage: str, harness: str | None, effort: str | None) -> str | None:
    """The generation of `lineage` that a family rule or floor pass means now: the shipped catalog rows plus the
    routes the user's overlay adds.

    The overlay's disables are left out: disabling or denying the newest generation never hands an older one what
    follows the newest."""
    from office import shipped_catalog, user_catalog
    shipped = shipped_catalog.load()["models"]
    known = {(r.get("invocation_harness"), r.get("model_id"), r.get("effort")) for r in shipped}
    added = [r for r in user_catalog.load()["models"]
             if (r.get("invocation_harness"), r.get("model_id"), r.get("effort")) not in known]
    return model_lineages.newest_served(lineage, harness, [*shipped, *added], model_lineages.load(), effort=effort)


def _serves_newest(cand: dict, lineage: str, harness: str | None, effort: str) -> bool:
    if cand.get("effort") != effort or (cand.get("harness") or cand.get("invocation_harness")) != harness:
        return False
    models = {cand.get(k) for k in ("model_id", "invocation_model_id", "alias_resolved_to")} - {None}
    manifest = model_lineages.load()
    if not any((manifest.get(m) or {}).get("lineage_key") == lineage for m in models):
        return False  # a cheap refusal before the catalog is read
    newest = newest_model(lineage, harness, effort)
    return bool(newest) and newest in models


def newest_generation_pass(cand: dict, floor: dict | None) -> str | None:
    """`<lineage>@<effort>` when the floor's shipped pass names this route as the newest generation its harness
    serves and the route meets the rest of the floor, else None. A malformed or unknown entry grants nothing."""
    from office import scoring
    entries = (floor or {}).get(FLOOR_PASS_KEY)
    harness = cand.get("harness") or cand.get("invocation_harness")
    for entry in entries if isinstance(entries, list) else ():
        if isinstance(entry, dict) and isinstance(entry.get("lineage"), str) and _serves_newest(cand, entry.get("lineage"), harness, entry.get("effort")):
            rest = {**floor, "min_benchmark_index": None}  # the pass lifts the benchmark minimum only
            return f"{entry['lineage']}@{entry['effort']}" if scoring.evaluate_capability_floor(cand, rest)[0] else None
    return None


def _family_allow(cand: dict, role: str, policies: list[dict], size: str | None) -> dict | None:
    """The user's family allow that covers this route now, as an effective role state, or None.

    It means what an exact user allow of the version it resolves to means, except that it yields to every
    matching user deny (exact, wildcard, harness-wide, denied_models, version_ceilings) and to any exact user
    rule for the route. A preferred list is never a family rule."""
    if role not in REVIEWER_ROLES:
        return None
    users = [p for p in policies if (p.get("sources") or {}).get("role_rules") != "preferred_seed"]
    found = None
    for policy in reversed(users):
        for rule in policy.get("role_rules", ()):
            parts = rule.get("role") == role and _in_scope(rule, size) and family_spec(rule.get("route"))
            if (parts and not family_refusal(role, rule["route"], rule.get("state"))
                    and _serves_newest(cand, parts[1], parts[0], parts[2])):
                found = found or (policy, rule)
    if not found:
        return None
    for policy in users:
        if is_denied(cand, policy) or any(
                rule.get("role") in (role, "*") and _in_scope(rule, size)
                and _rule_matches(cand, rule["route"], state=rule.get("state"))
                and (rule.get("state") == "deny" or _is_exact_spec(rule["route"]))
                for rule in policy.get("role_rules", ())):
            return None  # the ordinary rules below decide
    policy, rule = found
    return {"state": "allow", "source": (policy.get("sources") or {}).get("role_rules") or "user",
            "rule": rule["route"], "role": role, **({"sizes": list(rule["sizes"])} if "sizes" in rule else {})}


def effective_role_state(cand: dict, role: str, policies: list[dict], size: str | None = None) -> dict:
    """Effective role policy; newest user rules > legacy denies > shipped rules > neutral.

    `size` is the task's XS-XL size (#850). Rules scoped to sizes do not apply when it is unknown.
    Policy evaluation is independent of technical availability, quotas and review safety.
    A list entry is exact unless its author deliberately set `wildcard: true`.
    """
    if block := hard_model_block(cand, role, size):
        return {"state": "deny", "source": "hard-model-role-boundary", "reason": block}
    if reason := provider_unreachable(cand):
        return {"state": "deny", "source": PROVIDER_UNREACHABLE, "reason": reason}
    if family := _family_allow(cand, role, policies, size):
        return family
    # A preferred_seed allow never lifts a deny, the same refusal dispatch gives (#899).
    seed_outranked = any(is_denied(cand, policy) for policy in policies)
    for policy in reversed(policies):
        if seed_outranked and (policy.get("sources") or {}).get("role_rules") == "preferred_seed":
            continue
        matching = [rule for rule in policy.get("role_rules", ())
                    if rule.get("role") in (role, "*") and _in_scope(rule, size)
                    and _rule_matches(cand, rule["route"], state=rule.get("state"))]
        if matching:
            # Specific role always beats a deliberate all-role wildcard, and a size-scoped rule beats an unsized one.
            matching.sort(key=lambda r: (r["role"] != role, "sizes" not in r, not _is_exact_spec(r["route"])))
            best = [r for r in matching if r["role"] == matching[0]["role"]
                    and ("sizes" in r) == ("sizes" in matching[0])
                    and _is_exact_spec(r["route"]) == _is_exact_spec(matching[0]["route"])]
            # Equivalent spellings of one route can disagree; fail closed, deterministically.
            rule = next((r for r in best if r["state"] == "deny"), None) or sorted(best, key=lambda r: r["state"])[0]
            source = (policy.get("sources") or {}).get("role_rules") or "user"
            return {"state": rule["state"], "source": source, "rule": rule["route"], "role": rule["role"],
                    **({"sizes": list(rule["sizes"])} if "sizes" in rule else {})}
    for policy in reversed(policies):
        if reason := is_denied(cand, policy):
            return {"state": "deny", "source": "legacy-user-deny", "reason": reason}
    shipped = [r for r in SEED_ROLE_RULES
               if r["role"] == role and _in_scope(r, size)
               and _rule_matches(cand, r["route"], state=r["state"])]
    if shipped:
        # A deny outranks an allow if the shipped data ever overlaps; a size-scoped rule outranks an unsized one.
        rule = sorted(shipped, key=lambda r: ("sizes" not in r, r["state"] != "deny"))[0]
        return {"state": rule["state"], "source": "shipped", "rule": rule["route"]}
    return {"state": "neutral", "source": "default", "reason": "no role-specific deny"}


def user_allows(cand: dict, role: str, policies: list[dict]) -> dict | None:
    """The effective rule when role policy allows this route (#845), else None.

    An allow is the whole admission test: it makes a route dispatchable without any proof, qualification or
    trust gate, and it outranks a catalog or overlay `dispatchable: false`. A runtime failure falls back.

    Candidates are built before any task size is known, so a route a user allowed for some sizes only (#850)
    is admitted here; the size-aware role check at routing time still denies it for the other sizes."""
    if not policies:
        return None
    covered = []
    first = None
    for size in (None, *SIZES):
        rule = effective_role_state(cand, role, policies, size)
        # Only the user's own allow lifts a catalog or overlay disable; a shipped allow is a preference.
        if rule["state"] == "allow" and rule["source"] not in ("shipped", "default"):
            if size is None:
                return {**rule, "sizes": None}  # an unsized allow covers every size
            first = first or rule
            covered.append(size)
    return {**first, "sizes": covered} if first else None


def preferred_seed_policy(role: str, entries) -> dict:
    """A policy holding one allow per exact entry (harness, model_id and effort) of a role's preferred list.

    A preferred list is a user choice of routes, so it makes them dispatchable (#845). It is placed
    before real policies so any explicit user rule outranks it, and it is never a deny or a floor bypass."""
    rules = [{"role": role, "route": f"{e['harness']}/{e['model_id']}@{e['effort']}", "state": "allow"}
             for e in entries or [] if isinstance(e, dict) and e.get("harness") and e.get("model_id") and e.get("effort")]
    return {"denied": [], "role_rules": rules, "strict_roles": [], "ceilings": {}, "ceiling_sources": {},
            "overkill": [], "sources": {"role_rules": "preferred_seed"}}


def allow_specs(role: str, policies: list[dict]) -> list[str]:
    """Every route a policy allows for this role by name (harness/model@effort), for catalog cross-checks (#845).

    A family rule names no catalog route, so it is not one of them."""
    out = []
    for policy in policies:
        for rule in policy.get("role_rules", ()):
            if (rule.get("state") == "allow" and rule.get("role") in (role, "*") and rule["route"] not in out
                    and not family_spec(rule["route"])):
                out.append(rule["route"])
    return out


def spec_parts(spec: str) -> tuple[str | None, str | None, str | None]:
    """(harness, model, effort) of a route spec in either spelling; model is None for a `harness:<name>` spec."""
    if match := _CANONICAL.fullmatch(spec):
        return match["harness"], match["model"], match["effort"]
    if match := _ROUTE.fullmatch(spec):
        return match["harness"], match["model"], match["effort"]
    return None, None, None


def _matches(cand: dict, spec: str) -> bool:
    harness = cand.get("harness") or cand.get("invocation_harness")
    if match := _HARNESSES.fullmatch(spec):
        return harness == match[1]
    match = _ROUTE.fullmatch(spec)
    if not match:
        return False
    models = {cand.get(key) for key in ("model_id", "invocation_model_id", "alias_resolved_to")}
    return (match["model"] in models and (match["harness"] is None or match["harness"] == harness)
            and (match["effort"] is None or match["effort"] == cand.get("effort")))


def _policy_reason(kind: str, spec: str, policy: dict, key: str) -> str:
    source = (policy.get("sources") or {}).get(key) or "run"
    return f"{kind} by {source} routing.user_policy.{key}: {spec}"


def is_denied(cand: dict, policy: dict) -> str | None:
    explicit = next((_policy_reason("denied", spec, policy, "denied_models")
                     for spec in policy.get("denied", []) if _matches(cand, spec)), None)
    if explicit:
        return explicit
    ceilings = policy.get("ceilings") or {}
    if not ceilings:
        return None
    # Prefer an audited, concrete route target over an alias's UI name.
    identity = model_lineages.identify(cand.get("model_id"), aliases=cand)
    # Denial uses authoritative catalog identity, never caller-provided claims.
    # User-created/unclassified routes cannot spoof their version to escape a
    # ceiling; they remain subject to the separate unverified/trust gates.
    lineage = (identity or {}).get("lineage_key")
    version = (identity or {}).get("generation_version")
    if lineage not in ceilings or not version:
        return None  # unknown identity is not a fabricated user denial
    if model_lineages.version_parts(version) <= model_lineages.version_parts(ceilings[lineage]):
        source = ((policy.get("ceiling_sources") or {}).get(lineage)
                  or (policy.get("sources") or {}).get("version_ceilings") or "run")
        return (f"denied by {source} routing.user_policy.version_ceilings: "
                f"{lineage} <= {ceilings[lineage]} (concrete generation {version})")
    return None


def is_overkill(cand: dict, role: str, size_class: str | None, policy: dict) -> str | None:
    for rule in policy.get("overkill", []):
        if (_matches(cand, rule["route"]) and ("roles" not in rule or role in rule["roles"])
                and ("size_classes" not in rule or size_class in rule["size_classes"])):
            return _policy_reason("overkill", rule["route"], policy, "overkill_rules")
    return None


def budget_ceiling(config: dict) -> dict:
    value = ((config.get("routing") or {}).get("adaptive") or {}).get("budget_ceiling_usd")
    provenance = config.get(PROVENANCE_KEY)
    source = provenance.get(CEILING_KEY) if provenance is not None else ("run" if value is not None else None)
    # Old pinned numbers remain hard; shipped discovery-era scales do not.
    return {"usd": float(value) if value is not None and source in ("run", "repo", "user") else None,
            "source": source}


def policy_digest(config: dict) -> str:
    return sha256_obj({"version": POLICY_VERSION, "discovery": discovery_settings(config),
                       "user_policy": user_policy(config), "seeded_role_rules": SEED_ROLE_RULES, "budget_ceiling": budget_ceiling(config)})


def new_attempt_id() -> str:
    return new_run_id()


def record_event(con, *, kind: str, attempt_id: str, origin: str, policy_digest: str,
                 probe_key: str, reason: str, **fields) -> str:
    """Append audit evidence inside the caller's state-change transaction.

    JSON fields accept mappings or serialized JSON. This helper never commits,
    replaces a row, updates a cache or deletes prior evidence.
    """
    if not con.in_transaction:
        raise ValueError("record_event requires the caller's db.transaction")
    if kind not in EVENT_KINDS or origin not in EVENT_ORIGINS:
        raise ValueError("unknown discovery event kind or origin")
    for key, value in (("attempt_id", attempt_id), ("policy_digest", policy_digest),
                       ("probe_key", probe_key), ("reason", reason),
                       ("candidate_route", fields.get("candidate_route"))):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"discovery event requires {key}")
    unknown = fields.keys() - set(_EVENT_FIELDS)
    if unknown:
        raise ValueError(f"unknown discovery event fields: {', '.join(sorted(unknown))}")
    fingerprint = fields.get("fingerprint_json")
    if isinstance(fingerprint, str):
        fingerprint = json.loads(fingerprint)
    required = ("harness", "harness_version", "adapter_hash", "profile", "invocation_model_id", "effort")
    if not isinstance(fingerprint, dict) or any(not isinstance(fingerprint.get(k), str) or
                                               not fingerprint[k].strip() for k in required):
        raise ValueError("discovery event requires fingerprint_json with the exact invocation fingerprint")
    if kind == "probe-cache-hit" and not fields.get("source_attempt_id"):
        raise ValueError("probe-cache-hit requires source_attempt_id")
    freshness = fields.get("probe_freshness")
    if freshness not in ("fresh-run", "cached-fresh", "stale", "none"):
        raise ValueError("discovery event requires valid probe_freshness")
    allocation = fields.get("allocation_json")
    if isinstance(allocation, str):
        allocation = json.loads(allocation)
    if not isinstance(allocation, dict) or any(not isinstance(allocation.get(k), dict) or
                                              not {"used", "max"} <= allocation[k].keys()
                                              for k in ("probes", "trials", "rolling")):
        raise ValueError("discovery event requires allocation_json with probes, trials and rolling used/max")
    fields["fingerprint_json"] = dumps(fingerprint)
    fields["allocation_json"] = dumps(allocation)
    event_id = new_run_id()
    values = {"id": event_id, "attempt_id": attempt_id, "kind": kind, "origin": origin,
              "policy_digest": policy_digest, "policy_version": POLICY_VERSION, "probe_key": probe_key,
              "reason": reason, "created_at": now_iso(), **fields}
    columns = list(values)
    con.execute(f"INSERT INTO route_discovery_events({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
                tuple(values[key] for key in columns))
    return event_id
