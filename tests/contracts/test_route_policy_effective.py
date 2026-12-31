"""`office route policy --effective` renders Rico's AA v5 table: each executor size's slate in rung order and each
reviewer role's preferred_seed order. Literal expectations, not derived from the YAML."""
import subprocess

import pytest

from office import adapters, route_policy, routecmd

GATE = "(conditional, not dispatching without the Helium gate (hydrogen_trials))"
# #1555: equal advisory rungs are rendered explicitly; Helium (which took Hydrogen's executor rungs) keeps the conditional gate.
EXECUTOR_SLATES = {
    "XS": f"1 codex/gpt-6.1-terra@low > 1 claude/claude-haiku-5-5@high > 1 agy/gemini-helium@low {GATE}",
    "S": f"1 codex/gpt-6.1-terra@medium > 1 claude/claude-haiku-5-5@xhigh > 2 agy/gemini-helium@medium {GATE}",
    "M": f"1 codex/gpt-6.1-terra@high > 1 claude/claude-sonnet-5-6@high > 1 agy/gemini-helium@high {GATE}",
    "L": "1 claude/claude-sonnet-5-6@high > 2 agy/gemini-4-neon@medium > 2 codex/gpt-6.2-sol@medium",
    "XL": "1 codex/gpt-6.2-sol@high > 1 claude/claude-opus-5-6@high > 1 agy/gemini-4-neon@high",
}
# #1852: what a frontend-heavy task of the size uses instead; XS and XL have no such text.
FRONTEND = {
    "XS": "", "XL": "",
    "S": "; a frontend-heavy task moves its agy gemini-* rung to rung 1 for that task only",
    "M": f"; a frontend-heavy task uses 1 agy/gemini-helium@high {GATE} > 2 claude/claude-sonnet-5-6@high",
    "L": "; a frontend-heavy task uses 1 claude/claude-opus-5-6@low > 2 agy/gemini-4-neon@high > 3 claude/claude-sonnet-5-6@high",
}
HYDROGEN_VISUAL = ("agy/gemini-4-hydrogen@low (conditional, not dispatching without the user's exact allow: "
                   "office route allow agy/gemini-4-hydrogen@low --role visual_reviewer)")


@pytest.fixture
def fresh_install(tmp_path, monkeypatch):
    """No user config: the shipped policy alone, as on a fresh install."""
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "my-config.yaml"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    real = adapters.route_version
    monkeypatch.setattr(adapters, "route_version", lambda h, a, s=None: real(h, a, s))
    # Hermes credentials on this machine are not policy: a provider-unreachable deny would mask a missing shipped rule.
    monkeypatch.setattr(route_policy, "provider_unreachable", lambda cand: None)


def lines_with(result, text):
    return [line for line in result.lines if text in line]


def test_every_executor_size_slate_renders_in_rung_order(fresh_install):
    result = routecmd.policy(role="executor", effective=True)
    for size, slate in EXECUTOR_SLATES.items():
        [line] = lines_with(result, f"executor slate {size}: ")
        assert line == f"  executor slate {size}: {slate}{FRONTEND[size]}"
    assert [row["rung"] for row in result.data["executor_slates"]["L"]] == [1, 2, 2]
    assert [row["rung"] for row in result.data["executor_slates"]["XL"]] == [1, 1, 1]


def test_size_option_renders_only_that_slate(fresh_install):
    result = routecmd.policy(role="executor", effective=True, size="L")
    assert len(lines_with(result, "executor slate ")) == 1
    assert lines_with(result, "executor slate L: ")


def test_reviewer_seed_orders_match_the_table(fresh_install):
    result = routecmd.policy(effective=True)
    assert lines_with(result, "  code_reviewer preferred_seed: ") == [
        "  code_reviewer preferred_seed: codex/luna@high > claude/opus@low"]
    [visual] = lines_with(result, "  visual_reviewer preferred_seed: ")
    assert visual == ("  visual_reviewer preferred_seed: " + HYDROGEN_VISUAL
                      + " > codex/gpt-6.1-terra@low > claude/claude-opus-5-6@low")
    [plan] = lines_with(result, "  plan_reviewer preferred_seed: ")
    # Unchanged from main: Hydrogen and the other reviewers are not in the shipped plan_reviewer seed.
    assert plan == ("  plan_reviewer preferred_seed: codex/luna@high > opencode/deepseek-v4.1-flash-free@max"
                    " > claude/opus@low > agy/claude-opus-5-5@low")


def test_hydrogen_visual_rung_is_conditional_and_not_dispatching_without_the_user_allow(fresh_install, monkeypatch):
    # The rung is agy's: read agy as installed (1.x) rather than depend on the host having it.
    real_installed, real_version = adapters.installed, adapters.harness_version
    monkeypatch.setattr(adapters, "installed", lambda a: a.get("id") == "agy" or real_installed(a))
    monkeypatch.setattr(adapters, "harness_version",
                        lambda a: "1.5.12" if isinstance(a, dict) and a.get("id") == "agy" else real_version(a))
    result = routecmd.policy(role="visual_reviewer", effective=True)
    [row] = [r for r in result.data["effective"] if r["route"] == "agy/gemini-4-hydrogen@low"]
    assert row["dispatches"] is False
    assert "user's exact allow of agy/gemini-4-hydrogen@low for visual_reviewer" in row["dispatch_reason"]
    assert result.data["preferred_seed"]["visual_reviewer"][0] == "agy/gemini-4-hydrogen@low"


