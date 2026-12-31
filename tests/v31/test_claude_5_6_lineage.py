"""Claude Opus and Sonnet defaults are named by lineage: 5.6 serves claude, pi and hermes, agy stays on 5.5, and a
later generation moves every default with no policy or Python edit. Synthetic routing decisions only."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

import claude_lineage_table as table
from office import (adapters, candidates, config as cfg, executor_slates, model_lineages, paths, planner_eligibility,
                    route_learning, route_policy, routecmd, routing, scoring, shipped_catalog)
from test_issue_1428_intelligence_floor import ENGINEERING_INDEX, _cand, _request

REPO = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "claude_5_5_table.json"
CLAUDE = ("claude-opus-", "claude-sonnet-")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
VERSIONS = {"claude": "2.1.354", "agy": "1.6.1", "codex": "0.170.0"}
REVIEWERS = ("code_reviewer", "plan_reviewer", "integration_reviewer")


def _tree(tmp_path: Path, monkeypatch) -> Path:
    """A private copy of the shipped catalog and config that the runtime reads instead of the checkout."""
    root = tmp_path / "tree"
    for name in ("catalog", "config"):
        shutil.copytree(REPO / name, root / name)
    monkeypatch.setattr(paths, "resources_root", lambda: root)
    monkeypatch.setattr(route_policy, "_hermes_installed", lambda: False)
    return root


def _rewrite_yaml(path: Path, change) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


# ------------------------------------------------------------------ the before/after table

def _moved(model: str, harness: str | None) -> str:
    return model.replace("5-5", "5-6") if harness in ("claude", "pi", "hermes") and model.startswith(CLAUDE) else model


def _moved_route(route: str) -> str:
    harness, rest = route.split("/", 1)
    model, effort = rest.split("@")
    return f"{harness}/{_moved(model, harness)}@{effort}"


def _expected(before: dict, kind: str) -> dict:
    """What 5.5's row becomes once 5.6 exists. A restriction binds both generations. A role-policy row keeps its
    allow only on the generation its harness serves (agy: 5.5, others: 5.6); the other keeps just the denies."""
    out = {}
    for key, code in before.items():
        if "-g@" not in key:
            out[key] = code
            continue
        harness = key.split(" ")[1].split("/")[0]
        for label in ("old", "new"):
            served = label == ("old" if harness == "agy" else "new")
            value = code if kind == "restrictions" or served else code.replace("a", "n")
            if value.strip("n.") :
                out[key.replace("-g@", f"-{label}@")] = value
    return out


# The snapshot also carries later owner changes to the same table (#1774 Helium reviewers, #1852 Opus low at L).
def test_the_resolved_table_is_unchanged_except_that_claude_opus_and_sonnet_moved_to_5_6(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)

    # The table is about this migration, so a generation registered after it is left out.
    def drop_later(data):
        data["generations"] = {m: e for m, e in data["generations"].items()
                               if not (e["lineage_key"] in model_lineages.CLAUDE_SUPERSESSION_LINEAGES
                                       and model_lineages.version_parts(e["generation_version"]) > (5, 6))}
    _rewrite_yaml(root / "catalog" / "lineages.yaml", drop_later)
    monkeypatch.setattr(route_policy, "SEED_ROLE_RULES", route_policy._load_seed_role_rules())
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))
    after = json.loads(json.dumps(table.build({"old": "5-5", "new": "5-6"})))

    slates = json.loads(json.dumps(before["slates"]))
    for rows in (rows for field in slates.values() for rows in field.values()):
        for row in rows:
            row["model_id"] = _moved(row["model_id"], row.get("harness"))
            for key in ("_resolved_routes", "_dispatchable_routes"):
                row[key] = [_moved_route(route) for route in row[key]]
    seeds = {role: [{**e, "model_id": _moved(e["model_id"], e.get("harness"))} for e in entries]
             for role, entries in before["seeds"].items()}
    assert after["slates"] == slates
    assert after["seeds"] == seeds
    states = _expected(before["states"], "states")
    # The one change since the migration: the reviewer rules name Luna by lineage, so 5.6 Luna is bound like 6.
    states |= {f"{role} codex/gpt-5.6-luna@{effort}": "d" * len(table.SIZES)
               for role in ("code_reviewer", "plan_reviewer") for effort in ("xhigh", "max")}
    # Reviewers lost their minimum score on 2026-12-31: integration review names the routes that only it kept out.
    opus = ("medium", "high", "xhigh", "max")
    out = [f"agy/gemini-4-neon@{effort}" for effort in ("medium", "high")]
    out += [f"codex/gpt-6.2-sol@{effort}" for effort in ("low", "medium", "high", "xhigh")] + ["codex/gpt-5.6-sol@none"]
    out += [f"{harness}/{family}{alias}-new@{effort}" for harness in ("claude", "agy", "pi", "hermes")
            for family, efforts in (("opus", opus), ("sonnet", opus[:2])) for alias in ("", "(alias)") for effort in efforts]
    states |= {f"integration_reviewer {route}": "d" * len(table.SIZES) for route in out}
    assert after["states"] == states
    assert after["restrictions"] == _expected(before["restrictions"], "restrictions")


# ------------------------------------------------------------------ gates that bind the new generation

def test_the_catalog_holds_the_5_6_engineering_index_scores_read_on_2026_12_22():
    index = "Artificial Analysis Engineering Index (2026-12-19)"
    scores = {shipped_catalog.key(r): r["benchmark_indexes"][index] for r in shipped_catalog.load()["models"]
              if r["model_id"] in ("claude-opus-5-6", "claude-sonnet-5-6") and r["invocation_harness"] == "claude"
              and index in (r.get("benchmark_indexes") or {})}
    pinned = {"opus": {"low": 63.67, "medium": 64.07, "high": 65.91, "xhigh": 66.93, "max": 69.32},
              "sonnet": {"medium": 53.66, "high": 58.67, "xhigh": 61.47, "max": 63.37}}
    assert scores == {f"claude/claude-{family}-5-6@{effort}": score
                      for family, by_effort in pinned.items() for effort, score in by_effort.items()}


def _claude(model: str, effort: str, score: float | None = 70.0, *, harness: str = "claude", **kwargs) -> dict:
    return _cand(model, effort, score, harness=harness, harness_version=VERSIONS[harness], **kwargs)


@pytest.mark.parametrize("size", ["XS", "S", "M"])
@pytest.mark.parametrize("effort", EFFORTS)
def test_opus_5_6_is_never_an_automatic_executor_below_l(size, effort):
    concrete = _claude("claude-opus-5-6", effort)
    alias = {**_claude("opus", effort), "alias_resolved_to": "claude-opus-5-6"}
    result = routing.route(_request(size, [concrete, alias]))
    assert result["status"] == "no_qualifying_candidate", result
    assert {r["category"] for r in result["rejected"]} <= {"role-deny", "size-model-restriction"}


def test_opus_5_6_low_replaces_medium_as_the_opus_route_at_l():
    # #1852: frontend-heavy tasks only; route_role holds it back from the others.
    result = routing.route(_request("L", [_claude("claude-opus-5-6", "medium"), _claude("claude-opus-5-6", "low")]))
    assert result["selected"] == "claude@2/claude-opus-5-6@low", result


REVIEW_INDEX = "Artificial Analysis Intelligence Index v4.3.2"
MINIMUM = {"index_name": REVIEW_INDEX, "min_score": 31}


def _review(role: str, model: str, effort: str, score: float | None) -> dict:
    cand = _claude(model, effort, capabilities=["review"])
    if score is not None:
        cand["benchmark_indexes"][REVIEW_INDEX] = score
    # Shipped reviewers have no minimum score; a user config may still set one, and these tests do.
    floor = {**cfg.load_yaml(cfg.default_config_path())["roles"]["code_reviewer"]["floor"], "min_benchmark_index": MINIMUM}
    return routing.route(_request("M", [cand], role=role, floor=floor, required=["review"]))


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
@pytest.mark.parametrize("effort", ["medium", "high"])
def test_sonnet_5_6_is_never_a_reviewer(role, effort):
    # With a score that clears the floor, so the role policy alone has to refuse it.
    result = _review(role, "claude-sonnet-5-6", effort, 60.0)
    assert result["status"] == "no_qualifying_candidate", result
    assert {r["category"] for r in result["rejected"]} == {"role-deny"}, result["rejected"]


@pytest.mark.parametrize("role", REVIEWERS)
@pytest.mark.parametrize("effort", EFFORTS)
def test_the_review_floor_never_admits_sonnet_5_6_on_its_published_scores(role, effort):
    result = _review(role, "claude-sonnet-5-6", effort, None)
    assert result["status"] == "no_qualifying_candidate", result


@pytest.mark.parametrize("model,effort", [
    ("claude-opus-5-6", "medium"), ("claude-opus-5-6", "high"), ("claude-opus-5-6", "xhigh"), ("claude-opus-5-6", "max"),
    ("claude-sonnet-5-6", "medium"), ("claude-sonnet-5-6", "high"), ("gpt-6.2-sol", "medium"), ("gpt-6.2-sol", "high"),
    ("gpt-5.6-sol", "none"), ("gemini-4-neon", "medium"), ("gemini-4-neon", "high"),
])
def test_integration_review_denies_by_name_what_only_the_old_minimum_score_kept_out(model, effort):
    harness = "claude" if model.startswith("claude") else "codex" if model.startswith("gpt") else "agy"
    cand = {"harness": harness, "harness_version": VERSIONS[harness], "model_id": model, "effort": effort}
    assert route_policy.effective_role_state(cand, "integration_reviewer", [])["state"] == "deny"


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
def test_the_reviewer_refusals_are_not_vacuous(role):
    result = _review(role, "claude-opus-5-6", "low", 60.0)
    assert result["selected"] == "claude@2/claude-opus-5-6@low", result


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
@pytest.mark.parametrize("harness", ["claude", "agy", "pi", "hermes"])
@pytest.mark.parametrize("effort", ["medium", "high"])
def test_every_harness_denies_sonnet_5_6_review(role, harness, effort):
    cand = {"harness": harness, "harness_version": VERSIONS.get(harness, "1.0.0"), "model_id": "claude-sonnet-5-6",
            "effort": effort}
    assert route_policy.effective_role_state(cand, role, [])["state"] == "deny"


# ------------------------------------------------------------------ predecessor order and failover

def _order(result: dict) -> list[str]:
    return [entry["route"] for entry in result["slate"]] if "slate" in result else [result["selected"]]


def _slate(result: dict) -> list[str]:
    assert result["status"] == "selected", result
    return [e["route"] for e in result["selection_disclosure"]["slate"]]


def test_an_executor_slate_puts_5_5_directly_behind_5_6_even_when_5_5_scores_better():
    older = _claude("claude-sonnet-5-5", "high", money=0.1, wall=1.0)
    newer = _claude("claude-sonnet-5-6", "high", money=9.0, wall=90.0)
    assert _slate(routing.route(_request("M", [older, newer]))) == [
        "claude@2/claude-sonnet-5-6@high", "claude@2/claude-sonnet-5-5@high"]


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer", "planner"])
def test_a_single_choice_role_takes_5_6_over_a_cheaper_5_5(role):
    older = _claude("claude-opus-5-5", "low", capabilities=["review"], wall=1.0)
    newer = _claude("claude-opus-5-6", "low", capabilities=["review"], wall=90.0)
    request = lambda cands: _request("M", cands, role=role, floor={}, required=["review"])
    assert routing.route(request([older, newer]))["selected"] == routing.candidate_id(newer)
    assert routing.route(request([older]))["selected"] == routing.candidate_id(older), "no successor, no move"


def _failover_request(cheap_terra: bool) -> dict:
    terra = _cand("gpt-6.1-terra", "high", 41.0, harness="codex", harness_version=VERSIONS["codex"],
                  money=0.01 if cheap_terra else 20.0, wall=1.0 if cheap_terra else 500.0)
    cands = [_claude("claude-sonnet-5-6", "high", money=1.0, wall=10.0),
             _claude("claude-sonnet-5-5", "high", money=1.0, wall=10.0),
             _claude("claude-sonnet-5-5", "high", harness="agy", money=30.0, wall=900.0), terra]
    wins = {"n_effective": 40, "n_raw": 40, "runs": 40, "successes": 40, "failures": 0, "review_rounds_mean": 0.0,
            "attempts_mean": 1.0, "wall_seconds_median": 1.0, "money_actual_median": 0.01}
    evidence = {"routes": {route_learning.candidate_key(terra): wins}, "pooling": {"prior_strength": 8}} \
        if cheap_terra else None
    return _request("M", cands, preferred_seed=executor_slates.ideal_seed("M"), evidence=evidence)


CHAIN = ["claude@2/claude-sonnet-5-6@high", "claude@2/claude-sonnet-5-5@high", "agy@1/claude-sonnet-5-5@high"]


def test_the_sonnet_harness_failover_reaches_agy_5_5_from_claude_5_6():
    result = routing.route(_failover_request(cheap_terra=False))
    assert _slate(result)[:3] == CHAIN


def test_the_failover_stays_on_the_slate_when_the_predecessor_would_push_it_off():
    assert _slate(routing.route(_failover_request(cheap_terra=True))) == ["codex@0/gpt-6.1-terra@high", *CHAIN]


# ------------------------------------------------------------------ planner check

@pytest.mark.parametrize("effort,gear,listed", [
    ("medium", "L", True), ("high", "L", True), ("low", "L", False),
    ("low", "M", True), ("none", "M", False), ("low", "XS", True),
    ("high", "XL", True), ("medium", "XL", False),
])
def test_the_planner_check_accepts_opus_5_6_where_it_accepted_5_5(effort, gear, listed):
    record = planner_eligibility.check(cfg.load_yaml(cfg.default_config_path()), gear,
                                       f"claude/claude-opus-5-6@{effort}")
    assert record["listed"] is listed, record


# ------------------------------------------------------------------ default selection with no trust grant

@pytest.mark.parametrize("size", ["M", "L"])
def test_sonnet_5_6_high_is_the_claude_default_on_its_probe_alone(env, size, monkeypatch):
    fake_version = adapters.harness_version
    # The shipped allows name claude@2; the fake binary reports 1.0.0.
    monkeypatch.setattr(adapters, "harness_version",
                        lambda a: "2.1.354" if a.get("id") == "claude" else fake_version(a))
    assert not any("claude-sonnet-5-6" in route or "claude-opus-5-6" in route for route in scoring.trust_baseline())
    config, _ = cfg.resolve(env.repo)
    run = {"id": None, "gear": size, "risk": {"size_class": size}}
    decision = candidates.route_role(env.con(), config, run, "executor", probe=False,
                                     exclude={"harness:codex", "harness:agy"})
    assert decision["selected"] == "claude@2/claude-sonnet-5-6@high", decision["rejected"]


# ------------------------------------------------------------------ Opus 5.6 low as a reviewer

# 5.6 has no v4.3.2 score. Shipped reviewers have no minimum score, so it needs none. Under a minimum a user sets, the
# shipped pass for the newest Opus low admits it, and so does a user's exact allow.
OPUS_LOW_IDS = {"claude@2/claude-opus-5-6@low", "claude@2/opus@low"}  # the concrete row and the seeded alias
REVIEW_ROLES = ("code_reviewer", "plan_reviewer")


@pytest.fixture
def claude_2(monkeypatch):
    """The fake claude reports 1.0.0; the shipped rules and a user's allow both name the installed major, claude@2."""
    fake_version = adapters.harness_version
    monkeypatch.setattr(adapters, "harness_version",
                        lambda a: "2.1.354" if a.get("id") == "claude" else fake_version(a))


