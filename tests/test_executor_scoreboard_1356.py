"""Executor scoreboard (#1356): the XS/S/L slates and the executor role rules that followed it.
Literal expectations, not derived from the YAML."""
import pytest

from office import executor_slates, route_policy

MAJOR = {"claude": "2.1.311", "agy": "1.0.0", "codex": "0.157.1", "hermes": None, "opencode": None}


def state(harness, model, effort, size, role="executor"):
    cand = {"harness": harness, "harness_version": MAJOR[harness], "model_id": model,
            "invocation_model_id": model, "effort": effort}
    return route_policy.effective_role_state(cand, role, [], size)["state"]


def slate(size):
    return [(r["rung"], r["harness"], r["model_id"], r["effort"], bool(r.get("conditional")))
            for r in executor_slates.load_policy()["executor_preferred"][size]]


def test_xs_slate_has_terra_haiku_and_conditional_helium_peers():
    assert slate("XS") == [(1, "codex", "gpt-6.1-terra", "low", False),
                           (1, "claude", "claude-haiku-5-5", "high", False),
                           (1, "agy", "gemini-helium", "low", True)]


def test_s_slate_has_terra_and_haiku_peers_then_conditional_helium():
    assert slate("S") == [(1, "codex", "gpt-6.1-terra", "medium", False),
                          (1, "claude", "claude-haiku-5-5", "xhigh", False),
                          (2, "agy", "gemini-helium", "medium", True)]


def test_m_slate_has_terra_sonnet_and_conditional_helium_peers():
    assert slate("M") == [(1, "codex", "gpt-6.1-terra", "high", False),
                          (1, "claude", "claude-sonnet-5-6", "high", False),
                          (1, "agy", "gemini-helium", "high", True)]


def test_neon_is_on_no_slate_below_l():
    for size in ("XS", "S", "M"):
        assert not any("neon" in model for _, _, model, _, _ in slate(size)), size


def test_l_slate_is_sonnet_high_then_neon_and_sol_medium_with_an_opus_escalation_row():
    assert slate("L") == [(1, "claude", "claude-sonnet-5-6", "high", False),
                          (2, "agy", "gemini-4-neon", "medium", False),
                          (2, "codex", "gpt-6.2-sol", "medium", False),
                          (3, "claude", "claude-opus-5-6", "medium", False)]
    assert [r["model_id"] for r in executor_slates.ideal_seed("L")] == [
        "claude-sonnet-5-6", "gemini-4-neon", "gpt-6.2-sol"], "Opus is off the default L seed"


def test_xl_slate_has_sol_opus_and_neon_high_peers():
    assert slate("XL") == [(1, "codex", "gpt-6.2-sol", "high", False),
                           (1, "claude", "claude-opus-5-6", "high", False),
                           (1, "agy", "gemini-4-neon", "high", False)]
    assert executor_slates.ideal_seed("XL") == [
        {"model_id": "gpt-6.2-sol", "effort": "high", "harness": "codex", "rung": 1},
        {"model_id": "claude-opus-5-6", "effort": "high", "harness": "claude", "rung": 1},
        {"model_id": "gemini-4-neon", "effort": "high", "harness": "agy", "rung": 1}]


@pytest.mark.parametrize("size", ["XS", "S", "M", "L", "XL"])
@pytest.mark.parametrize("harness, passes", [
    ("claude", True), ("agy", True), ("hermes", True), ("codex", False), ("opencode", False)])
def test_sonnet_restriction_passes_claude_agy_and_hermes_and_rejects_other_harnesses(harness, passes, size):
    candidate = {"harness": harness, "model_id": "claude-sonnet-5-5", "effort": "high"}
    assert (executor_slates.model_restriction(candidate, size) is None) is passes


@pytest.mark.parametrize("size, effort, passes", [
    ("XS", "medium", False), ("S", "medium", False), ("M", "medium", False),
    # #1555: L admits only the Opus medium lane; XL admits every effort (Opus low stays XL-only).
    ("L", "medium", True), ("L", "high", False), ("L", "low", False),
    ("L", "xhigh", False), ("L", "max", False),
    ("XL", "high", True), ("XL", "medium", True), ("XL", "low", True),
    ("XL", "xhigh", True), ("XL", "max", True)])
