"""Shipped policy data drives the production router; no test here names a model.

Every expectation is read from the shipped policy files (`executor_slates.POLICY`,
`route_policy.SEED_ROLE_RULES`, the shipped catalog) or from a hand-written arithmetic
fact about them, never from the selector under test. Changing a floor, a slate, a
restriction, an exception or a role rule in data keeps these passing; a router that stops
following the data fails them.
"""
from __future__ import annotations

import pytest

import yaml

from office import adapters, candidates, config, executor_slates as slates, route_policy, routing, shipped_catalog

POLICY = slates.POLICY
INDEX = POLICY["benchmark_index"]
SIZES = tuple(POLICY["floors"])
CLEAR = max(POLICY["floors"].values()) + 10
# Every shipped adapter (read from the seed files, never a user adapter), every harness the policy names,
# and a sentinel no adapter defines: a restriction must bind all of them, not a hand-picked few.
SHIPPED_HARNESSES = {yaml.safe_load(f.read_text(encoding="utf-8"))["id"] for f in adapters.adapter_dir().glob("*.yaml")}
HARNESSES = tuple(sorted(SHIPPED_HARNESSES
                         | {h for r in POLICY["model_restrictions"] for h in r.get("allowed_harnesses", ())}
                         | {"unknown-harness-sentinel"}))


def test_the_policy_data_under_test_is_not_empty():
    """An emptied table would deselect or vacuously pass the loops below."""
    assert SIZES and all(POLICY["executor_preferred"].get(size) for size in SIZES)
    assert len(SHIPPED_HARNESSES) >= 2 and SHIPPED_HARNESSES <= set(HARNESSES)
    assert POLICY["model_restrictions"] and POLICY["floor_exceptions"] and POLICY["planner_preferred"]
    assert set(POLICY["planner_preferred"]) <= set(SIZES)
    rules = route_policy.SEED_ROLE_RULES
    assert any(r["state"] == "deny" for r in rules) and any(r["state"] == "allow" for r in rules)
    assert any(r.get("sizes") for r in rules) and any(r.get("sizes") is None for r in rules)
    assert any(row.get("dispatchable") is False and row.get("discovery") == "eligible"
               for row in shipped_catalog.load()["models"])


def _route(model, effort, harness, score, *, status="available"):
    return {
        "model_id": model, "invocation_model_id": model, "harness": harness, "harness_version": "1.0",
        "effort": effort, "capabilities": ["builder"], "invocation_source": "local-evidence: contract fixture",
        "benchmark_indexes": {} if score is None else {INDEX: score},
        "quota": {"status": "ok", "tightest_remaining_percent": 100},
        "route_status": status, "price_fields": {"input_per_mtok": 1, "output_per_mtok": 2},
    }


def _decide(pool, size, *, seed=None, role="executor", user_policies=None):
    request = {
        "role": role, "playbook": "Change", "allow_free_models": True, "cost_policy": "balanced",
        "routing_seed": "policy-data-contract", "adaptive_config": {"exploration": {"rate": 0.0}},
        "policy": {"required_capabilities": ["builder"],
                   "floor": {"min_effort": "none", "allowed_sources": ["local-evidence:"]}},
        "context": {"gear": size, "size_class": size} if size else {},
        "candidates": pool,
        **({"user_policies": user_policies} if user_policies is not None else {}),
    }
    if seed is not None:
        request.update(preferred_seed=seed, slate_anchor=True)
    return routing.route(request)


def _categories(decision):
    return {row.get("category") for row in decision["rejected"]}


def _identity(route):
    return route["model_id"], route["effort"], route["harness"]


def _seed_routes(rows):
    return [(row["model_id"], row["effort"], row.get("harness") or "claude") for row in rows]


def _slate_rows(size):
    """(every slate row, the ordinarily selectable rows in order, the conditional canary rows)."""
    raw = POLICY["executor_preferred"][size]
    every = _seed_routes(raw)
    gated = {route for route, row in zip(every, raw) if row.get("conditional")}
    return every, [route for route in every if route not in gated], gated