def _route_reviewer(env, role: str, unavailable=()) -> dict:
    """The real router over the shipped catalog and config plus whatever the test's user config allows."""
    config, _ = cfg.resolve(env.repo)
    run = {"id": None, "gear": "L", "risk": {"size_class": "L"}}
    return candidates.route_role(env.con(), config, run, role, probe=False,
                                 exclude={f"harness:{h}" for h in unavailable})


@pytest.mark.parametrize("role", REVIEW_ROLES)
def test_shipped_reviews_start_on_luna_high_then_opus_5_6_low_without_a_score(env, claude_2, role):
    assert _route_reviewer(env, role)["selected"] == "codex@1/luna@high"
    decision = _route_reviewer(env, role, unavailable=("codex",))
    assert decision["selected"] in OPUS_LOW_IDS, (decision["selected"], decision["rejected"])
    assert "floor_pass" not in decision["selection_disclosure"], "nothing to pass: there is no minimum score"
    assert not [r for r in decision["rejected"] if "benchmark" in r["reason"]], decision["rejected"]


@pytest.mark.parametrize("role", REVIEW_ROLES)
def test_under_a_user_minimum_only_the_floor_pass_admits_opus_5_6_low(env, claude_2, role):
    unavailable = ("codex", "opencode", "agy")
    config, _ = cfg.resolve(env.repo)
    config["roles"][role]["floor"]["min_benchmark_index"] = dict(MINIMUM)

    def route():
        return candidates.route_role(env.con(), config, {"id": None, "gear": "L", "risk": {"size_class": "L"}}, role,
                                     probe=False, exclude={f"harness:{h}" for h in unavailable})
    decision = route()
    assert decision["selected"] in OPUS_LOW_IDS, decision["rejected"]
    assert decision["selection_disclosure"]["floor_pass"] == "anthropic/claude-opus@low"
    del config["roles"][role]["floor"]["newest_generation_passes"]
    decision = route()
    assert decision["selected"] not in OPUS_LOW_IDS, decision["selected"]
    refused = {r["candidate"]: (r["stage"], REVIEW_INDEX in r["reason"]) for r in decision["rejected"]
               if r["candidate"] in OPUS_LOW_IDS}
    assert refused == {rid: (4, True) for rid in OPUS_LOW_IDS}