def test_a_seed_entry_without_an_effort_renders_without_one(fresh_install):
    """office config roles.<role>.preferred_seed luna,opus stores entries with no effort."""
    cfg = {"roles": {"code_reviewer": {"preferred_seed": [{"model_id": "luna"}, {"harness": "claude", "model_id": "opus"}]}}}
    lines, data = routecmd._slate_view(("code_reviewer",), cfg, None)
    assert lines == ["  code_reviewer preferred_seed: */luna > claude/opus"]
    assert data["preferred_seed"]["code_reviewer"] == ["*/luna", "claude/opus"]


def test_the_slate_view_is_absent_without_the_executor_role_or_the_effective_flag(fresh_install):
    visual = routecmd.policy(role="visual_reviewer", effective=True)
    assert not lines_with(visual, "executor slate ") and "executor_slates" in visual.data
    assert visual.data["executor_slates"] == {}
    plain = routecmd.policy()
    assert not lines_with(plain, "executor slate ") and not lines_with(plain, "preferred_seed: ")
    assert "executor_slates" not in plain.data


def test_the_xs_slate_data_names_each_route_and_marks_only_the_helium_rung_conditional(fresh_install):
    rows = routecmd.policy(role="executor", effective=True, size="XS").data["executor_slates"]["XS"]
    assert [(r["rung"], r["route"], r["conditional"]) for r in rows] == [
        (1, "codex/gpt-6.1-terra@low", False), (1, "claude/claude-haiku-5-5@high", False),
        (1, "agy/gemini-helium@low", True)]



# #1457: shipped rules that used to live only in user config. Asserted with no user config (fresh install).
def _shipped(role, harness, model, effort, size=None, harness_version=None):
    cand = {"harness": harness, "model_id": model, "effort": effort, "harness_version": harness_version}
    return route_policy.effective_role_state(cand, role, [], size)


@pytest.mark.parametrize("role", ["executor", "worker"])
@pytest.mark.parametrize("size", ["XS", "S", "M", "L", "XL", None])
@pytest.mark.parametrize("effort", ["none", "low", "medium", "high", "xhigh", "max"])
def test_pi_luna_is_never_an_executor_or_worker(fresh_install, role, size, effort):
    state = _shipped(role, "pi", "gpt-6-luna", effort, size)
    assert (state["state"], state["source"]) == ("deny", "shipped")


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
@pytest.mark.parametrize("harness", ["pi", "hermes"])
def test_pi_and_hermes_keep_the_opus_and_sonnet_review_bounds(fresh_install, role, harness):
    for generation in ("5-5", "5-6"):
        for effort in ("medium", "high", "xhigh", "max"):
            state = _shipped(role, harness, f"claude-opus-{generation}", effort)
            assert (state["state"], state["source"]) == ("deny", "shipped")
        for effort in ("medium", "high"):
            state = _shipped(role, harness, f"claude-sonnet-{generation}", effort)
            assert (state["state"], state["source"]) == ("deny", "shipped")
        # Opus low is admitted only on claude and agy; elsewhere it stays neutral, not allowed.
        assert _shipped(role, harness, f"claude-opus-{generation}", "low")["state"] == "neutral"


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
@pytest.mark.parametrize("harness, model", [
    ("codex", "gpt-6.2-sol"), ("codex", "gpt-6.1-sol"), ("codex", "gpt-5.6-sol"), ("hermes", "gpt-6.1-sol")])
def test_sol_is_never_a_reviewer(fresh_install, role, harness, model):
    for effort in ("none", "low", "medium", "high", "xhigh", "max"):
        state = _shipped(role, harness, model, effort)
        assert (state["state"], state["source"]) == ("deny", "shipped")


def test_the_new_reviewer_denies_leave_executor_sol_and_codex_luna_unchanged(fresh_install):
    # A codex@0 allow needs the installed major; a deny fails closed without one.
    assert _shipped("executor", "codex", "gpt-6.2-sol", "high", "XL", "0.130.0")["state"] == "allow"
    assert _shipped("code_reviewer", "codex", "gpt-6-luna", "high", None, "0.130.0")["state"] == "allow"
    assert _shipped("executor", "codex", "gpt-6-luna", "high", "XS", "0.130.0")["state"] == "neutral"


def test_size_s_view_labels_the_shipped_haiku_xhigh_allow_and_a_user_rule_that_overrides_it(fresh_install, tmp_path, monkeypatch):
    # A version-scoped allow needs a known installed major; the host must not decide this policy contract.
    real_installed, real_version = adapters.installed, adapters.harness_version
    monkeypatch.setattr(adapters, "installed", lambda a: a.get("id") == "claude" or real_installed(a))
    monkeypatch.setattr(adapters, "harness_version",
                        lambda a: "2.1.337" if isinstance(a, dict) and a.get("id") == "claude" else real_version(a))
    shipped = routecmd.policy(role="executor", effective=True, size="S")
    [row] = [r for r in shipped.data["effective"] if r["route"] == "claude/claude-haiku-5-5@xhigh"]
    assert (row["state"], row["source"]) == ("allow", "shipped")
    [line] = lines_with(shipped, "  claude/claude-haiku-5-5@xhigh: ")
    assert line.startswith("  claude/claude-haiku-5-5@xhigh: allow (shipped) -> ")

    (tmp_path / "my-config.yaml").write_text(
        "schema_version: 3\nrouting:\n  user_policy:\n    role_rules:\n"
        "      - {role: executor, route: claude/claude-haiku-5-5@xhigh, state: deny, sizes: [S]}\n", encoding="utf-8")
    user = routecmd.policy(role="executor", effective=True, size="S")
    [row] = [r for r in user.data["effective"] if r["route"] == "claude/claude-haiku-5-5@xhigh"]
    assert (row["state"], row["source"]) == ("deny", "user")
    [line] = lines_with(user, "  claude/claude-haiku-5-5@xhigh: ")
    assert line.startswith("  claude/claude-haiku-5-5@xhigh: deny (user) -> ")