@pytest.mark.parametrize("size", SIZES)
def test_a_size_floor_is_enforced_exactly_at_its_value(size):
    floor = POLICY["floors"][size]
    at_floor = _decide([_route("synthetic-a", "medium", "fake", floor)], size)
    assert at_floor["status"] == "selected", at_floor
    below = _decide([_route("synthetic-a", "medium", "fake", floor - 0.5)], size)
    assert below["status"] == "no_qualifying_candidate"
    assert "subtask-intelligence-floor" in _categories(below)
    unscored = _decide([_route("synthetic-a", "medium", "fake", None)], size)
    assert unscored["status"] == "no_qualifying_candidate"
    assert "subtask-intelligence-floor" in _categories(unscored)
    other_index = {**_route("synthetic-a", "medium", "fake", None),
                   "benchmark_indexes": {INDEX + " (other edition)": floor + 50}}
    assert slates.benchmark_gate(other_index, size) is not None
    assert slates.benchmark_gate({**other_index, "benchmark_indexes": {INDEX: None}}, size) is not None
    # A run with no task size keeps its role floor, so the size floor never applies.
    assert slates.benchmark_gate(_route("synthetic-a", "medium", "fake", None), None) is None
    assert _decide([_route("synthetic-a", "medium", "fake", None)], None)["status"] == "selected"


@pytest.mark.parametrize("size", SIZES)
def test_the_router_follows_the_preferred_slate_order_and_falls_through_it(size):
    every, rows, gated = _slate_rows(size)
    seed = slates.ideal_seed(size)
    for tried in range(len(rows)):
        pool = [_route(model, effort, harness, CLEAR, status="untried" if (model, effort, harness) in rows[:tried]
                       else "available") for model, effort, harness in reversed(every)]
        chosen = _decide(pool, size, seed=seed)
        assert chosen["status"] == "selected", (size, tried, chosen)
        # Within an equal rung, adaptive fit may choose any surviving peer.
        ranks = {_identity(row): row.get("rung", i + 1)
                 for i, row in enumerate(POLICY["executor_preferred"][size])}
        remaining = rows[tried:]
        first_rung = min(ranks[row] for row in remaining)
        assert _identity(chosen["candidate"]) in {row for row in remaining if ranks[row] == first_rung}, (size, tried)
        # A conditional (Hydrogen canary) row is never an ordinary pick, even when available.
        assert not gated or "hydrogen-safety" in _categories(chosen), (size, tried, chosen["rejected"])
    exhausted = _decide([_route(m, e, h, CLEAR, status="available" if (m, e, h) in gated else "untried")
                         for m, e, h in every], size, seed=seed)
    assert exhausted["status"] == "no_qualifying_candidate"


@pytest.mark.parametrize("size", SIZES)
def test_the_preference_summary_reports_each_slate_route_once(size):
    # An escalation row (L Opus, 2026-12-14) is not part of the ideal seed, so the summary does not list it.
    rows = _seed_routes([row for row in POLICY["executor_preferred"][size] if not row.get("escalation")])
    seed = slates.ideal_seed(size)
    lead = _route(*rows[0][:2], rows[0][2], CLEAR)
    selected = _decide([lead], size, seed=seed)
    summary = slates.route_summary(seed, [lead], selected["rejected"], selected["slate"])
    assert [row["status"] for row in summary] == ["selected"] + ["not-in-catalog"] * (len(rows) - 1)
    assert len(slates.skip_lines(summary)) == len(rows) - 1
    untried = {**lead, "route_status": "untried"}
    blocked = _decide([untried], size, seed=seed)
    summary = slates.route_summary(seed, [untried], blocked["rejected"], blocked.get("slate", []))
    assert [row["status"] for row in summary] == ["unqualified"] + ["not-in-catalog"] * (len(rows) - 1)
    assert len(slates.skip_lines(summary)) == len(rows)


@pytest.mark.parametrize("gear", [g for g in config.RUN_GEARS if g in POLICY["planner_preferred"]])
def test_a_planner_follows_its_gear_table_in_data_order(gear):
    flat = [{"model_id": "synthetic-flat", "effort": "medium", "harness": "claude"}]
    seed = candidates._preferred_seed({"preferred_seed": flat}, {"gear": gear}, "S", role="planner")
    # The harness is compared too: an entry the data pins to a harness must keep it, and an entry with none must not gain one.
    assert [(row["model_id"], row["effort"], row.get("harness")) for row in seed] == [
        (row["model_id"], row["effort"], row.get("harness")) for row in POLICY["planner_preferred"][gear]]