@pytest.mark.parametrize("role", REVIEW_ROLES)
def test_a_user_allow_admits_opus_5_6_low_only_once_the_seeds_ahead_of_it_are_gone(env, claude_2, role):
    routecmd.change("allow", role=role, route="claude/claude-opus-5-6@low")
    assert _route_reviewer(env, role)["selected"] == "codex@1/luna@high"
    decision = _route_reviewer(env, role, unavailable=("codex",))
    assert decision["selected"] in OPUS_LOW_IDS, (decision["selected"], decision["rejected"])
    chosen = decision["candidate"]
    assert (chosen.get("alias_resolved_to") or chosen["model_id"], chosen["effort"]) == ("claude-opus-5-6", "low")


@pytest.mark.parametrize("role", REVIEW_ROLES)
def test_a_user_allow_ranks_opus_5_6_low_behind_every_seeded_reviewer_ahead_of_it(role):
    # DeepSeek is seeded for plan review only, and only a user's adapter gives opencode the review capability, so
    # the whole seed order is checked on synthetic candidates.
    seed = cfg.load_yaml(cfg.default_config_path())["roles"][role]["preferred_seed"]
    ahead = seed[:[(e["harness"], e["model_id"]) for e in seed].index(("claude", "opus"))]
    assert [e["harness"] for e in ahead] == {"code_reviewer": ["codex"], "plan_reviewer": ["codex", "opencode"]}[role]
    opus = {**_claude("opus", "low", capabilities=["review"]), "alias_resolved_to": "claude-opus-5-6"}
    cands = [opus]
    for entry in ahead:
        cand = _cand(entry["model_id"], entry["effort"], 70.0, harness=entry["harness"], harness_version="1.0.0",
                     capabilities=["review"])
        cand["benchmark_indexes"][REVIEW_INDEX] = 40.0
        cands.append(cand)
    allow = {"role_rules": [{"role": role, "route": "claude/claude-opus-5-6@low", "state": "allow"}],
             "denied": [], "overkill": [], "ceilings": {}, "sources": {"role_rules": "user"}}
    floor = cfg.load_yaml(cfg.default_config_path())["roles"][role]["floor"]
    picked = []
    while cands:
        result = routing.route(_request("L", cands, role=role, floor=floor, required=["review"],
                                        preferred_seed=seed, user_policies=[allow]))
        picked.append(result["selected"].split("/")[0].split("@")[0])
        cands = [c for c in cands if routing.candidate_id(c) != result["selected"]]
    assert picked == [*(e["harness"] for e in ahead), "claude"]


