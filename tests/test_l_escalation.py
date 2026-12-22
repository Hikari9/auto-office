"""Rico 2026-12-14 ("Opus for UI/risky L only"): L defaults to Sonnet high; Opus medium moves to rung 1 for a
frontend-heavy task, a plan task with integration_risk high, or planner intent migration. Pure unit tier."""
import pytest

from office import executor_slates as slates

PLAIN = {"domain": "backend", "intent": "feature"}
BACKEND = ["src/office/a.py"]


def shape(seed):
    return [(r["harness"], r["model_id"], r["effort"], r["rung"]) for r in seed]


def test_default_l_seed_is_sonnet_high_without_opus():
    seed = slates.ideal_seed("L")
    assert shape(seed)[0] == ("claude", "claude-sonnet-5-6", "high", 1)
    assert not any(r["model_id"].startswith("claude-opus-") for r in seed)
    assert slates.escalation_reason(PLAIN, BACKEND, {"integration_risk": "normal"}) is None
    assert slates.escalation_reason({}, None, None) is None


@pytest.mark.parametrize("descriptor, scope, plan_task, fragment", [
    ({"domain": "ui"}, BACKEND, None, "frontend-heavy"),
    (PLAIN, ["web/a.tsx", "web/b.css"], None, "frontend-heavy"),
    (PLAIN, BACKEND, {"integration_risk": "high"}, "integration_risk high"),
    (PLAIN, BACKEND, {"integration_risk": "HIGH"}, "integration_risk high"),
    ({"intent": "migration"}, BACKEND, None, "migration"),
])
def test_ui_and_risky_signals_escalate(descriptor, scope, plan_task, fragment):
    reason = slates.escalation_reason(descriptor, scope, plan_task)
    assert reason and fragment in reason
    out = slates.escalate(slates.ideal_seed("L"), "L", reason)
    assert shape(out) == [("claude", "claude-opus-5-6", "medium", 1), ("claude", "claude-sonnet-5-6", "high", 2),
                          ("agy", "gemini-4-neon", "medium", 3), ("codex", "gpt-6.2-sol", "medium", 3)]
    assert out[0]["escalation_reason"] == reason


@pytest.mark.parametrize("intent", ["feature", "fix", "refactor", "test-pruning", None])
def test_other_intents_do_not_escalate(intent):
    assert slates.escalation_reason({"intent": intent}, BACKEND, None) is None


@pytest.mark.parametrize("size", ["XS", "S", "M", "XL"])
def test_only_l_has_an_escalation_row(size):
    assert slates.escalate(slates.ideal_seed(size), size, "frontend-heavy") is None


def test_escalation_after_frontend_bias_puts_opus_first_and_neon_second():
    seed = slates.ideal_seed("L")
    biased = slates.frontend_bias(seed, {"domain": "ui"}, [])
    out = slates.escalate(biased, "L", slates.escalation_reason({"domain": "ui"}, [], None))
    assert shape(out)[:2] == [("claude", "claude-opus-5-6", "medium", 1), ("agy", "gemini-4-neon", "medium", 2)]
    assert len(out) == 4 and len({(r["harness"], r["model_id"]) for r in out}) == 4


def test_no_reason_means_no_change():
    assert slates.escalate(slates.ideal_seed("L"), "L", None) is None