@pytest.mark.parametrize("gear", [None, "retired-preset",
                                  *[g for g in config.RUN_GEARS if g not in POLICY["planner_preferred"]]])
def test_a_gear_without_a_planner_table_keeps_the_flat_seed(gear):
    flat = [{"model_id": "synthetic-flat", "effort": "medium", "harness": "claude"}]
    assert candidates._preferred_seed({"preferred_seed": flat}, {"gear": gear}, None, role="planner") == flat


@pytest.mark.parametrize("restriction", POLICY["model_restrictions"], ids=lambda r: r["model_id"])
def test_model_restrictions_bind_exactly_the_sizes_and_harnesses_in_data(restriction):
    model = restriction["model_id"]
    if "allowed_harnesses" in restriction:
        assert set(HARNESSES) - set(restriction["allowed_harnesses"]), "a harness restriction needs a harness it denies"
    for size, effort in ((s, e) for s in SIZES for e in ("low", "medium", "high")):
        for harness in HARNESSES:
            allowed = (size in restriction.get("allowed_sizes", SIZES)
                       and harness in restriction.get("allowed_harnesses", HARNESSES)
                       and effort in (restriction.get("size_efforts") or {}).get(size, [effort]))
            route = _route(model, effort, harness, CLEAR)
            assert (slates.model_restriction(route, size) is None) is allowed, (size, harness)
            alias = {**route, "model_id": "synthetic-alias", "alias_resolved_to": model}
            assert (slates.model_restriction(alias, size) is None) is allowed, (size, harness)
            # Isolate the model restriction: a preceding shipped role deny (e.g. AGY Opus)
            # otherwise masks its reason without changing the fact that the route is rejected.
            neutral = {"role_rules": [{"role": "executor", "route": f"{harness}/{model}@{effort}", "state": "neutral"}],
                       "denied": [], "overkill": [], "ceilings": {}, "sources": {"role_rules": "user"}}
            decision = _decide([route], size, user_policies=[neutral])
            assert ("size-model-restriction" in _categories(decision)) is (not allowed), (size, harness, decision)
            probe = {**route, "route_status": "untried"}
            gate = routing._pool_gate(probe, {"builder"}, None, "Change", set(), policy_size=size)
            assert (gate is None) is allowed, (size, harness, gate)
    unsized = _route(model, "medium", "claude", CLEAR)
    # Automatic executor size restrictions need a classified size; workers keep legacy behavior.
    assert (slates.model_restriction(unsized, None) is None) is ("allowed_sizes" not in restriction)
    assert slates.model_restriction(unsized, None, role="worker") is None


def test_a_probe_is_gated_by_the_size_floor_like_a_dispatch():
    for size, floor in POLICY["floors"].items():
        below = _route("synthetic-a", "medium", "fake", floor - 1, status="untried")
        gate = routing._pool_gate(below, {"builder"}, None, "Change", set(), policy_size=size)
        assert gate and gate[0] == 4 and f">= {floor}" in gate[1], (size, gate)
        meets = _route("synthetic-a", "medium", "fake", floor, status="untried")
        assert routing._pool_gate(meets, {"builder"}, None, "Change", set(), policy_size=size) is None
        # Discovery may probe a route whose score is unknown, but a dispatch still fails closed.
        unknown = _route("synthetic-a", "medium", "fake", None, status="untried")
        assert routing._pool_gate(unknown, {"builder"}, None, "Change", set(), policy_size=size) is None
        assert _decide([{**unknown, "route_status": "available"}], size)["status"] == "no_qualifying_candidate"


def _exception_candidate(rule, **override):
    route = _route(rule["model_id"], rule["effort"], rule.get("harness", "claude"),
                   rule["minimum_score"] if rule["score_evidence"] == "numeric-below-floor" else None)
    return {**route, **override}


