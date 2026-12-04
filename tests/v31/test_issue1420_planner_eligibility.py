"""#1420: planner eligibility by model + effort, never harness, decided at `office start`."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil

import pytest

from conftest import PLAN_ONE
from office import config as cfg
from office import hermes_access, route_policy
from office.state import Refused, Usage

HERMES_OPUS = "hermes/anthropic:claude-opus-5-5@medium"
OPUS_LOW = "claude/claude-opus-5-5@low"
GOAL = "eligibility goal"


def _config(**overrides) -> dict:
    out = copy.deepcopy(cfg.load_yaml(cfg.default_config_path()))
    for dotted, value in overrides.items():
        node = out
        *parents, leaf = dotted.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return out


def _user_config(text: str) -> None:
    Path(os.environ["OFFICE_USER_CONFIG"]).write_text(text)


def _runs(env) -> str:
    return env.office("list", "--all")[1]


def _inspect(env) -> str:
    code, out = env.office("inspect", "run")
    assert code == 0, out
    return out


def _latest_started_eligibility(env) -> dict:
    with env.con() as con:
        row = con.execute(
            "SELECT payload_json FROM events WHERE kind='run.started' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    return json.loads(row["payload_json"])["planner_eligibility"]


@pytest.mark.parametrize("orchestrator,gear,listed", [
    ("hermes/anthropic:claude-opus-5-5@medium", "L", True),
    ("hermes/claude-opus-5-5@medium", "L", True),
    ("claude/opus@medium", "L", True),
    ("claude/claude-opus-5-5@high", "L", True),      # above the listed effort
    ("claude/claude-opus-5-5@low", "L", False),      # below the listed effort
    ("codex/gpt-6-astra@medium", "L", True),
    ("claude/opus@low", "M", True),
    ("claude/opus@none", "M", False),
    ("claude/opus@low", "S", True),                  # XS and S read the M table
    ("claude/opus@low", "XS", True),
    ("claude/opus@none", "S", False),
    ("claude/opus@none", "XS", False),
    ("claude/opus@medium", "XL", False),             # XL asks for high
    ("claude/opus@high", "XL", True),
    ("claude/opus@xhigh", "XL", True),
    ("claude/opus@max", "L", True),
    ("claude/opus@high", "greenfield", True),        # greenfield reads the XL table
    ("claude/opus@medium", "greenfield", False),
])
def test_check_compares_canonical_model_and_effort_never_harness(orchestrator, gear, listed):
    from office import planner_eligibility
    record = planner_eligibility.check(_config(), gear, orchestrator)
    assert record["listed"] is listed, record
    if listed:
        assert record["matched"] and "planner table" in record["matched"]
    else:
        assert record["reason"]


def test_one_model_resolves_to_one_canonical_id_across_harnesses():
    from office import planner_eligibility
    spellings = ["hermes/anthropic:claude-opus-5-5@medium", "hermes/claude-opus-5-5@medium",
                 "claude/opus@medium", "claude/claude-opus-5-5@medium"]
    found = {planner_eligibility.check(_config(), "L", s)["canonical_model"] for s in spellings}
    assert found == {"claude-opus-5-5"}
    # Concrete invocation_model_id slugs map back to the concrete model_id, never an effort-suffixed slug;
    # resolved aliases (claude/sonnet) map to the newest active generation.
    assert planner_eligibility.canonical_model("gemini-4-argon-medium") == "gemini-4-argon"
    assert planner_eligibility.canonical_model("gemini-3.8-flash-medium") == "gemini-3.8-flash"
    assert planner_eligibility.canonical_model("sonnet") == "claude-sonnet-5-5"
    assert planner_eligibility.canonical_model("") is None
    argon_slug = planner_eligibility.check(_config(), "L", "agy/gemini-4-argon-medium@medium")
    assert argon_slug["canonical_model"] == "gemini-4-argon" and argon_slug["listed"] is True
    retired_slug = planner_eligibility.check(_config(), "L", "agy/gemini-3.8-flash-medium@medium")
    assert retired_slug["listed"] is False and "denied" in retired_slug["reason"]
    # Unresolved alias rows before resolved alias rows still resolve to alias_resolved_to
    synthetic_rows = [
        {"model_id": "opus", "invocation_model_id": "claude-opus-4-0", "alias_family": "opus"},
        {"model_id": "opus", "invocation_model_id": "claude-opus-5-5", "alias_family": "opus",
         "alias_resolved_to": "claude-opus-5-5"},
    ]
    assert planner_eligibility.canonical_model("opus", synthetic_rows) == "claude-opus-5-5"


def test_hermes_provider_probe_never_denies_planner_eligibility(monkeypatch):
    from office import planner_eligibility
    route_policy.reset_provider_cache()
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/hermes" if cmd == "hermes" else real_which(cmd))
    monkeypatch.setattr(hermes_access, "reachable_providers", set)
    try:
        rec = planner_eligibility.check(_config(), "L", HERMES_OPUS)
        assert rec["listed"] is True, rec
    finally:
        route_policy.reset_provider_cache()


def test_user_catalog_overlay_model_is_recognized(tmp_path, monkeypatch):
    from office import planner_eligibility
    catalog_path = tmp_path / "catalog.yaml"
    catalog_path.write_text("kind: user-catalog-overlay\nmodels:\n"
                            "  - {model_id: custom-planner-1, invocation_harness: claude, effort: medium, "
                            "invocation_model_id: custom-planner-1}\n")
    monkeypatch.setenv("OFFICE_USER_CATALOG", str(catalog_path))
    cfg_allow = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "claude/custom-planner-1@medium", "state": "allow"}]})
    rec = planner_eligibility.check(cfg_allow, "L", "hermes/custom-planner-1@medium")
    assert rec["canonical_model"] == "custom-planner-1" and rec["listed"] is True
    assert "claude/custom-planner-1@medium" in rec["accepted"]


def test_unparseable_orchestrator_and_unknown_model_never_crash():
    from office import planner_eligibility
    for bad in ("opus", "claude/opus", "claude/opus@", "claude/opus@turbo", "@medium", ""):
        with pytest.raises(ValueError, match="<harness>/<model>@<effort>"):
            planner_eligibility.parse_orchestrator(bad)
    record = planner_eligibility.check(_config(), "L", "hermes/not-a-model@high")
    assert record["listed"] is False and "not in the catalog" in record["reason"]


def test_user_preference_adds_an_entry_and_the_shipped_default_does_not():
    from office import planner_eligibility
    config = _config()
    assert planner_eligibility.check(config, "L", "hermes/gpt-6-astra@low")["listed"] is False
    pref = _config(**{"roles.planner.preferred_seed": [
        {"harness": "codex", "model_id": "gpt-6-astra", "effort": "low"}]})
    record = planner_eligibility.check(pref, "L", "hermes/gpt-6-astra@low")
    assert record["listed"] is True and "planner preference" in record["matched"], record
    assert "codex/gpt-6-astra@low" in record["accepted"], record["accepted"]
    # the preference names an effort: neither a lower nor a higher non-table effort is made eligible
    assert planner_eligibility.check(pref, "L", "hermes/gpt-6-astra@none")["listed"] is False
    higher = planner_eligibility.check(pref, "XL", "hermes/gpt-6-astra@medium")
    assert higher["listed"] is False and "codex/gpt-6-astra@low" in higher["accepted"]
    # Non-string model_id in unvalidated YAML seed never crashes _bare/_seed_policy
    non_str_seed = _config(**{"roles.planner.preferred_seed": [{"model_id": 123, "effort": "low"}]})
    assert planner_eligibility.check(non_str_seed, "L", "claude/opus@medium")["listed"] is True
    # a harness-less model@effort preference also qualifies and appears in accepted
    no_harness = _config(**{"roles.planner.preferred_seed": [
        {"model_id": "gpt-6-astra", "effort": "low"}]})
    nh_rec = planner_eligibility.check(no_harness, "L", "hermes/gpt-6-astra@low")
    assert nh_rec["listed"] is True and "gpt-6-astra@low" in nh_rec["accepted"], nh_rec
    # alias in preferred_seed and alias / invocation slug in role_rules allow normalize to canonical
    alias_seed = _config(**{"roles.planner.preferred_seed": [
        {"harness": "codex", "model_id": "astra", "effort": "low"}]})
    assert planner_eligibility.check(alias_seed, "L", "hermes/gpt-6-astra@low")["listed"] is True
    alias_allow = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "claude/opus@low", "state": "allow"},
        {"role": "planner", "route": "agy/gemini-4-argon-medium@low", "state": "allow"}]})
    assert planner_eligibility.check(alias_allow, "L", "hermes/claude-opus-5-5@low")["listed"] is True
    assert planner_eligibility.check(alias_allow, "L", "hermes/gemini-4-argon@low")["listed"] is True


def test_canonical_major_and_wildcard_allows_in_accepted_and_eligibility():
    from office import planner_eligibility
    canon = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "codex@0/gpt-6-astra@low", "state": "allow"}]})
    canon_rec = planner_eligibility.check(canon, "L", "hermes/gpt-6-astra@low")
    assert canon_rec["listed"] is True and "codex@0/gpt-6-astra@low" in canon_rec["accepted"], canon_rec

    harness_allow = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "harness:codex", "state": "allow", "wildcard": True}]})
    ha_rec = planner_eligibility.check(harness_allow, "XL", "hermes/gpt-6-astra@none")
    assert ha_rec["listed"] is True and "harness:codex" in ha_rec["accepted"], ha_rec

    harness_partial_deny = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "harness:codex", "state": "allow", "wildcard": True},
        {"role": "planner", "route": "gpt-6-astra", "state": "deny", "wildcard": True}]})
    hpd_rec = planner_eligibility.check(harness_partial_deny, "XL", "hermes/gpt-6-astra@none")
    assert hpd_rec["listed"] is False and "harness:codex" in hpd_rec["accepted"], hpd_rec

    harness_all_denied = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "harness:kilo", "state": "allow", "wildcard": True},
        {"role": "planner", "route": "step-5-preview-free", "state": "deny", "wildcard": True}]})
    had_rec = planner_eligibility.check(harness_all_denied, "XL", "hermes/step-5-preview-free@high")
    assert had_rec["listed"] is False and "harness:kilo" not in had_rec["accepted"], had_rec

    unknown_harness = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "harness:nonexistent", "state": "allow", "wildcard": True}]})
    assert "harness:nonexistent" not in planner_eligibility.check(unknown_harness, "L", OPUS_LOW)["accepted"]

    # Size-scoped harness allow never leaks into accepted on another gear even when one of its models is allowed
    scoped_harness = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "harness:claude", "state": "allow", "wildcard": True, "sizes": ["XL"]},
        {"role": "planner", "route": "claude/claude-opus-5-5@low", "state": "allow"}]})
    sh_l = planner_eligibility.check(scoped_harness, "L", "claude/claude-haiku-5-5@high")
    assert sh_l["listed"] is False and "harness:claude" not in sh_l["accepted"], sh_l
    sh_xl = planner_eligibility.check(scoped_harness, "XL", "claude/claude-haiku-5-5@high")
    assert sh_xl["listed"] is True and "harness:claude" in sh_xl["accepted"], sh_xl

    # More-specific planner harness deny cancels wildcard * harness allow without blocking model rules
    cancelled_harness = _config(**{"routing.user_policy.role_rules": [
        {"role": "*", "route": "harness:codex", "state": "allow", "wildcard": True},
        {"role": "planner", "route": "harness:codex", "state": "deny", "wildcard": True}]})
    ch_rec = planner_eligibility.check(cancelled_harness, "XL", "hermes/gpt-6-astra@none")
    assert ch_rec["listed"] is False and "harness:codex" not in ch_rec["accepted"], ch_rec
    assert planner_eligibility.check(cancelled_harness, "L", "codex/gpt-6-astra@medium")["listed"] is True

    wild = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "gpt-6-astra", "state": "allow", "wildcard": True}]})
    wild_rec = planner_eligibility.check(wild, "L", "hermes/gpt-6-astra@none")
    assert wild_rec["listed"] is True and "gpt-6-astra" in wild_rec["accepted"], wild_rec

    wild_partial = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "codex/gpt-6-astra", "state": "allow", "wildcard": True},
        {"role": "planner", "route": "codex/gpt-6-astra@low", "state": "deny"}]})
    wp_rec = planner_eligibility.check(wild_partial, "L", "hermes/gpt-6-astra@low")
    assert wp_rec["listed"] is False
    assert "codex/gpt-6-astra" not in wp_rec["accepted"] and "codex/gpt-6-astra@low" not in wp_rec["accepted"]
    assert "codex/gpt-6-astra@none" in wp_rec["accepted"], wp_rec["accepted"]

    wild_denied = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "gpt-6-astra", "state": "allow", "wildcard": True},
            {"role": "planner", "route": "gpt-6-astra", "state": "deny", "wildcard": True}]})
    wd_rec = planner_eligibility.check(wild_denied, "L", "hermes/gpt-6-astra@low")
    assert wd_rec["listed"] is False and "gpt-6-astra" not in wd_rec["accepted"], wd_rec


def test_planner_role_allow_adds_an_entry_and_deny_removes_one():
    from office import planner_eligibility
    allow = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "codex/gpt-6-astra@low", "state": "allow"}]})
    record = planner_eligibility.check(allow, "L", "hermes/gpt-6-astra@low")
    assert record["listed"] is True and "planner-role allow" in record["matched"], record
    # exact-effort allow does not admit lower or higher non-table efforts
    assert planner_eligibility.check(allow, "XL", "hermes/gpt-6-astra@none")["listed"] is False
    assert planner_eligibility.check(allow, "XL", "hermes/gpt-6-astra@medium")["listed"] is False
    # an allow for another role adds nothing
    other = _config(**{"routing.user_policy.role_rules": [
        {"role": "executor", "route": "codex/gpt-6-astra@low", "state": "allow"}]})
    assert planner_eligibility.check(other, "L", "hermes/gpt-6-astra@low")["listed"] is False
    deny = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "claude/claude-opus-5-5@medium", "state": "deny"}]})
    record = planner_eligibility.check(deny, "L", HERMES_OPUS)
    assert record["listed"] is False and "denied for the planner role" in record["reason"], record
    # a deny matches the orchestrator's own model+effort only
    assert planner_eligibility.check(deny, "L", "hermes/claude-opus-5-5@high")["listed"] is True

    # harness-only denies never block model+effort eligibility across harnesses
    harness_deny = _config(**{
        "routing.user_policy.denied_models": ["harness:hermes"],
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "harness:agy", "state": "deny", "wildcard": True}]})
    hd_rec = planner_eligibility.check(harness_deny, "L", "claude/opus@medium")
    assert hd_rec["listed"] is True and "claude-opus-5-5@medium or higher" in hd_rec["accepted"], hd_rec
    assert planner_eligibility.check(harness_deny, "L", HERMES_OPUS)["listed"] is True

    # exact allow beats a broader wildcard deny regardless of catalog harness
    exact_beats_wild = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "claude-opus-5-5", "state": "deny", "wildcard": True},
            {"role": "planner", "route": "claude/claude-opus-5-5@medium", "state": "allow"}]})
    assert planner_eligibility.check(exact_beats_wild, "L", "claude/opus@medium")["listed"] is True
    ebw_high = planner_eligibility.check(exact_beats_wild, "L", "hermes/claude-opus-5-5@high")
    assert ebw_high["listed"] is False
    assert [e for e in ebw_high["accepted"] if e.startswith("claude-opus-5-5@")] == ["claude-opus-5-5@medium"]

    # alias and invocation_model_id spellings in denies/denied_models match canonical routes
    alias_deny = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "hermes/opus@medium", "state": "deny"}],
        "routing.user_policy.denied_models": ["hermes/gemini-4-argon-medium@medium"]})
    assert planner_eligibility.check(alias_deny, "L", HERMES_OPUS)["listed"] is False
    assert planner_eligibility.check(alias_deny, "L", "agy/gemini-4-argon@medium")["listed"] is False


def test_a_deny_beats_a_user_preference_and_an_allow():
    from office import planner_eligibility
    both = _config(**{
        "roles.planner.preferred_seed": [{"harness": "claude", "model_id": "claude-opus-5-5", "effort": "low"}],
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "claude/claude-opus-5-5@low", "state": "allow"},
            {"role": "planner", "route": "hermes/claude-opus-5-5@low", "state": "deny"}]})
    record = planner_eligibility.check(both, "L", "claude/claude-opus-5-5@low")
    assert record["listed"] is False
    assert not any("claude-opus-5-5@low" in entry for entry in record["accepted"]), record["accepted"]
    assert "claude-opus-5-5@medium or higher" in record["accepted"]

    # denied_models also outranks roles.planner.preferred_seed
    denied_seed = _config(**{
        "roles.planner.preferred_seed": [
            {"harness": "codex", "model_id": "gpt-6-astra", "effort": "low"},
            {"harness": "claude", "model_id": "claude-opus-5-5", "effort": "low"}],
        "routing.user_policy.denied_models": ["gpt-6-astra", "claude-opus-5-5"]})
    assert planner_eligibility.check(denied_seed, "L", "hermes/gpt-6-astra@low")["listed"] is False
    assert planner_eligibility.check(denied_seed, "L", "claude/claude-opus-5-5@low")["listed"] is False


def test_gear_scoped_deny_and_allow_filter_accepted_list():
    from office import planner_eligibility
    scoped_deny = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "claude/claude-opus-5-5@low", "state": "deny", "sizes": ["M"]}]})
    m_rec = planner_eligibility.check(scoped_deny, "M", "claude/opus@low")
    s_rec = planner_eligibility.check(scoped_deny, "S", "claude/opus@low")
    assert m_rec["listed"] is False
    assert all("claude-opus-5-5@low" not in e for e in m_rec["accepted"]), m_rec["accepted"]
    assert "claude-opus-5-5@medium or higher" in m_rec["accepted"], m_rec["accepted"]
    assert s_rec["listed"] is True and "claude-opus-5-5@low or higher" in s_rec["accepted"], s_rec["accepted"]

    scoped_wild_deny = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "claude-opus-5-5", "state": "deny", "wildcard": True, "sizes": ["M"]}]})
    mw_rec = planner_eligibility.check(scoped_wild_deny, "M", "claude/opus@low")
    sw_rec = planner_eligibility.check(scoped_wild_deny, "S", "claude/opus@low")
    assert mw_rec["listed"] is False and all("claude-opus-5-5" not in e for e in mw_rec["accepted"]), mw_rec["accepted"]
    assert sw_rec["listed"] is True and "claude-opus-5-5@low or higher" in sw_rec["accepted"], sw_rec["accepted"]

    scoped_allow = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "codex/gpt-6-astra@low", "state": "allow", "sizes": ["XL"]}]})
    l_rec = planner_eligibility.check(scoped_allow, "L", "codex/gpt-6-astra@low")
    gf_rec = planner_eligibility.check(scoped_allow, "greenfield", "codex/gpt-6-astra@low")
    assert l_rec["listed"] is False and "codex/gpt-6-astra@low" not in l_rec["accepted"], l_rec["accepted"]
    assert gf_rec["listed"] is True and "codex/gpt-6-astra@low" in gf_rec["accepted"], gf_rec["accepted"]

    all_denied = _config(**{
        "routing.user_policy.denied_models": ["claude-opus-5-5", "gpt-6-astra", "gemini-4-argon"]})
    empty_rec = planner_eligibility.check(all_denied, "L", "hermes/claude-opus-5-5@medium")
    assert empty_rec["listed"] is False and empty_rec["accepted"] == [], empty_rec["accepted"]


def test_undeclared_resolve_and_describe_unit_contracts():
    from office import planner_eligibility
    und = planner_eligibility.undeclared()
    assert und == {"declared": False, "listed": None}
    assert planner_eligibility.describe(None) is None
    assert planner_eligibility.describe(und) == "planner eligibility: no --orchestrator declared (not checked)"

    listed_rec = planner_eligibility.check(_config(), "L", HERMES_OPUS)
    assert planner_eligibility.resolve(listed_rec, None, None) == ("inline", [])
    with pytest.raises(Refused) as ref_listed:
        planner_eligibility.resolve(listed_rec, "dedicated", "use one")
    assert ref_listed.value.category == "planner-listed"
    assert "listed: yes" in planner_eligibility.describe(listed_rec)

    unlisted_rec = planner_eligibility.check(_config(), "L", OPUS_LOW)
    with pytest.raises(Refused) as ref_consent:
        planner_eligibility.resolve(unlisted_rec, "inline", "   ")
    assert ref_consent.value.category == "planner-consent"
    assert planner_eligibility.resolve(unlisted_rec, "inline", "  you plan  ") == ("inline", [])
    assert planner_eligibility.resolve(unlisted_rec, "dedicated", "use planner") == ("dedicated", [])
    unlisted_desc = planner_eligibility.describe({**unlisted_rec, "quote": "use planner", "planner": "dedicated"})
    assert "listed: no" in unlisted_desc and '"use planner" -> dedicated' in unlisted_desc

    with pytest.raises(Usage) as u_quote:
        planner_eligibility.resolve(und, None, "orphan quote")
    assert u_quote.value.category == "quote-without-planner"
    with pytest.raises(Usage) as u_ded:
        planner_eligibility.resolve(und, "dedicated", "   ")
    assert u_ded.value.category == "planner-quote"
    mode, notices = planner_eligibility.resolve(und, None, None, preset_dedicated=True)
    assert mode == "inline" and len(notices) == 2 and "dedicated_planner is ignored" in notices[1]
    listed = planner_eligibility.check(_config(), "L", "hermes/claude-opus-5-5@medium")
    assert listed["listed"] is True, listed
    mode, notices = planner_eligibility.resolve(listed, None, None, preset_dedicated=True)
    assert mode == "inline" and notices == [planner_eligibility.PRESET_IGNORED_NOTICE]
    assert planner_eligibility.resolve(listed, None, None) == ("inline", [])


def test_listed_hermes_opus_plans_inline_and_a_dedicated_planner_is_refused(env):
    board_log = env.tmp / "board-calls-listed.log"
    board_bin = env.tmp / "herdr-projects-listed"
    board_bin.write_text(
        f"#!/bin/sh\nprintf 'CALL:%s\\n' \"$*\" >> {str(board_log)!r}\n"
        'echo \'{"id":"CARD-1","cards":[{"id":"CARD-1","key":"CARD-1"}]}\'\n'
    )
    board_bin.chmod(0o755)
    board_env = {"HERDR_PROJECTS_BIN": str(board_bin)}

    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", HERMES_OPUS, env=board_env)
    assert code == 0 and "plan inline" in out and "planner P1" not in out, out
    assert board_log.exists(), "board CLI should run on accepted start"
    shown = _inspect(env)
    assert "planner inline" in shown and "listed: yes" in shown and "claude-opus-5-5@medium" in shown, shown
    pe = _latest_started_eligibility(env)
    assert pe["declared"] is True and pe["listed"] is True and pe["planner"] == "inline" and "quote" not in pe, pe

    dirs = lambda: sorted(str(p) for p in env.tmp.rglob("*") if p.is_dir())  # noqa: E731
    tree = dirs()
    before_refusal = board_log.read_text()
    code, out = env.office("start", "second goal", "--gear", "L", "--orchestrator", HERMES_OPUS,
                           "--planner", "dedicated", "--quote", "use a planner", env=board_env)
    assert code == 4 and "planner-listed" in out and "claude-opus-5-5@medium (gear L planner table)" in out, out
    assert dirs() == tree
    assert board_log.read_text() == before_refusal
    assert "second goal" not in _runs(env)


def test_listed_claude_opus_orchestrator_behaves_as_before(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "claude/opus@medium")
    assert code == 0 and "plan inline" in out and "planner-consent" not in out, out
    assert "declare --orchestrator" not in out


def test_unlisted_orchestrator_is_refused_with_no_run_then_consent_decides(env):
    env.trust()
    env.script(planner=[{"plan": PLAN_ONE, "submit": True}], plan_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    board_log = env.tmp / "board-calls-consent.log"
    board_bin = env.tmp / "herdr-projects-consent"
    board_bin.write_text(
        f"#!/bin/sh\necho \"$*\" >> {str(board_log)!r}\n"
        'echo \'{"id":"CARD-2","cards":[{"id":"CARD-2","key":"CARD-2"}]}\'\n'
    )
    board_bin.chmod(0o755)
    board_env = {"HERDR_PROJECTS_BIN": str(board_bin)}

    before = _runs(env)
    dirs = lambda: sorted(str(p) for p in env.tmp.rglob("*") if p.is_dir())  # noqa: E731 - run, plan and state dirs
    tree = dirs()
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW, env=board_env)
    assert code == 4 and "planner-consent" in out, out
    assert dirs() == tree and not board_log.exists()
    assert "claude-opus-5-5@low" in out and "claude-opus-5-5@medium or higher" in out, out
    assert '--planner inline --quote' in out and '--planner dedicated' in out, out
    assert _runs(env) == before and GOAL not in _runs(env)
    # --planner inline without the user's words, dedicated without words, or whitespace-only quote is not consent
    for extra in (("--planner", "inline"), ("--planner", "dedicated"), ("--planner", "inline", "--quote", "   ")):
        code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW, *extra, env=board_env)
        assert code == 4 and "planner-consent" in out and GOAL not in _runs(env), out
        assert dirs() == tree and not board_log.exists()
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW,
                           "--planner", "dedicated", "--quote", "yes, use a planner", env=board_env)
    assert code == 0 and "planner P1 queued" in out, out
    assert board_log.exists(), "board CLI should run once consent starts the run"
    shown = _inspect(env)
    assert "listed: no" in shown and "yes, use a planner" in shown and "-> dedicated" in shown, shown
    pe = _latest_started_eligibility(env)
    assert pe["declared"] is True and pe["listed"] is False
    assert pe["planner"] == "dedicated" and pe["quote"] == "yes, use a planner"


def test_dedicated_planner_routing_fallback_records_inline_eligibility(env):
    _user_config(
        "routing:\n  user_policy:\n    role_rules:\n"
        + "".join(f"      - {{role: planner, route: 'harness:{h}', state: deny, wildcard: true}}\n"
                  for h in ("claude", "codex", "agy", "hermes", "opencode", "pi", "kilo"))
    )
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW,
                           "--planner", "dedicated", "--quote", "use a planner")
    assert code == 0 and "no qualifying planner route" in out and "plan inline" in out, out
    shown = _inspect(env)
    assert "planner inline" in shown and "-> inline" in shown and "-> dedicated" not in shown, shown
    pe = _latest_started_eligibility(env)
    assert pe["planner"] == "inline" and pe["quote"] == "use a planner", pe


def test_unlisted_orchestrator_may_plan_inline_with_the_users_words(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW,
                           "--planner", "inline", "--quote", "you plan it")
    assert code == 0 and "plan inline" in out and "planner P1" not in out, out
    shown = _inspect(env)
    assert "you plan it" in shown and "-> inline" in shown and "planner inline" in shown, shown
    pe = _latest_started_eligibility(env)
    assert pe["declared"] is True and pe["listed"] is False
    assert pe["planner"] == "inline" and pe["quote"] == "you plan it"


def test_unlisted_model_is_a_consent_refusal_not_a_crash(env):
    dirs = lambda: sorted(str(p) for p in env.tmp.rglob("*") if p.is_dir())  # noqa: E731
    tree = dirs()
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "hermes/not-a-model@high")
    assert code == 4 and "planner-consent" in out and "not in the catalog" in out, out
    assert dirs() == tree and GOAL not in _runs(env)
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "hermes/not-a-model@high",
                           "--planner", "inline", "--quote", "use it")
    assert code == 0 and "plan inline" in out, out
    assert "unknown model@high" in _inspect(env)


def test_unparseable_orchestrator_and_quote_without_planner_are_usage_errors(env):
    board_log = env.tmp / "board-calls-usage.log"
    board_bin = env.tmp / "herdr-projects-usage"
    board_bin.write_text(f"#!/bin/sh\necho \"$*\" >> {str(board_log)!r}\n")
    board_bin.chmod(0o755)
    board_env = {"HERDR_PROJECTS_BIN": str(board_bin)}
    dirs = lambda: sorted(str(p) for p in env.tmp.rglob("*") if p.is_dir())  # noqa: E731
    tree = dirs()

    for bad in ("opus", ""):
        code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", bad, env=board_env)
        assert code == 2 and "<harness>/<model>@<effort>" in out, out
    for orch in ((), ("--orchestrator", HERMES_OPUS), ("--orchestrator", OPUS_LOW)):
        code, out = env.office("start", GOAL, "--gear", "L", *orch, "--quote", "words with no planner flag",
                               env=board_env)
        assert code == 2 and "--planner" in out, out
    assert dirs() == tree and not board_log.exists()
    assert GOAL not in _runs(env)

    # An invalid config key fixed by --set never misreports as bad-orchestrator during eligibility config resolution
    _user_config("routing:\n  adaptive:\n    budget_ceiling_usd: -5\n")
    code, out = env.office("start", "repaired ceiling goal", "--gear", "L", "--orchestrator", HERMES_OPUS,
                           "--set", "routing.adaptive.budget_ceiling_usd=25",
                           "--set", "roles.planner.preferred_seed=[{model_id: claude-opus-5-5, effort: low}]")
    assert code == 0 and "plan inline" in out, out


def test_without_orchestrator_inline_is_unchanged_and_a_notice_asks_for_it(env):
    env.trust()
    env.script(planner=[{"plan": PLAN_ONE, "submit": True}], plan_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    code, out = env.office("start", GOAL, "--gear", "L")
    assert code == 0 and "plan inline" in out and "--orchestrator <harness>/<model>@<effort>" in out, out
    assert "no --orchestrator declared (not checked)" in _inspect(env)
    pe = _latest_started_eligibility(env)
    assert pe["declared"] is False and pe["listed"] is None and pe["planner"] == "inline", pe
    for extra in (("--planner", "dedicated"), ("--planner", "dedicated", "--quote", "   ")):
        code, out = env.office("start", "other goal", "--gear", "L", *extra)
        assert code == 2 and "--quote" in out and "other goal" not in _runs(env), out
    code, out = env.office("start", "dedicated undeclared", "--gear", "L", "--planner", "dedicated",
                           "--quote", "use external planner")
    assert code == 0 and "planner P1 queued" in out, out
    pe_ded = _latest_started_eligibility(env)
    assert pe_ded["declared"] is False and pe_ded["planner"] == "dedicated"
    assert pe_ded["quote"] == "use external planner"


def test_set_preferred_seed_cannot_bypass_consent_and_accepted_none_cli(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW,
                           "--set", "roles.planner.preferred_seed=[{model_id: claude-opus-5-5, effort: low}]")
    assert code == 4 and "planner-consent" in out and GOAL not in _runs(env), out

    _user_config("routing:\n  user_policy:\n    denied_models: [claude-opus-5-5, gpt-6-astra, gemini-4-argon]\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 4 and "planner-consent" in out and "Accepted planners: none" in out, out


def test_gear_preset_dedicated_planner_no_longer_queues_a_planner(env):
    _user_config("gear_presets:\n  L:\n    dedicated_planner: true\n")
    code, out = env.office("start", GOAL, "--gear", "L")
    assert code == 0 and "plan inline" in out and "planner P1" not in out and "dedicated_planner is ignored" in out, out
    code, out = env.office("start", "listed goal", "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 0 and "plan inline" in out and "planner P1" not in out, out
    assert "dedicated_planner is ignored" in out, out
    code, out = env.office("start", "unlisted goal", "--gear", "L", "--orchestrator", OPUS_LOW)
    assert code == 4 and "planner-consent" in out and "unlisted goal" not in _runs(env), out


def test_user_preference_appears_in_consent_refusal_accepted_list(env):
    _user_config("roles:\n  planner:\n    preferred_seed:\n      - {harness: codex, model_id: gpt-6-astra, effort: low}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW)
    assert code == 4 and "planner-consent" in out, out
    accepted_line = out.split("Accepted planners:", 1)[1].splitlines()[0]
    assert "codex/gpt-6-astra@low" in accepted_line, out
    code, out = env.office("start", "preferred orchestrator goal", "--gear", "L",
                           "--orchestrator", "hermes/gpt-6-astra@low")
    assert code == 0 and "plan inline" in out, out
    assert "planner preference" in _inspect(env)


def test_higher_effort_deny_excludes_denied_effort_from_accepted_list():
    from office import planner_eligibility
    high_deny = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "claude/claude-opus-5-5@high", "state": "deny"},
            {"role": "planner", "route": "codex/gpt-6-astra@max", "state": "deny"}]})
    rec = planner_eligibility.check(high_deny, "L", "hermes/claude-opus-5-5@high")
    assert rec["listed"] is False and "denied for the planner role" in rec["reason"], rec
    assert "claude-opus-5-5@medium or higher" not in rec["accepted"], rec["accepted"]
    assert "claude-opus-5-5@high" not in rec["accepted"], rec["accepted"]
    assert {"claude-opus-5-5@medium", "claude-opus-5-5@xhigh", "claude-opus-5-5@max"} <= set(rec["accepted"]), rec["accepted"]
    assert "gpt-6-astra@medium or higher" not in rec["accepted"], rec["accepted"]
    assert "gpt-6-astra@max" not in rec["accepted"], rec["accepted"]
    assert {"gpt-6-astra@medium", "gpt-6-astra@high", "gpt-6-astra@xhigh"} <= set(rec["accepted"]), rec["accepted"]

    only_max = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "claude/claude-opus-5-5@medium", "state": "deny"},
            {"role": "planner", "route": "claude/claude-opus-5-5@high", "state": "deny"},
            {"role": "planner", "route": "claude/claude-opus-5-5@xhigh", "state": "deny"}]})
    max_rec = planner_eligibility.check(only_max, "L", "hermes/claude-opus-5-5@high")
    assert max_rec["listed"] is False
    assert [e for e in max_rec["accepted"] if "claude-opus-5-5" in e] == ["claude-opus-5-5@max"], max_rec["accepted"]


def test_planner_deny_in_user_config_makes_a_listed_orchestrator_ask(env):
    _user_config("routing:\n  user_policy:\n    role_rules:\n"
                 "      - {role: planner, route: 'claude/claude-opus-5-5@medium', state: deny}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 4 and "planner-consent" in out and "denied for the planner role" in out, out
    accepted_line = out.split("Accepted planners:", 1)[1].splitlines()[0]
    assert "claude-opus-5-5@medium" not in accepted_line, out
    assert "claude-opus-5-5@high or higher" in accepted_line, out
    assert "gpt-6-astra@medium or higher" in accepted_line, out
    assert GOAL not in _runs(env)


def test_higher_effort_deny_in_user_config_excludes_it_from_consent_accepted_list(env):
    _user_config("routing:\n  user_policy:\n    role_rules:\n"
                 "      - {role: planner, route: 'claude/claude-opus-5-5@high', state: deny}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "hermes/claude-opus-5-5@high")
    assert code == 4 and "planner-consent" in out and "denied for the planner role" in out, out
    accepted_line = out.split("Accepted planners:", 1)[1].splitlines()[0]
    assert "claude-opus-5-5@medium or higher" not in accepted_line, out
    assert "claude-opus-5-5@high" not in accepted_line, out
    assert "claude-opus-5-5@medium" in accepted_line and "claude-opus-5-5@xhigh" in accepted_line, out
    assert GOAL not in _runs(env)


def test_planner_role_allow_in_user_config_lists_the_orchestrator(env):
    _user_config("routing:\n  user_policy:\n    role_rules:\n"
                 "      - {role: planner, route: 'codex/gpt-6-astra@low', state: allow}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "hermes/gpt-6-astra@low")
    assert code == 0 and "plan inline" in out, out
    assert "planner-role allow" in _inspect(env)
