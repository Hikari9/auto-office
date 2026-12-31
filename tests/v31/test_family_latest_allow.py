"""Reviews follow the newest released Opus and Luna: a `<harness>/<alias>-latest@<effort>` reviewer allow, and a shipped
floor pass for the newest Opus at low and Luna at high. Synthetic catalogs and routing decisions only; no model runs."""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
import yaml

from office import adapters, candidates, config as cfg, hydrogen_trials, model_lineages
from office import route_policy
from office import routecmd
from office import routing
from office import state
from test_claude_5_6_lineage import _rewrite_yaml, _tree

FIXTURE = Path(__file__).parent / "fixtures" / "family_latest_reviewer_order.json"
REVIEWERS = ("plan_reviewer", "code_reviewer", "integration_reviewer", "visual_reviewer")
INDEX = "Artificial Analysis Intelligence Index v4.3.2"
VERSIONS = {"claude": "2.1.354", "agy": "1.6.1", "codex": "0.170.0"}
# The accepted shape the 3.61 validator and matcher read an exact route with, copied so a change here cannot hide one.
EXACT_ROUTE_3_61 = re.compile(r"(?:(?P<harness>[A-Za-z0-9_.-]+)/)?(?P<model>[A-Za-z0-9_.-]+)(?:@(?P<effort>[a-z]+))?\Z")
OPUS_ALLOW = "claude/opus-latest@low"
LUNA_ALLOW = "codex/luna-latest@high"
USER_SEED = [{"model_id": "luna", "harness": "codex", "effort": "high"},
             {"model_id": "gpt-6-luna", "harness": "pi", "effort": "high"},
             {"model_id": "gemini-helium", "harness": "agy", "effort": "high"},
             {"model_id": "opus", "harness": "claude", "effort": "low"}]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An isolated user config and catalog overlay; no harness binary is read."""
    for name in ("OFFICE_DATA_HOME", "OFFICE_STATE_HOME", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "user" / "config.yaml"))
    monkeypatch.setenv("OFFICE_USER_CATALOG", str(tmp_path / "user" / "catalog.yaml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(route_policy, "_hermes_installed", lambda: False)
    monkeypatch.setattr(adapters, "installed", lambda adapter: True)
    monkeypatch.setattr(adapters, "route_version", lambda harness, *a, **k: VERSIONS.get(harness, "1.0.0"))
    return tmp_path


def _write_user(home, rules=(), **user_policy) -> Path:
    path = home / "user" / "config.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({"routing": {"user_policy": {"role_rules": list(rules), **user_policy}}}))
    return path


def _overlay(home, *, models=(), disabled=()) -> None:
    path = home / "user" / "catalog.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({"models": list(models), "disabled": list(disabled)}))


def _pi_row(model: str, effort: str, provider: str = "openai") -> dict:
    return {"model_id": model, "invocation_harness": "pi", "effort": effort,
            "invocation_model_id": f"{provider}/{model}", "invocation_source": "local-evidence: test"}


def _rule(route: str, role: str = "code_reviewer", state_: str = "allow", **extra) -> dict:
    return {"role": role, "route": route, "state": state_, **extra}


def _policy(*rules, **extra) -> dict:
    return {"denied": [], "role_rules": list(rules), "strict_roles": [], "ceilings": {}, "ceiling_sources": {},
            "overkill": [], "sources": {"role_rules": "user"}, **extra}


def _cand(model: str, effort: str = "low", *, harness: str = "claude", score: float | None = None, **extra) -> dict:
    return {"harness": harness, "harness_version": VERSIONS.get(harness, "1.0.0"), "model_id": model,
            "invocation_model_id": model, "effort": effort, "capabilities": ["review"],
            "benchmark_indexes": {} if score is None else {INDEX: score}, "invocation_source": "local-evidence: test",
            "route_status": "available", "quota": {"status": "ok", "tightest_remaining_percent": 80}, **extra}


MINIMUM = {"index_name": INDEX, "min_score": 31}


def _shipped_floor(role: str) -> dict:
    return candidates.role_policy(cfg.load_yaml(cfg.default_config_path()), role)["floor"]


def _floor(role: str) -> dict:
    """The shipped floor plus the score minimum a user config may set: shipped reviewers have none."""
    floor = _shipped_floor(role)
    return floor if role == "visual_reviewer" else {**floor, "min_benchmark_index": MINIMUM}


def _route(role: str, cands: list[dict], *policies: dict, floor: dict | None = None, seed=None) -> dict:
    return routing.route({"role": role, "candidates": [dict(c) for c in cands], "runs_db": None, "preferred_seed": seed,
                          "policy": {"floor": floor if floor is not None else _floor(role),
                                     "required_capabilities": ["review"]},
                          "user_policies": list(policies), "allow_free_models": True})


def _state(cand: dict, role: str, *policies: dict, size: str | None = None) -> str:
    return route_policy.effective_role_state(cand, role, list(policies), size)["state"]


def _register(root: Path, base: str, new: str, version: str, *, release_status: str = "released",
              score: float | None = None) -> None:
    """A made-up newer generation in a private copy of the catalog: a lineages entry and a clone of the base routes."""
    catalog = root / "catalog"
    _rewrite_yaml(catalog / "lineages.yaml", lambda data: data["generations"].update({new: {
        **data["generations"][base], "generation_version": version, "release_status": release_status}}))
    lines = (catalog / "routes.tsv").read_text(encoding="utf-8").splitlines()
    header = lines[0].split("\t")
    cloned, keys = [], []
    for line in lines[1:]:
        row = dict(zip(header, line.split("\t")))
        if row["model_id"] == base:
            clone = {k: v.replace(base, new) for k, v in row.items()}
            clone["benchmark_shape"] = "missing" if score is None else "map"
            cloned.append("\t".join(clone[k] for k in header))
            keys.append((row["route_key"], clone["route_key"]))
    (catalog / "routes.tsv").write_text("\n".join([lines[0], *cloned, *lines[1:]]) + "\n", encoding="utf-8")
    if score is not None:
        path = catalog / "benchmarks.tsv"
        extra = [f"{key}\t{INDEX}\t{score}" for _, key in keys]
        path.write_text("\n".join([path.read_text(encoding="utf-8").rstrip("\n"), *extra]) + "\n", encoding="utf-8")

    def add(data):
        rows = data["rows"]
        rows.update({k.replace(base, new): v for k, v in list(rows.items()) if k in {old for old, _ in keys}})
    _rewrite_yaml(catalog / "provenance.yaml", add)


@pytest.fixture
def tree(home, monkeypatch):
    """A private shipped catalog and config; `register` adds generations and re-reads the shipped role rules."""
    root = _tree(home, monkeypatch)
    shutil.copytree(Path(__file__).resolve().parents[2] / "adapters", root / "adapters")  # the policy view reads them

    def register(base: str, new: str, version: str, **kwargs) -> None:
        _register(root, base, new, version, **kwargs)
        monkeypatch.setattr(route_policy, "SEED_ROLE_RULES", route_policy._load_seed_role_rules(root))
    return register


# ------------------------------------------------------------------ spelling and CLI refusals

@pytest.mark.parametrize("route", [OPUS_ALLOW, LUNA_ALLOW])
def test_a_family_rule_is_stored_as_written_and_reads_as_a_3_61_exact_route_that_matches_nothing(home, route):
    routecmd.change("allow", role="code_reviewer", route=route)
    [rule] = yaml.safe_load((home / "user" / "config.yaml").read_text())["routing"]["user_policy"]["role_rules"]
    assert rule == _rule(route)
    match = EXACT_ROUTE_3_61.fullmatch(rule["route"])
    assert match and match["harness"] and match["effort"]
    assert not [r for r in candidates.catalog_rows() if route_policy._matches(
        {**r, "harness": r["invocation_harness"]}, rule["route"])]
    cfg.resolve(None)  # the config validates


@pytest.mark.parametrize("route", ["claude/opus@latest", "opus@latest", "codex/luna@latest", "claude/opus-latest",
                                   "opus-latest@low", "claude@2/opus-latest@low", "claude/claude-opus-latest@low",
                                   "codex/gpt-luna-latest@high", "codex/sol-latest@high", "claude/Opus-latest@low"])
def test_a_latest_route_that_is_not_a_family_rule_is_refused_with_the_spelling(home, route):
    with pytest.raises(state.OfficeError) as refused:
        routecmd.change("allow", role="code_reviewer", route=route, wildcard=True)
    assert "claude/opus-latest@low" in str(refused.value)
    assert not (home / "user" / "config.yaml").exists()


@pytest.mark.parametrize("action,role,route,why", [
    ("deny", "code_reviewer", OPUS_ALLOW, "can only allow"),
    ("neutral", "code_reviewer", OPUS_ALLOW, "can only allow"),
    ("allow", "executor", OPUS_ALLOW, "only for the reviewer roles"),
    ("allow", "worker", LUNA_ALLOW, "only for the reviewer roles"),
    ("allow", "planner", OPUS_ALLOW, "only for the reviewer roles"),
    ("allow", "*", LUNA_ALLOW, "only for the reviewer roles"),
    ("allow", "code_reviewer", "claude/opus-latest@high", "Opus reviews by family rule only at low and medium"),
    ("allow", "plan_reviewer", "claude/opus-latest@xhigh", "Opus reviews by family rule only at low and medium"),
    ("allow", "visual_reviewer", "claude/opus-latest@max", "Opus reviews by family rule only at low and medium"),
    ("allow", "code_reviewer", "claude/opus-latest@latest", "unknown effort"),
])
def test_the_cli_refuses_a_family_rule_it_does_not_accept(home, action, role, route, why):
    with pytest.raises(state.OfficeError) as refused:
        routecmd.change(action, role=role, route=route, wildcard=role == "*")
    assert why in str(refused.value)
    assert not (home / "user" / "config.yaml").exists()


@pytest.mark.parametrize("action", ["deny", "neutral"])
@pytest.mark.parametrize("route", ["claude/opus@latest", "claude/opus-latest", "codex/sol-latest@high"])
def test_a_latest_route_is_refused_for_deny_and_neutral_so_it_is_never_stored_as_an_exact_rule(home, action, route):
    with pytest.raises(state.OfficeError) as refused:
        routecmd.change(action, role="code_reviewer", route=route)
    assert "claude/opus-latest@low" in str(refused.value)
    assert not (home / "user" / "config.yaml").exists()


def test_a_model_the_catalog_has_keeps_a_name_ending_in_latest(home):
    _overlay(home, models=[_pi_row("chat-latest", "low")])
    routecmd.change("allow", role="code_reviewer", route="pi/chat-latest@low")
    assert _state(_cand("chat-latest", harness="pi"), "code_reviewer", *candidates.required_user_policies(None)) == "allow"


@pytest.mark.parametrize("role", REVIEWERS)
def test_every_reviewer_role_takes_a_family_allow_and_clear_removes_it_by_the_same_text(home, role):
    routecmd.change("allow", role=role, route="claude/opus-latest@medium")
    assert _state(_cand("claude-opus-5-6", "medium"), role, *candidates.required_user_policies(None)) == "allow"
    routecmd.change("clear", role=role, route="claude/opus-latest@medium")
    assert yaml.safe_load((home / "user" / "config.yaml").read_text())["routing"]["user_policy"]["role_rules"] == []


REFUSED = [_rule(OPUS_ALLOW, "executor"), _rule(OPUS_ALLOW, "worker"), _rule(OPUS_ALLOW, "planner"),
           _rule(OPUS_ALLOW, "*", wildcard=True), _rule(OPUS_ALLOW, state_="deny"),
           _rule("claude/opus-latest@high"), _rule("claude/opus-latest@max")]


@pytest.mark.parametrize("rule", REFUSED, ids=lambda r: f"{r['role']}-{r['state']}-{r['route']}")
def test_a_hand_written_refused_family_rule_fails_validation_grants_nothing_and_can_be_cleared(home, rule):
    _write_user(home, [rule])
    with pytest.raises(ValueError, match="family rule"):
        cfg.resolve(None)
    effort = rule["route"].rsplit("@", 1)[1]
    role = "code_reviewer" if rule["role"] == "*" else rule["role"]
    cand = _cand("claude-opus-5-6", effort)
    assert _state(cand, role, _policy(rule)) == _state(cand, role)
    assert route_policy.user_allows(cand, role, [_policy(rule)]) is None
    routecmd.change("clear", role=rule["role"], route=rule["route"], wildcard=rule.get("wildcard", False))
    cfg.resolve(None)


# ------------------------------------------------------------------ what a family allow grants

@pytest.mark.parametrize("role", ["plan_reviewer", "code_reviewer", "integration_reviewer"])
def test_a_family_allow_does_for_the_resolved_version_what_an_exact_allow_does(home, role):
    # An effort the shipped pass does not name, with a score below the floor: only an allow admits it.
    cand = _cand("claude-opus-5-6", "medium", score=1)
    exact = _policy(_rule("claude/claude-opus-5-6@medium", role))
    family = _policy(_rule("claude/opus-latest@medium", role))
    assert _route(role, [cand])["status"] == "no_qualifying_candidate"
    assert _route(role, [cand], exact)["status"] == "selected"
    assert _route(role, [cand], family)["status"] == "selected"
    older = _cand("claude-opus-5-5", "medium", score=1)
    assert _route(role, [older], family)["status"] == "no_qualifying_candidate"


def test_a_family_allow_stands_in_for_the_vision_proof_of_the_resolved_version_only(home):
    newest, older = _cand("claude-opus-5-6", "medium"), _cand("claude-opus-5-5", "medium")

    def route(cand, *policies):
        return routing.route({"role": "visual_reviewer", "candidates": [dict(cand)], "runs_db": None,
                              "preferred_seed": None, "user_policies": list(policies), "allow_free_models": True,
                              "policy": {"floor": _floor("visual_reviewer"),
                                         "required_capabilities": ["review", "vision"]}})["status"]
    family = _policy(_rule("claude/opus-latest@medium", "visual_reviewer"))
    assert route(newest, family) == "selected"
    assert route(newest) == route(older, family) == "no_qualifying_candidate"


def test_a_family_allow_admits_a_disabled_catalog_route_and_its_alias_row(home):
    _overlay(home, disabled=[{"harness": "claude", "model_id": "claude-opus-5-6", "effort": "medium"}])
    family = _policy(_rule("claude/opus-latest@medium"))
    built, skipped = candidates.build_candidates(None, "code_reviewer", probe=False, user_policies=[],
                                                 allow_policies=[family])
    routes = {routing.candidate_id(c) for c in built}
    assert {"claude@2/claude-opus-5-6@medium", "claude@2/opus@medium"} <= routes
    assert not [s for s in skipped if s["category"] == "not-in-catalog"]
    without, _ = candidates.build_candidates(None, "code_reviewer", probe=False, user_policies=[], allow_policies=[])
    assert "claude@2/claude-opus-5-6@medium" not in {routing.candidate_id(c) for c in without}


def test_a_family_allow_follows_its_sizes_and_never_comes_from_a_preferred_list(home):
    cand = _cand("claude-opus-5-6", "medium")
    sized = _policy(_rule("claude/opus-latest@medium", sizes=["L"]))
    # Outside the sizes the shipped reviewer deny of Opus medium still applies.
    assert [_state(cand, "code_reviewer", sized, size=s) for s in ("L", "S", None)] == ["allow", "deny", "deny"]
    seeded = route_policy.preferred_seed_policy("code_reviewer",
                                                [{"harness": "claude", "model_id": "opus-latest", "effort": "medium"}])
    assert _state(cand, "code_reviewer", seeded) == "deny"


@pytest.mark.parametrize("state_", ["deny", "neutral"])
def test_a_family_allow_yields_to_a_size_scoped_exact_rule_only_at_its_sizes(home, state_):
    cand = _cand("claude-opus-5-6", "medium")
    policy = _policy(_rule("claude/opus-latest@medium"),
                     _rule("claude/claude-opus-5-6@medium", state_=state_, sizes=["XL"]))
    assert [_state(cand, "code_reviewer", policy, size=s) for s in ("XL", "S")] == [state_, "allow"]


@pytest.mark.parametrize("deny", [
    _policy(_rule("claude/claude-opus-5-6@low", state_="deny")),
    _policy(_rule("claude/claude-opus-5-6", state_="deny", wildcard=True)),
    _policy(_rule("harness:claude", state_="deny", wildcard=True)),
    _policy(_rule("harness:claude", "*", "deny", wildcard=True)),
    _policy(denied=["claude/claude-opus-5-6"]),
    _policy(denied=["harness:claude"]),
    _policy(ceilings={"anthropic/claude-opus": "5.6"}),
], ids=["exact", "wildcard", "harness", "all-roles", "denied_models", "denied-harness", "version_ceilings"])
def test_every_user_deny_beats_a_family_allow(home, deny):
    family = _policy(_rule(OPUS_ALLOW))
    cand = _cand("claude-opus-5-6")
    assert _state(cand, "code_reviewer", family) == "allow"
    assert _state(cand, "code_reviewer", family, deny) != "allow"
    assert _state(cand, "code_reviewer", deny, family) != "allow"
    assert _route("code_reviewer", [cand], family, deny)["status"] == "no_qualifying_candidate"


def test_an_exact_rule_outranks_a_family_allow_and_an_exact_allow_still_beats_a_legacy_deny(home):
    family = _rule(OPUS_ALLOW)
    cand = _cand("claude-opus-5-6")
    neutral = _rule("claude/claude-opus-5-6@low", state_="neutral")
    assert _state(cand, "code_reviewer", _policy(family, neutral)) == "neutral"
    exact = _policy(_rule("claude/claude-opus-5-6@low"), family, denied=["claude/claude-opus-5-6"])
    assert _state(cand, "code_reviewer", exact) == "allow"


# ------------------------------------------------------------------ the next generation

def _user_rules_pick(cand: dict, role: str = "code_reviewer") -> str:
    return _state(cand, role, _policy(_rule(OPUS_ALLOW, role), _rule(LUNA_ALLOW, role)))


def _passes(cand: dict, role: str = "code_reviewer") -> bool:
    return _route(role, [cand])["status"] == "selected"


# (lineage's current generation, made-up newer one, its version, harness, effort)
FAMILIES = [("claude-opus-5-6", "claude-opus-5-7", "5.7", "claude", "low"),
            ("gpt-6-luna", "gpt-7-luna", "7", "codex", "high")]


@pytest.mark.parametrize("old,new,version,harness,effort", FAMILIES, ids=["opus", "luna"])
@pytest.mark.parametrize("score", [None, 10], ids=["unscored", "below-floor"])
def test_the_rule_and_the_pass_move_to_a_newer_generation_with_no_config_change(
        tree, old, new, version, harness, effort, score):
    before = _cand(old, effort, harness=harness, score=score)
    after = _cand(new, effort, harness=harness, score=score)
    assert _passes(before) and not _passes(after)
    assert _user_rules_pick(before) == "allow"
    tree(old, new, version, score=score)
    assert _passes(after) and not _passes(before)
    assert _user_rules_pick(after) == "allow" and _user_rules_pick(before) != "allow"
    family = _policy(_rule(OPUS_ALLOW), _rule(LUNA_ALLOW))
    deny = _policy(_rule(f"{harness}/{new}@{effort}", state_="deny"))
    # Neither the denied newest nor the older one in its place.
    assert _route("code_reviewer", [after, before], family, deny)["status"] == "no_qualifying_candidate"
    assert _state(after, "code_reviewer", family, deny) == "deny"
    assert _state(before, "code_reviewer", family, deny) != "allow"


@pytest.mark.parametrize("old,new,version,harness,effort", FAMILIES, ids=["opus", "luna"])
@pytest.mark.parametrize("release_status", ["preview", "pending"])
def test_an_unreleased_newer_generation_is_ignored(tree, old, new, version, harness, effort, release_status):
    tree(old, new, version, release_status=release_status)
    before, after = (_cand(m, effort, harness=harness) for m in (old, new))
    assert _passes(before) and not _passes(after)
    assert _user_rules_pick(before) == "allow" and _user_rules_pick(after) != "allow"


@pytest.mark.parametrize("old,new,version,harness,effort", FAMILIES, ids=["opus", "luna"])
def test_disabling_the_newest_generation_hands_nothing_to_the_older_one(
        tree, home, old, new, version, harness, effort):
    tree(old, new, version)
    _overlay(home, disabled=[{"harness": harness, "model_id": new}])
    before = _cand(old, effort, harness=harness)
    assert not _passes(before)
    assert _user_rules_pick(before) != "allow"


def test_opus_above_low_of_a_newer_generation_stays_denied_and_luna_keeps_its_bounds(tree):
    tree("claude-opus-5-6", "claude-opus-5-7", "5.7")
    tree("gpt-6-luna", "gpt-7-luna", "7")
    for role in ("code_reviewer", "plan_reviewer"):
        for effort in ("medium", "high", "xhigh", "max"):
            assert _state(_cand("claude-opus-5-7", effort), role) == "deny", (role, effort)
        luna = {e: _state(_cand("gpt-7-luna", e, harness="codex"), role) for e in ("high", "xhigh", "max")}
        assert luna == {"high": "allow", "xhigh": "deny", "max": "deny"}
        assert not _passes(_cand("claude-opus-5-7", "high"), role)


def test_disabling_a_route_the_catalog_already_held_back_does_not_move_the_rule_to_it(home):
    before = route_policy.newest_model("openai/gpt-luna", "codex", "none")
    _overlay(home, disabled=[{"harness": "codex", "model_id": "gpt-6-luna", "effort": "none"}])
    assert route_policy.newest_model("openai/gpt-luna", "codex", "none") == before == "gpt-5.6-luna"


def test_a_pi_route_added_to_the_user_catalog_counts(home):
    # pi serves no Opus until the user adds one; the shipped manifest already knows the model.
    family = _policy(_rule("pi/opus-latest@low"))
    cand = _cand("claude-opus-5-5", harness="pi", invocation_model_id="anthropic/claude-opus-5-5")
    assert _state(cand, "code_reviewer", family) == "neutral"
    _overlay(home, models=[_pi_row("claude-opus-5-5", "low", "anthropic")])
    assert _state(cand, "code_reviewer", family) == "allow"
    _overlay(home, models=[_pi_row(m, "low", "anthropic") for m in ("claude-opus-5-5", "claude-opus-5-6")])
    assert _state(cand, "code_reviewer", family) == "neutral"
    newest = _cand("claude-opus-5-6", harness="pi", invocation_model_id="anthropic/claude-opus-5-6")
    assert _state(newest, "code_reviewer", family) == "allow"


# ------------------------------------------------------------------ the shipped floor pass

@pytest.mark.parametrize("role", ["plan_reviewer", "code_reviewer", "integration_reviewer"])
def test_the_newest_opus_low_and_luna_high_pass_the_floor_and_the_audit_names_it(home, role):
    for cand, named in ((_cand("claude-opus-5-6"), "anthropic/claude-opus@low"),
                        (_cand("gpt-6-luna", "high", harness="codex", score=1), "openai/gpt-luna@high")):
        result = _route(role, [cand])
        assert result["selected"] == routing.candidate_id(cand), result
        assert result["floor_passes"] == {routing.candidate_id(cand): named}
        assert result["selection_disclosure"]["floor_pass"] == named
        assert f"newest {named}" in result["selection_disclosure"]["reason"]
    scored = _route(role, [_cand("claude-opus-5-6", score=60)])
    assert "floor_passes" not in scored and "floor_pass" not in scored["selection_disclosure"]


@pytest.mark.parametrize("cand", [
    _cand("claude-opus-5-5"),                                   # older generation
    _cand("claude-opus-5-6", "medium"),                         # not the named effort
    _cand("gpt-6-luna", "medium", harness="codex", score=1),
    _cand("claude-sonnet-5-6"),                                 # not a named lineage
    _cand("claude-opus-5-6", invocation_source="unverified: test"),
    _cand("claude-opus-5-6", capabilities=[]),
], ids=["older", "opus-medium", "luna-medium", "sonnet", "source", "capability"])
def test_the_pass_lifts_only_the_benchmark_floor_of_the_named_routes(home, cand):
    assert _route("code_reviewer", [cand])["status"] == "no_qualifying_candidate"


def test_the_pass_leaves_min_effort_quota_and_denies_in_force(home):
    cand = _cand("claude-opus-5-6")
    floor = _floor("code_reviewer")
    assert _route("code_reviewer", [cand], floor={**floor, "min_effort": "high"})["status"] == "no_qualifying_candidate"
    spent = {**cand, "quota": {"status": "ok", "tightest_remaining_percent": 0}}
    assert _route("code_reviewer", [spent])["status"] == "protected_quota_would_be_consumed"
    deny = _policy(denied=["claude/claude-opus-5-6"])
    assert _route("code_reviewer", [cand], deny)["status"] == "no_qualifying_candidate"


@pytest.mark.parametrize("entries", [None, [], "anthropic/claude-opus", ["anthropic/claude-opus"],
                                     [{"lineage": "anthropic/claude-nope", "effort": "low"}], [{"effort": "low"}]])
def test_a_floor_without_a_usable_pass_list_behaves_as_before(home, entries):
    floor = {k: v for k, v in _floor("code_reviewer").items() if k != route_policy.FLOOR_PASS_KEY}
    if entries is not None:
        floor[route_policy.FLOOR_PASS_KEY] = entries
    result = _route("code_reviewer", [_cand("claude-opus-5-6")], floor=floor)
    assert result["status"] == "no_qualifying_candidate"


def test_the_visual_reviewer_is_unchanged_vision_proof_included(home):
    floor = _floor("visual_reviewer")
    assert route_policy.FLOOR_PASS_KEY not in floor and "min_benchmark_index" not in floor
    request = {"role": "visual_reviewer", "runs_db": None, "preferred_seed": None, "user_policies": [],
               "policy": {"floor": floor, "required_capabilities": ["review", "vision"]}, "allow_free_models": True}
    unproven = routing.route({**request, "candidates": [_cand("claude-opus-5-6")]})
    assert unproven["status"] == "no_qualifying_candidate" and "floor_passes" not in unproven
    proven = routing.route({**request, "candidates": [_cand("claude-opus-5-5", capabilities=["review", "vision"])]})
    assert proven["status"] == "selected" and "floor_passes" not in proven


@pytest.mark.parametrize("role", ["executor", "worker", "planner"])
def test_executor_worker_and_planner_ignore_the_family_rule_and_the_floor_pass(home, role):
    cands = [_cand("claude-opus-5-6", "low", score=1, capabilities=["review", "builder", "planning"]),
             _cand("gpt-6-luna", "high", harness="codex", score=1, capabilities=["review", "builder", "planning"])]
    family = _policy(_rule(OPUS_ALLOW, role), _rule(LUNA_ALLOW, role))
    floor = {**_floor("code_reviewer")}
    for cand in cands:
        assert route_policy.effective_role_state(cand, role, [family]) == route_policy.effective_role_state(cand, role, [])

    def run(*policies):
        result = routing.route({"role": role, "candidates": [dict(c) for c in cands], "runs_db": None, "adaptive": False,
                                "preferred_seed": None, "policy": {"floor": floor, "required_capabilities": []},
                                "user_policies": list(policies), "allow_free_models": True})
        return result.get("selected"), [(r["candidate"], r["stage"]) for r in result["rejected"]], result.get("floor_passes")
    assert run(family) == run()
    assert run()[0] is None and run()[2] is None


# ------------------------------------------------------------------ office route policy

def test_the_policy_view_shows_the_family_rule_what_it_means_now_and_the_shipped_pass(tree, home):
    tree("claude-opus-5-6", "claude-opus-5-7", "5.7")
    # The view names the pass only where it does something: under a minimum score the user config sets.
    assert "shipped floor pass" not in "\n".join(routecmd.policy(role="code_reviewer", effective=True).lines)
    path = home / "user" / "config.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({"roles": {"code_reviewer": {"floor": {"min_benchmark_index": MINIMUM}}}}))
    routecmd.change("allow", role="code_reviewer", route="claude/opus-latest@medium")
    routecmd.change("allow", role="code_reviewer", route="pi/opus-latest@low")
    result = routecmd.policy(role="code_reviewer", effective=True)
    text = "\n".join(result.lines)
    assert "family rule claude/opus-latest@medium (user) -> now claude/claude-opus-5-7@medium: allow (user) -> dispatches" in text
    assert "family rule pi/opus-latest@low (user) -> no route now" in text
    assert "no such route" not in text
    rows = {r["route"]: r for r in result.data["effective"]}
    assert "shipped floor pass" in rows["claude/claude-opus-5-7@low"]["dispatch_reason"]
    assert "shipped floor pass" not in rows["claude/claude-opus-5-6@low"]["dispatch_reason"]
    assert "shipped floor pass" not in rows["claude/claude-opus-5-5@low"]["dispatch_reason"]
    [medium, pi] = result.data["family_rules"]
    assert (medium["resolves_to"], medium["dispatches"]) == ("claude/claude-opus-5-7@medium", True)
    assert (pi["resolves_to"], pi["dispatches"]) == (None, False)
    routecmd.change("deny", role="code_reviewer", route="claude/claude-opus-5-7@medium")
    assert "now claude/claude-opus-5-7@medium: deny (user) -> does not dispatch" in "\n".join(
        routecmd.policy(role="code_reviewer", effective=True).lines)


# ------------------------------------------------------------------ reviewer order

def _catalog_candidates(role: str, rules: list[dict]) -> list[dict]:
    out = []
    for row in candidates.catalog_rows():
        harness = row["invocation_harness"]
        # As candidate building does: a route the catalog holds back is a candidate only under the user's allow.
        if row.get("dispatchable") is False and not route_policy.user_allows(
                {**row, "harness": harness, "harness_version": VERSIONS.get(harness, "1.0.0")}, role, [_policy(*rules)]):
            continue
        out.append({**_cand(row["model_id"], row["effort"], harness=harness,
                            capabilities=["review", "vision"]),
                    "invocation_model_id": row.get("invocation_model_id") or row["model_id"],
                    "alias_resolved_to": row.get("alias_resolved_to"),
                    "invocation_source": row.get("invocation_source"),
                    "benchmark_indexes": row.get("benchmark_indexes") or {}, "cost": candidates._cost(row)})
    return out


def _places(role: str, seed: list[dict], rules: list[dict]) -> list[list]:
    """The reviewer order of the seeded places: route until nothing is left, keeping each route a seed entry names,
    as [place, harness, lineage, effort] so a newer generation filling a place reads the same."""
    conf = cfg.load_yaml(cfg.default_config_path())
    # Only the seeded routes are places; routing the rest too would not reorder them.
    left, out = [c for c in _catalog_candidates(role, rules) if routing.preferred_rank(c, seed) is not None], []
    manifest = model_lineages.load()
    while left:
        result = routing.route({"role": role, "candidates": [dict(c) for c in left], "runs_db": None,
                                "preferred_seed": seed, "policy": {
                                    "floor": candidates.role_policy(conf, role)["floor"],
                                    "required_capabilities": ["review"]},
                                "user_policies": [_policy(*rules)], "allow_free_models": True})
        if result["status"] != "selected":
            break
        chosen = result["candidate"]
        model = chosen.get("alias_resolved_to") or chosen["model_id"]
        out.append([routing.preferred_rank(chosen, seed), chosen["harness"], manifest[model]["lineage_key"],
                    chosen["effort"], model])
        left = [c for c in left if routing.candidate_id(c) != result["selected"]]
    return out


def _orders(seed_name: str, *, opus_allow: bool) -> dict:
    out = {}
    conf = cfg.load_yaml(cfg.default_config_path())
    for role in REVIEWERS:
        seed = USER_SEED if seed_name == "user" else candidates.role_policy(conf, role)["preferred_seed"]
        # The routes the user's own list needs an allow for: an added pi row, and Helium (never seeded into use).
        rules = [_rule("pi/gpt-6-luna@high", role), _rule("agy/gemini-helium@high", role)] if seed_name == "user" else []
        if opus_allow and role != "visual_reviewer":
            rules.append(_rule("claude/claude-opus-5-6@low", role))
        out[role] = _places(role, seed, rules)
    return out


@pytest.fixture
def ordering(tree, home, monkeypatch):
    _overlay(home, models=[_pi_row("gpt-6-luna", "high")])
    monkeypatch.setattr(hydrogen_trials, "manual_conformance", lambda *a, **k: None)
    return tree


@pytest.mark.parametrize("seed_name", ["shipped", "user"])
def test_the_reviewer_order_is_the_order_from_before_the_change(ordering, seed_name):
    # Recorded before the change, with the exact Opus allow the docs then asked for. Now no Opus allow is needed.
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))[seed_name]
    now = _orders(seed_name, opus_allow=False)
    assert {role: [p[:4] for p in places] for role, places in now.items()} == expected
    ordering("claude-opus-5-6", "claude-opus-5-7", "5.7")
    ordering("gpt-6-luna", "gpt-7-luna", "7")
    later = _orders(seed_name, opus_allow=False)
    assert {role: [p[:4] for p in places] for role, places in later.items()} == expected
    for role in REVIEWERS:
        moved = {p[1] + " " + p[3]: p[4] for p in later[role]}
        if "claude low" in moved:
            assert moved["claude low"] == "claude-opus-5-7", role
        if "codex high" in moved:
            assert moved["codex high"] == "gpt-7-luna", role