# ------------------------------------------------------------------ the next generation, and unknown lineages

def _register_opus_5_7(root: Path, *, dispatchable: bool = True, release_status: str = "released",
                       efforts: tuple[str, ...] = EFFORTS) -> None:
    """Everything registering a generation takes: a lineages entry and catalog rows. No policy, no Python."""
    catalog = root / "catalog"
    _rewrite_yaml(catalog / "lineages.yaml", lambda data: data["generations"].update({"claude-opus-5-7": {
        **data["generations"]["claude-opus-5-6"], "generation_version": "5.7", "release_status": release_status}}))
    lines = (catalog / "routes.tsv").read_text(encoding="utf-8").splitlines()
    header = lines[0].split("\t")
    new = []
    for line in lines[1:]:
        row = dict(zip(header, line.split("\t")))
        if row["model_id"] == "claude-opus-5-6" and row["effort"] in efforts:
            clone = {k: v.replace("claude-opus-5-6", "claude-opus-5-7") for k, v in row.items()}
            if not dispatchable:
                clone["dispatchable"] = "false"
            new.append("\t".join(clone[k] for k in header))
    (catalog / "routes.tsv").write_text("\n".join([lines[0], *new, *lines[1:]]) + "\n", encoding="utf-8")
    for name in ("benchmarks.tsv", "provenance.yaml"):
        path = catalog / name
        if name == "benchmarks.tsv":
            text = path.read_text(encoding="utf-8")
            extra = [l.replace("claude-opus-5-6", "claude-opus-5-7") for l in text.splitlines()
                     if any(f"claude-opus-5-6@{e}\t" in l for e in efforts)]
            path.write_text("\n".join([text.rstrip("\n"), *extra]) + "\n", encoding="utf-8")
        else:
            def add(data):
                routes = data["rows"]
                routes.update({k.replace("5-6", "5-7"): v for k, v in list(routes.items())
                               if "claude-opus-5-6" in k and k.rsplit("@", 1)[1] in efforts})
            _rewrite_yaml(path, add)


