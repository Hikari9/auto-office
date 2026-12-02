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
    # the preference names an effort: a different effort is not made eligible by it
    assert planner_eligibility.check(pref, "L", "hermes/gpt-6-astra@none")["listed"] is False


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
    assert planner_eligibility.check(both, "L", "claude/claude-opus-5-5@low")["listed"] is False


def test_listed_hermes_opus_plans_inline_and_a_dedicated_planner_is_refused(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 0 and "plan inline" in out and "planner P1" not in out, out
    shown = _inspect(env)
    assert "planner inline" in shown and "listed: yes" in shown and "claude-opus-5-5@medium" in shown, shown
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
    # --planner inline without the user's words is not consent either
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW, "--planner", "inline")
    assert code == 4 and "planner-consent" in out and GOAL not in _runs(env), out
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW,
                           "--planner", "dedicated", "--quote", "yes, use a planner")
    assert code == 0 and "planner P1 queued" in out, out
    shown = _inspect(env)
    assert "listed: no" in shown and "yes, use a planner" in shown and "-> dedicated" in shown, shown


def test_unlisted_orchestrator_may_plan_inline_with_the_users_words(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", OPUS_LOW,
                           "--planner", "inline", "--quote", "you plan it")
    assert code == 0 and "plan inline" in out and "planner P1" not in out, out
    shown = _inspect(env)
    assert "you plan it" in shown and "-> inline" in shown and "planner inline" in shown, shown


def test_unlisted_model_is_a_consent_refusal_not_a_crash(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "hermes/not-a-model@high")
    assert code == 4 and "planner-consent" in out and "not in the catalog" in out, out
    assert GOAL not in _runs(env)


def test_unparseable_orchestrator_and_quote_without_planner_are_usage_errors(env):
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "opus")
    assert code == 2 and "<harness>/<model>@<effort>" in out, out
    code, out = env.office("start", GOAL, "--gear", "L", "--quote", "words with no planner flag")
    assert code == 2 and "--planner" in out, out
    assert GOAL not in _runs(env)


def test_without_orchestrator_inline_is_unchanged_and_a_notice_asks_for_it(env):
    code, out = env.office("start", GOAL, "--gear", "L")
    assert code == 0 and "plan inline" in out and "--orchestrator <harness>/<model>@<effort>" in out, out
    code, out = env.office("start", "other goal", "--gear", "L", "--planner", "dedicated")
    assert code == 2 and "--quote" in out and "other goal" not in _runs(env), out


def test_gear_preset_dedicated_planner_no_longer_queues_a_planner(env):
    _user_config("gear_presets:\n  L:\n    dedicated_planner: true\n")
    code, out = env.office("start", GOAL, "--gear", "L")
    assert code == 0 and "plan inline" in out and "planner P1" not in out and "preset" in out, out
    code, out = env.office("start", "listed goal", "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 0 and "plan inline" in out and "planner P1" not in out, out


def test_planner_deny_in_user_config_makes_a_listed_orchestrator_ask(env):
    _user_config("routing:\n  user_policy:\n    role_rules:\n"
                 "      - {role: planner, route: 'claude/claude-opus-5-5@medium', state: deny}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", HERMES_OPUS)
    assert code == 4 and "planner-consent" in out and "denied for the planner role" in out, out
    assert GOAL not in _runs(env)


def test_planner_role_allow_in_user_config_lists_the_orchestrator(env):
    _user_config("routing:\n  user_policy:\n    role_rules:\n"
                 "      - {role: planner, route: 'codex/gpt-6-astra@low', state: allow}\n")
    code, out = env.office("start", GOAL, "--gear", "L", "--orchestrator", "hermes/gpt-6-astra@low")
    assert code == 0 and "plan inline" in out, out
    assert "planner-role allow" in _inspect(env)