@pytest.mark.parametrize("rule", POLICY["floor_exceptions"], ids=lambda r: r["name"])
def test_a_floor_exception_waives_only_its_exact_scope(rule):
    size, role = rule["size"], rule["role"]
    floor = POLICY["floors"][size]
    exact = _exception_candidate(rule)
    assert slates.benchmark_gate(exact, size), "the exception never lowers the floor itself"
    for caller in (role, "worker"):
        applied = slates.floor_exception(exact, size, caller)
        assert applied and applied["exception"] == rule["name"] and applied["size"] == size
        assert applied["not_waived"] == rule["not_waived"]
    pool = _decide([exact], size)
    assert pool["status"] == "selected", pool
    assert [e["exception"] for e in pool["routing"]["floor_exceptions"]] == [rule["name"]]
    assert routing._pool_gate({**exact, "route_status": "untried"}, {"builder"}, None, "Change", set(),
                              policy_size=size, role=role) is None

    misses = [(exact, other, role) for other in SIZES if other != size]
    misses += [(exact, size, "code_reviewer"), (exact, None, role),
               ({**exact, "model_id": "synthetic-other"}, size, role),
               ({**exact, "effort": "synthetic-effort"}, size, role)]
    if "harness" in rule:
        misses.append(({**exact, "harness": next(h for h in HARNESSES if h != rule["harness"])}, size, role))
    published = floor - 1 if rule["score_evidence"] == "missing" else rule["minimum_score"] - 1
    below_minimum = {**exact, "benchmark_indexes": {INDEX: published}}
    misses.append((below_minimum, size, role))
    misses.append(({**exact, "benchmark_indexes": {INDEX: floor}}, size, role))
    for candidate, where, caller in misses:
        assert slates.floor_exception(candidate, where, caller) is None, (candidate, where, caller)
    assert _decide([below_minimum], size)["status"] == "no_qualifying_candidate"
    for malformed in ([], "malformed"):
        assert slates.floor_exception({**exact, "benchmark_indexes": malformed}, size, role) is None


@pytest.mark.parametrize("gear", config.RUN_GEARS)
def test_run_gears_hand_their_task_size_to_the_size_policy(gear):
    for size in SIZES:
        assert slates.new_gear_size({"context": {"gear": gear, "size_class": size}}) == size


@pytest.mark.parametrize("gear", [None, "", "retired-preset"])
def test_an_unknown_gear_and_a_missing_gear_never_inherit_a_size_policy(gear):
    assert slates.new_gear_size({"context": {"gear": gear, "size_class": "S"}}) is None
    assert slates.new_gear_size({"context": {"gear": gear, "size_class": "XL"}}) is None
    assert slates.new_gear_size({"context": {"size_class": "L"}}) is None
    assert slates.new_gear_size({"size_class": "XL"}) is None


def _alternatives(route):
    """Every harness alternative of a route spec (`claude@2|agy@1/model@effort`) as a candidate."""
    spec, rest = route.split("/", 1)
    model, effort = rest.rsplit("@", 1)
    found = []
    for alternative in spec.split("|"):
        harness, _, major = alternative.strip().partition("@")
        found.append({"harness": harness, "harness_version": f"{major}.0.0" if major else None,
                      "model_id": model, "invocation_model_id": model, "effort": effort})
    return found


def _state(candidate, role, size):
    return route_policy.effective_role_state(candidate, role, [], size)["state"]


def test_every_shipped_role_rule_holds_at_its_own_scope():
    rules = route_policy.SEED_ROLE_RULES
    wrong = []
    for rule in rules:
        for candidate in _alternatives(rule["route"]):
            for size in rule.get("sizes") or [None]:
                if _state(candidate, rule["role"], size) != rule["state"]:
                    wrong.append((rule["role"], rule["route"], candidate["harness"], size, rule["state"]))
    assert not wrong, wrong


def test_a_size_scoped_shipped_rule_does_not_leak_to_other_sizes():
    rules = route_policy.SEED_ROLE_RULES
    for rule in rules:
        if rule.get("sizes") is None:
            continue
        siblings = [r for r in rules if r["role"] == rule["role"] and r["route"] == rule["route"]
                    and r["state"] == rule["state"]]
        if any(r.get("sizes") is None for r in siblings):
            continue
        covered = {size for r in siblings for size in r["sizes"]}
        for candidate in _alternatives(rule["route"]):
            for size in set(SIZES) - covered:
                assert _state(candidate, rule["role"], size) != rule["state"], (rule, candidate["harness"], size)


def test_a_shipped_role_rule_never_leaks_into_a_role_it_does_not_name():
    rules = route_policy.SEED_ROLE_RULES
    for rule in rules:
        named = {r["role"] for r in rules if r["route"] == rule["route"]}
        for role in ("unlisted-role", *({"planner"} | {r["role"] for r in rules}) - named):
            for candidate in _alternatives(rule["route"]):
                for size in (None, *SIZES):
                    assert _state(candidate, role, size) == "neutral", (rule["route"], candidate["harness"], role, size)