def _opus_defaults(root: Path, monkeypatch) -> dict[str, set[str]]:
    """Every Opus model id the three loaders default to, keyed by harness."""
    monkeypatch.setattr(route_policy, "SEED_ROLE_RULES", route_policy._load_seed_role_rules(root))
    policy = executor_slates.load_policy(root)
    seen: dict[str, set[str]] = {}
    for field in ("executor_preferred", "worker_preferred", "planner_preferred"):
        for row in (row for rows in policy[field].values() for row in rows):
            if row["model_id"].startswith("claude-opus-"):
                seen.setdefault(row["harness"], set()).add(row["model_id"])
    for spec in cfg.load_yaml(cfg.default_config_path())["roles"].values():
        for entry in spec.get("preferred_seed") or ():
            if entry["model_id"].startswith("claude-opus-"):
                seen.setdefault(entry["harness"], set()).add(entry["model_id"])
    for rule in route_policy.SEED_ROLE_RULES:
        harness, rest = rule["route"].split("/", 1)
        if rule["state"] == "allow" and rest.startswith("claude-opus-"):
            seen.setdefault(harness.split("@")[0], set()).add(rest.split("@")[0])
    return seen


def test_a_later_opus_generation_takes_every_opus_default(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)
    assert _opus_defaults(root, monkeypatch) == {"claude": {"claude-opus-5-6"}, "agy": {"claude-opus-5-5"}}
    _register_opus_5_7(root)
    assert _opus_defaults(root, monkeypatch) == {"claude": {"claude-opus-5-7"}, "agy": {"claude-opus-5-5"}}
    denied = {r["route"] for r in route_policy.SEED_ROLE_RULES if r["state"] == "deny" and r["role"] == "code_reviewer"}
    assert {f"claude@2/claude-opus-{v}@high" for v in ("5-5", "5-6", "5-7")} <= denied
    restricted = {r["model_id"] for r in executor_slates.load_policy(root)["model_restrictions"]}
    assert {"claude-opus-5-5", "claude-opus-5-6", "claude-opus-5-7"} <= restricted
    opus = next(r for r in candidates.catalog_rows()
                if r["model_id"] == "opus" and r["invocation_harness"] == "claude" and r["effort"] == "low")
    assert opus["alias_resolved_to"] == "claude-opus-5-7"