def test_opus_model_restriction_admits_l_and_xl(size, effort, passes):
    candidate = {"harness": "claude", "model_id": "claude-opus-5-5", "effort": effort}
    assert (executor_slates.model_restriction(candidate, size) is None) is passes


@pytest.mark.parametrize("harness, model, effort, size, expected", [
    ("codex", "gpt-6.1-terra", "medium", "S", "allow"),
    ("codex", "gpt-6.1-terra", "medium", "M", "deny"),
    ("codex", "gpt-6.1-terra", "medium", "L", "deny"),
    ("codex", "gpt-6-luna", "high", "M", "deny"),
    ("codex", "gpt-6-luna", "high", "L", "deny"),
    ("opencode", "glm-5.3-flash", "max", "XS", "allow"),
    ("opencode", "glm-5.3-flash", "max", "M", "deny"),
    ("opencode", "glm-5.3-flash", "max", "L", "deny"),
    ("hermes", "claude-sonnet-5-6", "high", "M", "allow"),
    ("hermes", "claude-sonnet-5-6", "high", "L", "allow"),
    ("hermes", "claude-sonnet-5-5", "medium", "M", "deny"),
    ("hermes", "claude-sonnet-5-6", "medium", "M", "deny"),
    ("claude", "claude-sonnet-5-6", "high", "L", "allow"),
    ("claude", "claude-sonnet-5-5", "medium", "L", "deny"),
    ("claude", "claude-sonnet-5-6", "medium", "L", "deny"),
    ("agy", "claude-sonnet-5-5", "high", "L", "allow"),
    ("agy", "claude-sonnet-5-5", "medium", "M", "deny"),
    ("claude", "claude-haiku-5-5", "high", "XS", "allow"),
    ("claude", "claude-haiku-5-5", "high", "M", "deny"),
    ("claude", "claude-haiku-5-5", "high", "L", "deny"),
    ("claude", "claude-haiku-5-5", "medium", "M", "deny"),
    ("claude", "claude-opus-5-6", "medium", "L", "allow"),
    ("claude", "claude-opus-5-5", "high", "L", "deny"),
    ("claude", "claude-opus-5-6", "high", "L", "deny"),
    ("claude", "claude-opus-5-6", "high", "XL", "allow"),  # #1555: XL high only
    ("claude", "claude-opus-5-5", "medium", "XL", "deny"),
    ("claude", "claude-opus-5-6", "medium", "XL", "deny"),
    ("claude", "claude-opus-5-5", "high", "M", "deny"),
    ("claude", "claude-opus-5-6", "high", "M", "deny"),
    ("codex", "gpt-6-luna", "high", "XS", "neutral"),
    ("codex", "gpt-6-luna", "high", "S", "neutral"),
    ("codex", "gpt-6-luna", "high", "XL", "neutral"),
    ("codex", "gpt-6.1-terra", "high", "L", "allow"),
    ("codex", "gpt-6.1-terra", "high", "M", "allow"),
    ("agy", "gemini-4-neon", "high", "L", "allow"),
    ("agy", "gemini-4-neon", "high", "XL", "allow"),
    ("agy", "gemini-4-neon", "low", "L", "deny"),
    ("agy", "gemini-4-neon", "high", "XS", "deny"),
    ("agy", "gemini-4-neon", "high", "S", "deny"),
    ("agy", "gemini-4-neon", "high", "M", "deny"),
    ("agy", "gemini-4-neon", "medium", "S", "deny"),
    ("agy", "gemini-4-neon", "medium", "M", "deny"),
    ("agy", "gemini-4-neon", "medium", "L", "allow"),
    ("claude", "claude-haiku-5-5", "medium", "L", "deny"),
    ("claude", "claude-sonnet-5-5", "medium", "M", "deny"),
    ("claude", "claude-sonnet-5-6", "medium", "M", "deny"),
    ("hermes", "claude-sonnet-5-5", "medium", "L", "deny"),
    ("hermes", "claude-sonnet-5-6", "medium", "L", "deny"),
    ("agy", "claude-sonnet-5-5", "medium", "L", "deny"),
])
def test_executor_role_state_by_size(harness, model, effort, size, expected):
    assert state(harness, model, effort, size) == expected


def test_luna_stays_a_reviewer_while_denied_as_an_m_l_executor():
    assert state("codex", "gpt-6-luna", "high", "M", role="code_reviewer") == "allow"
    assert state("codex", "gpt-6-luna", "high", "M", role="plan_reviewer") == "allow"
