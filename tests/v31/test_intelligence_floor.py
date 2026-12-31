"""Role floors gate on intelligence, aliases carry scores, and seeds can vary by size (#183)."""
from office import shipped_catalog, candidates, config, model_lineages, paths, scoring

INDEX = "Artificial Analysis Intelligence Index v4.3.2"
EI = "Artificial Analysis Engineering Index (2026-12-19)"


def _seed_rows():
    return {m["model_id"]: m for m in shipped_catalog.load()["models"]
            if m["model_id"] in {"sonnet", "opus", "astra", "luna"}}


def test_aliases_invoke_latest_and_carry_scores():
    rows = _seed_rows()
    assert rows["opus"]["invocation_model_id"] == "claude-opus-5-5"
    assert rows["luna"]["invocation_model_id"] == "gpt-6-luna"
    for row in rows.values():
        assert INDEX in row["benchmark_indexes"], row["model_id"]


def test_executor_and_reviewer_floors_use_intelligence():
    roles = config.load_yaml(config.default_config_path())["roles"]
    assert roles["executor"]["floor"]["min_effort"] == "none"
    assert roles["executor"]["floor"]["min_benchmark_index"] == {"index_name": EI, "min_score": 27}
    # Decided 2026-12-31: reviewers have no minimum score. The source rule stays.
    for role in ("plan_reviewer", "code_reviewer"):
        assert "min_benchmark_index" not in roles[role]["floor"]
        assert roles[role]["floor"]["allowed_sources"] == ["local-evidence:", "documented:"]


def test_low_effort_high_intelligence_passes_executor_floor():
    floor = config.load_yaml(config.default_config_path())["roles"]["executor"]["floor"]
    ok, _ = scoring.evaluate_capability_floor(
        {"effort": "low", "benchmark_indexes": {EI: 42}, "invocation_source": "documented: x"}, floor)
    assert ok
    ok, reason = scoring.evaluate_capability_floor(
        {"effort": "xhigh", "benchmark_indexes": {EI: 24, INDEX: 99}, "invocation_source": "documented: x"}, floor)
    assert not ok


def test_seed_by_size_overrides_default_seed():
    xl = [{"model_id": "claude-opus-5-5", "effort": "low"}]
    base = [{"model_id": "gemini-3.8-flash", "effort": "medium"}]
    policy = {"preferred_seed": base, "preferred_seed_by_size": {"XL": xl}}
    assert candidates._preferred_seed(policy, {"risk": {"size_class": "XL"}}) == xl
    assert candidates._preferred_seed(policy, {"risk": {"size_class": "L"}}) == base
    assert candidates._preferred_seed(policy, {"risk": {}}) == base
    assert candidates._preferred_seed({"preferred_seed": base}, {"risk": {"size_class": "XL"}}) == base


def test_agy_is_a_builder_and_gemini_low_is_trusted():
    agy = config.load_yaml(paths.resources_root() / "adapters" / "seed" / "agy.yaml")
    assert "builder" in agy["capabilities"]
    assert scoring.trust_baseline()["agy@1/gemini-3.8-flash@low"] == "proven"


def test_named_alias_waits_for_explicit_release_evidence():
    alias = {"model_id": "opus", "alias_family": r"^claude-opus-(?P<version>\d+(?:-\d+)*)$",
             "invocation_harness": "claude", "invocation_model_id": "claude-opus-5-5",
             "invocation_source": "documented: alias", "effort": "low", "benchmark_indexes": {}}
    rows = [alias,
            {"model_id": "claude-opus-5-5", "invocation_harness": "claude", "effort": "low",
             "invocation_source": "documented: x", "benchmark_indexes": {INDEX: 42}},
            {"model_id": "claude-opus-6", "invocation_harness": "claude", "effort": "low", "dispatchable": False,
             "invocation_source": "unverified: new", "benchmark_indexes": {INDEX: 60}},
            {"model_id": "claude-opus-6", "invocation_harness": "claude", "effort": "high",
             "invocation_source": "documented: x", "benchmark_indexes": {INDEX: 70}}]
    # The number 6 in a regex match is not verified release provenance.
    # The unclassified candidate must not displace the released 5.5.
    resolved = candidates.resolve_aliases(rows)
    assert resolved[0]["alias_resolved_to"] == "claude-opus-5-5"
    assert resolved[0]["benchmark_indexes"] == {INDEX: 42}
    assert "invocation_model_id" not in resolved[0]  # no proven concrete slug in fixture
    assert not any(r["model_id"] == "opus" and r["effort"] == "high" for r in resolved)
    # Without a classified concrete generation, retain the seed alias unchanged.
    assert candidates.resolve_aliases([alias])[0]["invocation_model_id"] == "claude-opus-5-5"

    # Only a reviewed explicit release record may advance the alias; even then,
    # unverified effort variants must remain technically non-dispatchable.
    reviewed = {**model_lineages.load(), "claude-opus-6": {
        "lineage_key": "anthropic/claude-opus", "generation_version": "6",
        "release_status": "released", "provenance": "reviewed-test-fixture",
    }}
    reviewed_rows = [dict(r) for r in rows]
    reviewed_rows[2]["invocation_model_id"] = "claude-opus-6"
    after_review = candidates.resolve_aliases(reviewed_rows, manifest=reviewed)
    assert after_review[0]["alias_resolved_to"] == "claude-opus-6"
    assert after_review[0]["invocation_model_id"] == "claude-opus-6"
    assert after_review[0]["benchmark_indexes"] == {INDEX: 60}
    assert after_review[0]["dispatchable"] is False