def test_a_generation_with_no_dispatchable_route_does_not_take_the_defaults(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)
    _register_opus_5_7(root, dispatchable=False)
    assert _opus_defaults(root, monkeypatch)["claude"] == {"claude-opus-5-6"}


def test_an_unreleased_generation_takes_no_default_but_is_still_bound(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)
    _register_opus_5_7(root, release_status="preview")
    assert _opus_defaults(root, monkeypatch) == {"claude": {"claude-opus-5-6"}, "agy": {"claude-opus-5-5"}}
    denied = {r["route"] for r in route_policy.SEED_ROLE_RULES if r["state"] == "deny" and r["role"] == "code_reviewer"}
    assert "claude@2/claude-opus-5-7@high" in denied
    assert "claude-opus-5-7" in {r["model_id"] for r in executor_slates.load_policy(root)["model_restrictions"]}


def test_a_generation_registered_at_one_effort_takes_only_that_effort(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)
    _register_opus_5_7(root, efforts=("low",))
    monkeypatch.setattr(route_policy, "SEED_ROLE_RULES", route_policy._load_seed_role_rules(root))
    planner = executor_slates.load_policy(root)["planner_preferred"]
    assert [planner[size][0]["model_id"] for size in ("M", "L", "XL")] == [
        "claude-opus-5-7", "claude-opus-5-6", "claude-opus-5-6"]
    allowed = {r["route"] for r in route_policy.SEED_ROLE_RULES if r["state"] == "allow"}
    assert {"claude@2/claude-opus-5-7@low", "claude@2/claude-opus-5-6@high"} <= allowed
    assert not {"claude@2/claude-opus-5-7@medium", "claude@2/claude-opus-5-7@high"} & allowed
    seed = cfg.load_yaml(cfg.default_config_path())["roles"]["visual_reviewer"]["preferred_seed"]
    assert {"model_id": "claude-opus-5-7", "harness": "claude", "effort": "low"} in seed


