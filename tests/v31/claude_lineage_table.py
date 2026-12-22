"""The resolved routing table the 5.5 -> 5.6 Claude migration must not otherwise change.

`build()` reads the shipped policy through the runtime loaders and records, for every size, role and harness, the
resolved slates, seeds, restrictions and role-policy states. tests/v31/fixtures/claude_5_5_table.json is its output on
the tree before claude-opus-5-6 and claude-sonnet-5-6 were registered (6d44aecf).
"""
from __future__ import annotations

from office import config, executor_slates, route_policy, shipped_catalog

SIZES = (None, "XS", "S", "M", "L", "XL")
HARNESSES = ("claude", "agy", "pi", "hermes", "codex", "opencode")
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
FAMILIES = ("opus", "sonnet")
# Rule specs pin a harness major (`claude@2/...`).
VERSIONS = {"claude": "2.1.354", "agy": "1.6.1", "codex": "0.170.0"}


def candidates(generations: dict[str, str]) -> dict[str, dict]:
    """Every catalog route of another model, plus Opus and Sonnet of each generation in `generations`
    (label -> model-id suffix) on every harness and effort, with the series alias bound to that generation."""
    out = {}
    claude = {f"claude-{family}-{version}" for family in FAMILIES for version in ("5-5", "5-6", *generations.values())}
    for row in shipped_catalog.load()["models"]:
        model, harness, effort = row.get("model_id"), row.get("invocation_harness"), row.get("effort")
        if row.get("alias_family") or model in claude:
            continue
        out[f"{harness}/{model}@{effort}"] = {"harness": harness, "model_id": model, "effort": effort}
    for family in FAMILIES:
        for harness in HARNESSES:
            for effort in EFFORTS:
                for label, version in generations.items():
                    model = f"claude-{family}-{version}"
                    base = {"harness": harness, "effort": effort}
                    out[f"{harness}/{family}-{label}@{effort}"] = {**base, "model_id": model}
                    out[f"{harness}/{family}(alias)-{label}@{effort}"] = {
                        **base, "model_id": family, "alias_resolved_to": model}
    for cand in out.values():
        cand["harness_version"] = VERSIONS.get(cand["harness"], "1.0.0")
    return out


def _slates(policy: dict) -> dict:
    return {field: {size: [{key: row[key] for key in
                            ("harness", "model_id", "effort", "rung", "escalation", "conditional",
                             "_resolved_routes", "_dispatchable_routes") if key in row} for row in rows]
                    for size, rows in policy[field].items()}
            for field in ("executor_preferred", "worker_preferred", "planner_preferred")}


def _seeds() -> dict:
    roles = config.load_yaml(config.default_config_path())["roles"]
    return {role: spec["preferred_seed"] for role, spec in roles.items() if spec.get("preferred_seed")}


def build(generations: dict[str, str]) -> dict:
    """`states` and `restrictions` hold one character per size in SIZES; an all-neutral row is omitted."""
    policy = executor_slates.load_policy()
    grid = candidates(generations)
    states, restrictions = {}, {}
    for name, cand in sorted(grid.items()):
        for role in sorted(route_policy.POLICY_ROLES):
            code = "".join(route_policy.effective_role_state(cand, role, [], size)["state"][0] for size in SIZES)
            if code != "n" * len(SIZES):
                states[f"{role} {name}"] = code
        for role in ("executor", "worker"):
            code = "".join("r" if executor_slates.model_restriction(cand, size, policy, role=role) else "."
                           for size in SIZES)
            if code != "." * len(SIZES):
                restrictions[f"{role} {name}"] = code
    return {"slates": _slates(policy), "seeds": _seeds(), "states": states, "restrictions": restrictions}
