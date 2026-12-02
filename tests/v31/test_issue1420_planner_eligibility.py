"""#1420: planner eligibility by model + effort, never harness, decided at `office start`."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from conftest import PLAN_ONE
from office import config as cfg
from office import planner_eligibility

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
    ("claude/opus@low", "S", True),                  # XS and S read the M table
    ("claude/opus@low", "XS", True),
    ("claude/opus@medium", "XL", False),             # XL asks for high
    ("claude/opus@high", "greenfield", True),        # greenfield reads the XL table
    ("claude/opus@medium", "greenfield", False),
])
def test_check_compares_canonical_model_and_effort_never_harness(orchestrator, gear, listed):
    record = planner_eligibility.check(_config(), gear, orchestrator)
    assert record["listed"] is listed, record
    if listed:
        assert record["matched"] and "planner table" in record["matched"]
    else:
        assert record["reason"]


def test_one_model_resolves_to_one_canonical_id_across_harnesses():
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


def test_user_catalog_overlay_model_is_recognized(tmp_path, monkeypatch):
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
    for bad in ("opus", "claude/opus", "claude/opus@", "claude/opus@turbo", "@medium", ""):
        with pytest.raises(ValueError, match="<harness>/<model>@<effort>"):
            planner_eligibility.parse_orchestrator(bad)
    record = planner_eligibility.check(_config(), "L", "hermes/not-a-model@high")
    assert record["listed"] is False and "not in the catalog" in record["reason"]


def test_user_preference_adds_an_entry_and_the_shipped_default_does_not():
    config = _config()
    assert planner_eligibility.check(config, "L", "hermes/gpt-6-astra@low")["listed"] is False
    pref = _config(**{"roles.planner.preferred_seed": [
        {"harness": "codex", "model_id": "gpt-6-astra", "effort": "low"}]})
    record = planner_eligibility.check(pref, "L", "hermes/gpt-6-astra@low")
    assert record["listed"] is True and "planner preference" in record["matched"], record
    assert "codex/gpt-6-astra@low" in record["accepted"], record["accepted"]
    # the preference names an effort: a different effort is not made eligible by it
    other_effort = planner_eligibility.check(pref, "L", "hermes/gpt-6-astra@none")
    assert other_effort["listed"] is False and "codex/gpt-6-astra@low" in other_effort["accepted"]
    # a harness-less model@effort preference also qualifies and appears in accepted
    no_harness = _config(**{"roles.planner.preferred_seed": [
        {"model_id": "gpt-6-astra", "effort": "low"}]})
    nh_rec = planner_eligibility.check(no_harness, "L", "hermes/gpt-6-astra@low")
    assert nh_rec["listed"] is True and "gpt-6-astra@low" in nh_rec["accepted"], nh_rec


def test_canonical_major_and_wildcard_allows_in_accepted_and_eligibility():
    canon = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "codex@0/gpt-6-astra@low", "state": "allow"}]})
    canon_rec = planner_eligibility.check(canon, "L", "hermes/gpt-6-astra@low")
    assert canon_rec["listed"] is True and "codex@0/gpt-6-astra@low" in canon_rec["accepted"], canon_rec

    wild = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "gpt-6-astra", "state": "allow", "wildcard": True},
        {"role": "planner", "route": "harness:codex", "state": "allow", "wildcard": True}]})
    wild_rec = planner_eligibility.check(wild, "L", "hermes/gpt-6-astra@none")
    assert wild_rec["listed"] is True
    assert "gpt-6-astra" in wild_rec["accepted"] and "harness:codex" in wild_rec["accepted"], wild_rec

    wild_denied = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "gpt-6-astra", "state": "allow", "wildcard": True},
            {"role": "planner", "route": "gpt-6-astra", "state": "deny", "wildcard": True}]})
    wd_rec = planner_eligibility.check(wild_denied, "L", "hermes/gpt-6-astra@low")
    assert wd_rec["listed"] is False and "gpt-6-astra" not in wd_rec["accepted"], wd_rec


def test_planner_role_allow_adds_an_entry_and_deny_removes_one():
    allow = _config(**{"routing.user_policy.role_rules": [
        {"role": "planner", "route": "codex/gpt-6-astra@low", "state": "allow"}]})
    record = planner_eligibility.check(allow, "L", "hermes/gpt-6-astra@low")
    assert record["listed"] is True and "planner-role allow" in record["matched"], record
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


def test_a_deny_beats_a_user_preference_and_an_allow():
    both = _config(**{
        "roles.planner.preferred_seed": [{"harness": "claude", "model_id": "claude-opus-5-5", "effort": "low"}],
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "claude/claude-opus-5-5@low", "state": "allow"},
            {"role": "planner", "route": "hermes/claude-opus-5-5@low", "state": "deny"}]})
    record = planner_eligibility.check(both, "L", "claude/claude-opus-5-5@low")
    assert record["listed"] is False
    assert not any("claude-opus-5-5@low" in entry for entry in record["accepted"]), record["accepted"]
    assert "claude-opus-5-5@medium or higher" in record["accepted"]


def test_gear_scoped_deny_and_allow_filter_accepted_list():
    scoped_deny = _config(**{
        "routing.user_policy.role_rules": [
            {"role": "planner", "route": "claude/claude-opus-5-5@low", "state": "deny", "sizes": ["M"]}]})
    m_rec = planner_eligibility.check(scoped_deny, "M", "claude/opus@low")
    s_rec = planner_eligibility.check(scoped_deny, "S", "claude/opus@low")
    assert m_rec["listed"] is False and all("claude-opus-5-5" not in e for e in m_rec["accepted"]), m_rec["accepted"]
    assert s_rec["listed"] is True and "claude-opus-5-5@low or higher" in s_rec["accepted"], s_rec["accepted"]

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


def test_listed_hermes_opus_plans_inline_and_a_dedicated_planner_is_refused(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 0 and "plan inline" in out and "planner P1" not in out, out
    shown = _inspect(env)
    assert "planner inline" in shown and "listed: yes" in shown and "claude-opus-5-5@medium" in shown, shown
    pe = _latest_started_eligibility(env)
    assert pe["declared"] is True and pe["listed"] is True and pe["planner"] == "inline" and "quote" not in pe, pe
    code, out = env.office("start", "second goal", "--gear", "L", "--orchestrator", HERMES_OPUS,
                           "--planner", "dedicated", "--quote", "use a planner")
    assert code == 4 and "planner-listed" in out and "claude-opus-5-5@medium (gear L planner table)" in out, out
    assert "second goal" not in _runs(env)


def test_listed_claude_opus_orchestrator_behaves_as_before(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "claude/opus@medium")
    assert code == 0 and "plan inline" in out and "planner-consent" not in out, out
    assert "declare --orchestrator" not in out


def test_unlisted_orchestrator_is_refused_with_no_run_then_consent_decides(env):
    env.trust()
    env.script(planner=[{"plan": PLAN_ONE, "submit": True}], plan_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    before = _runs(env)
    dirs = lambda: sorted(str(p) for p in env.tmp.rglob("*") if p.is_dir())  # noqa: E731 - run, plan and state dirs
    tree = dirs()
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW)
    assert code == 4 and "planner-consent" in out, out
    assert dirs() == tree
    assert "claude-opus-5-5@low" in out and "claude-opus-5-5@medium or higher" in out, out
    assert '--planner inline --quote' in out and '--planner dedicated' in out, out
    assert _runs(env) == before and GOAL not in _runs(env)
    # --planner inline without the user's words, dedicated without words, or whitespace-only quote is not consent
    for extra in (("--planner", "inline"), ("--planner", "dedicated"), ("--planner", "inline", "--quote", "   ")):
        code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW, *extra)
        assert code == 4 and "planner-consent" in out and GOAL not in _runs(env), out
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW,
                           "--planner", "dedicated", "--quote", "yes, use a planner")
    assert code == 0 and "planner P1 queued" in out, out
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
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "hermes/not-a-model@high")
    assert code == 4 and "planner-consent" in out and "not in the catalog" in out, out
    assert GOAL not in _runs(env)


def test_unparseable_orchestrator_and_quote_without_planner_are_usage_errors(env):
    for bad in ("opus", ""):
        code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", bad)
        assert code == 2 and "<harness>/<model>@<effort>" in out, out
    code, out = env.office("start", GOAL, "--gear", "L", "--quote", "words with no planner flag")
    assert code == 2 and "--planner" in out, out
    assert GOAL not in _runs(env)


def test_without_orchestrator_inline_is_unchanged_and_a_notice_asks_for_it(env):
    code, out = env.office("start", GOAL, "--gear", "L")
    assert code == 0 and "plan inline" in out and "--orchestrator <harness>/<model>@<effort>" in out, out
    assert "no --orchestrator declared (not checked)" in _inspect(env)
    pe = _latest_started_eligibility(env)
    assert pe["declared"] is False and pe["listed"] is None and pe["planner"] == "inline", pe
    code, out = env.office("start", "other goal", "--gear", "L", "--planner", "dedicated")
    assert code == 2 and "--quote" in out and "other goal" not in _runs(env), out


def test_gear_preset_dedicated_planner_no_longer_queues_a_planner(env):
    _user_config("gear_presets:\n  L:\n    dedicated_planner: true\n")
    code, out = env.office("start", GOAL, "--gear", "L")
    assert code == 0 and "plan inline" in out and "planner P1" not in out and "preset" in out, out
    code, out = env.office("start", "listed goal", "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 0 and "plan inline" in out and "planner P1" not in out, out
    code, out = env.office("start", "unlisted goal", "--gear", "L", "--orchestrator", OPUS_LOW)
    assert code == 4 and "planner-consent" in out and "unlisted goal" not in _runs(env), out


def test_user_preference_appears_in_consent_refusal_accepted_list(env):
    _user_config("roles:\n  planner:\n    preferred_seed:\n      - {harness: codex, model_id: gpt-6-astra, effort: low}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW)
    assert code == 4 and "planner-consent" in out, out
    accepted_line = out.split("Accepted planners:", 1)[1].splitlines()[0]
    assert "codex/gpt-6-astra@low" in accepted_line, out


def test_planner_deny_in_user_config_makes_a_listed_orchestrator_ask(env):
    _user_config("routing:\n  user_policy:\n    role_rules:\n"
                 "      - {role: planner, route: 'claude/claude-opus-5-5@medium', state: deny}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 4 and "planner-consent" in out and "denied for the planner role" in out, out
    accepted_line = out.split("Accepted planners:", 1)[1].splitlines()[0]
    assert "claude-opus-5-5" not in accepted_line, out
    assert "gpt-6-astra@medium or higher" in accepted_line, out
    assert GOAL not in _runs(env)


def test_planner_role_allow_in_user_config_lists_the_orchestrator(env):
    _user_config("routing:\n  user_policy:\n    role_rules:\n"
                 "      - {role: planner, route: 'codex/gpt-6-astra@low', state: allow}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "hermes/gpt-6-astra@low")
    assert code == 0 and "plan inline" in out, out
    assert "planner-role allow" in _inspect(env)