def test_size_scoped_shipped_rules_do_not_apply_when_the_size_is_unknown():
    rules = route_policy.SEED_ROLE_RULES
    for rule in rules:
        if rule.get("sizes") is None:
            continue
        sibling_unsized = [r for r in rules if r["role"] == rule["role"] and r["route"] == rule["route"]
                           and r.get("sizes") is None]
        expected = sibling_unsized[0]["state"] if sibling_unsized else "neutral"
        for candidate in _alternatives(rule["route"]):
            assert _state(candidate, rule["role"], None) == expected, (rule, candidate["harness"])


def _router_decision(candidate, role, size):
    candidate = {**candidate, "capabilities": ["builder", "review"], "route_status": "available",
                 "quota": {"status": "ok", "tightest_remaining_percent": 80},
                 "cost": {"money_estimate": 1, "quota_burn": 1, "wall_clock_seconds": 1}}
    request = {"role": role, "candidates": [candidate], "preferred_seed": None,
               "user_policies": [], "runs_db": None,
               "policy": {"floor": None, "strict_seed": False, "required_capabilities": []}}
    if size:
        request.update(run_gear=size, size_class=size)
    return routing.route(request)


def test_the_router_rejects_every_shipped_deny_in_its_role_and_scope():
    deny = [r for r in route_policy.SEED_ROLE_RULES if r["state"] == "deny"]
    assert deny
    for rule in deny:
        for candidate in _alternatives(rule["route"]):
            for size in rule.get("sizes") or [None]:
                decision = _router_decision(candidate, rule["role"], size)
                assert decision["status"] == "no_qualifying_candidate", (rule, candidate["harness"], size)
                assert "role-deny" in _categories(decision), (rule, candidate["harness"], size, decision["rejected"])


def _compact_role_policy():
    import yaml
    from office import paths
    path = paths.resources_root().joinpath(*route_policy.ROLE_POLICY_FILE)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_every_harness_alternative_of_the_compact_role_policy_is_enforced():
    """The compact file names alternatives (`claude@2|agy@1/model`); each one must bind, not only the first.

    The expansion here is written out independently of `route_policy`, so an expansion that
    drops a later alternative cannot also hide the rule from the check.
    """
    checked, alternatives = 0, 0
    for role, routes in _compact_role_policy().items():
        if role == "version":
            continue
        for key, states in routes.items():
            spec, model = key.rsplit("/", 1)
            for state in ("allow", "deny"):
                for effort, sizes in (states.get(state) or {}).items():
                    for e in (route_policy.EFFORTS if effort == "*" else (effort,)):
                        for candidate in _alternatives(f"{spec}/{model}@{e}"):
                            alternatives += 1
                            for size in ([None] if sizes == "all" else sizes):
                                assert _state(candidate, role, size) == state, (role, key, e, candidate["harness"], size)
                                if state == "deny":
                                    decision = _router_decision(candidate, role, size)
                                    assert decision["status"] == "no_qualifying_candidate", (role, key, e, candidate["harness"], size)
                                    assert "role-deny" in _categories(decision), (role, key, e, candidate["harness"], size)
                                checked += 1
    assert checked and alternatives
    multi = [k for routes in _compact_role_policy().values() if isinstance(routes, dict)
             for k in routes if "|" in k.rsplit("/", 1)[0]]
    assert multi, "the shipped role policy must keep at least one multi-harness route for this check to bite"


def test_built_executor_candidates_never_include_an_unscoped_shipped_deny(tmp_path, monkeypatch):
    from office import db
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    from office import paths
    assert str(paths.runs_db()).startswith(str(tmp_path)), "the test must never open the real runs.db"
    con = db.connect()
    try:
        built, _ = candidates.build_candidates(con, "executor", probe=False,
                                               user_policies=[{"role_rules": [], "denied": [], "overkill": [], "ceilings": {},
                                                       "sources": {"role_rules": "user"}}])
    finally:
        con.close()
    built_ids = {routing.candidate_id(c) for c in built}
    unscoped = [r for r in route_policy.SEED_ROLE_RULES
                if r["role"] == "executor" and r["state"] == "deny" and r.get("sizes") is None]
    assert unscoped
    for rule in unscoped:
        spec, rest = rule["route"].split("/", 1)
        harnesses = [alt.partition("@")[0] for alt in spec.split("|")]
        assert not [i for i in built_ids if i.partition("@")[0] in harnesses and i.endswith("/" + rest)], rule