def test_a_generation_with_no_catalog_rows_is_bound_but_takes_no_default(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)
    _register_opus_5_7(root, efforts=())
    assert _opus_defaults(root, monkeypatch)["claude"] == {"claude-opus-5-6"}
    assert "claude-opus-5-7" in {r["model_id"] for r in executor_slates.load_policy(root)["model_restrictions"]}


def test_an_unknown_lineage_fails_closed_in_every_loader(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)
    for path in (root / "catalog" / "executor-policy.yaml", root / "catalog" / "role-policy.yaml",
                 root / "config" / "config.default.yaml"):
        path.write_text(path.read_text(encoding="utf-8").replace("anthropic/claude-opus", "anthropic/claude-nope"),
                        encoding="utf-8")
    with pytest.raises(executor_slates.ExecutorPolicyError, match="unknown model lineage"):
        executor_slates.load_policy(root)
    with pytest.raises(model_lineages.LineageError, match="unknown model lineage"):
        route_policy._load_seed_role_rules(root)
    with pytest.raises(model_lineages.LineageError, match="unknown model lineage"):
        cfg.load_yaml(cfg.default_config_path())


def test_a_restriction_on_an_unknown_lineage_fails_closed(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)
    _rewrite_yaml(root / "catalog" / "executor-policy.yaml",
                  lambda data: data["model_restrictions"][0].update(model_id="anthropic/claude-nope"))
    with pytest.raises(executor_slates.ExecutorPolicyError, match="unknown model lineage"):
        executor_slates.load_policy(root)


def test_a_preference_on_a_harness_that_serves_no_generation_fails_closed(tmp_path, monkeypatch):
    root = _tree(tmp_path, monkeypatch)
    _rewrite_yaml(root / "catalog" / "executor-policy.yaml",
                  lambda data: data["planner_preferred"]["M"][0].update(harness="codex"))
    with pytest.raises(executor_slates.ExecutorPolicyError, match="served by codex"):
        executor_slates.load_policy(root)
