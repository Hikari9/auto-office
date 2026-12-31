"""Rico 2026-12-30 (#1852): no Opus on an ordinary L task, also not for a risky one or a migration. This replaces the
2026-12-14 Opus medium escalation row. Pure unit tier."""
import pytest

from office import executor_slates as slates


def _opus(effort, generation="5-6"):
    return {"harness": "claude", "model_id": f"claude-opus-{generation}", "effort": effort}


def test_default_l_seed_is_sonnet_high_without_opus():
    seed = slates.ideal_seed("L")
    assert (seed[0]["harness"], seed[0]["model_id"], seed[0]["effort"], seed[0]["rung"]) == (
        "claude", "claude-sonnet-5-6", "high", 1)
    assert not any(r["model_id"].startswith("claude-opus-") for r in seed)


@pytest.mark.parametrize("descriptor", [{"intent": "migration"}, {"domain": "backend", "integration_risk": "high"}, {}])
def test_risk_and_migration_do_not_open_the_frontend_slate(descriptor):
    assert slates.frontend_slate("L", descriptor, ["src/office/a.py"]) is None


@pytest.mark.parametrize("effort, refused", [("low", False), ("medium", True), ("high", True), ("max", True)])
def test_opus_low_is_the_only_automatic_opus_at_l(effort, refused):
    assert bool(slates.model_restriction(_opus(effort), "L")) is refused


@pytest.mark.parametrize("generation", ["5-6", "5-5"])
def test_opus_low_is_held_for_frontend_tasks_in_every_generation(generation):
    assert slates.frontend_only(_opus("low", generation), "L")
    assert not slates.frontend_only(_opus("low", generation), "XL")
    assert not slates.frontend_only({"harness": "agy", "model_id": "gemini-4-neon", "effort": "high"}, "L")