def test_every_shipped_route_is_either_dispatchable_or_a_documented_discovery_candidate():
    rows = shipped_catalog.load()["models"]
    assert rows
    for row in rows:
        key = shipped_catalog.key(row)
        status = route_policy.row_status(row)
        if row.get("dispatchable") is not False:
            assert status["status"] == "available", key
            assert row.get("discovery") != "eligible", key
            continue
        assert status["status"] == "discovered-unconfirmed", key
        if row.get("discovery") == "eligible":
            assert row["discovery_reason"] and row["invocation_model_id"], key
        else:
            # A gated row outside discovery must say why: unproven invocation or a superseded model.
            superseded = (row.get("supersession_metadata") or {}).get("superseded_by")
            assert str(row.get("invocation_source") or "").startswith("unverified:") or superseded, key


@pytest.mark.parametrize("size", SIZES)
def test_every_dispatchable_slate_route_clears_its_size_floor_or_holds_an_exception(size):
    facts = {shipped_catalog.key(row): row for row in shipped_catalog.load()["models"]}
    checked = 0
    for entry in POLICY["executor_preferred"][size]:
        for key in entry["_dispatchable_routes"]:
            row = facts[key]
            candidate = {"model_id": row["model_id"], "effort": row["effort"],
                         "harness": row["invocation_harness"],
                         "benchmark_indexes": row.get("benchmark_indexes") or {}}
            assert (slates.benchmark_gate(candidate, size) is None
                    or slates.floor_exception(candidate, size, "executor")), (size, key)
            checked += 1
    assert checked


@pytest.mark.parametrize("size", SIZES)
def test_a_user_deny_beats_the_preferred_route_and_emits_no_waiver_for_it(size):
    every, rows, _ = _slate_rows(size)
    seed = slates.ideal_seed(size)
    pool = [_route(model, effort, harness, CLEAR) for model, effort, harness in reversed(every)]
    model, effort, harness = rows[0]
    deny = {"role_rules": [{"role": "executor", "route": f"{harness}/{model}@{effort}", "state": "deny",
                            "sizes": [size]}], "denied": [], "overkill": [], "ceilings": {},
            "sources": {"role_rules": "user"}}
    request = {"role": "executor", "playbook": "Change", "allow_free_models": True, "cost_policy": "balanced",
               "routing_seed": "policy-data-contract", "adaptive_config": {"exploration": {"rate": 0.0}},
               "policy": {"required_capabilities": ["builder"],
                          "floor": {"min_effort": "none", "allowed_sources": ["local-evidence:"]}},
               "context": {"gear": size, "size_class": size}, "preferred_seed": seed, "slate_anchor": True,
               "candidates": pool, "user_policies": [deny]}
    decision = routing.route(request)
    assert "role-deny" in _categories(decision)
    if len(rows) < 2:
        # L has no ordinary fallback (#1143: the owner removed Opus Low; Hydrogen High is gated).
        assert decision["status"] == "no_qualifying_candidate", decision
        return
    assert decision["status"] == "selected", decision
    ranks = {_identity(row): row.get("rung", i + 1)
             for i, row in enumerate(POLICY["executor_preferred"][size])}
    next_rung = min(ranks[row] for row in rows[1:])
    assert _identity(decision["candidate"]) in {row for row in rows[1:] if ranks[row] == next_rung}, (size, decision["selected"])
    assert not [e for e in decision["routing"].get("floor_exceptions", ())
                if e["candidate"].endswith(f"/{model}@{effort}")]


def test_the_lead_of_every_default_preferred_seed_resolves_to_a_shipped_route():
    roles = config.load_yaml(config.default_config_path())["roles"]
    rows = [{**r, "harness": r.get("harness") or r.get("invocation_harness")} for r in candidates.catalog_rows()]
    seeded = {name: role["preferred_seed"] for name, role in roles.items() if role.get("preferred_seed")}
    assert seeded
    for name, seed in seeded.items():
        # Later entries may name routes a user adds (an opencode free model), so only the lead must ship.
        assert any(routing.preferred_rank(r, [seed[0]]) == 0 for r in rows), (name, seed[0])
