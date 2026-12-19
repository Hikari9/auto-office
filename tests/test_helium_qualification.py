"""A public model listing is not permission to dispatch an unqualified model."""
import pytest

from office import adapters, candidates, route_policy, route_probe, routing, shipped_catalog
from office.state import Refused

ROUTE = "agy/gemini-helium"


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
def test_shipped_row_is_resolvable_for_exact_doctor_probe_only(effort, monkeypatch):
    monkeypatch.setattr(adapters, "harness_version", lambda adapter: "1.5.14")
    row = route_probe.candidate_from_spec(f"{ROUTE}@{effort}")
    assert row["invocation_model_id"] == f"gemini-helium-{effort}"
    assert row["effort"] == effort
    assert row["discovery"] is True
    december = {"low": 34, "medium": 47, "high": 55, "xhigh": 59}[effort]
    assert row["benchmark_indexes"] == {shipped_catalog.load()["benchmark_index_version"]: december}
    with pytest.raises(Refused, match="probe-only"):
        candidates.declared_candidate("agy", f"gemini-helium-{effort}", effort)


def test_held_even_with_explicit_allow_or_signed_override():
    candidate = {
        "harness": "agy", "harness_version": "1.5.14", "model_id": "gemini-helium",
        "invocation_model_id": "gemini-helium-medium", "effort": "medium",
        "capabilities": ["builder"], "route_status": "available",
    }
    permission = {"role": "executor", "route": f"{ROUTE}@medium", "state": "allow"}
    policy = {"role_rules": [permission], "sources": {"role_rules": "user"}}
    result = routing.route({
        "role": "executor", "policy": {}, "user_policies": [policy],
        "candidates": [candidate], "manual_route": True,
        "policy_overrides": {routing.candidate_id(candidate): "fixture-verified-upstream"},
    })
    assert result["selected"] is None
    assert any(x["reason"] == route_policy.HELIUM_PROBE_ONLY for x in result["rejected"])
    assert route_policy.effective_role_state(candidate, "plan_reviewer", [policy])["state"] == "deny"


def test_manual_doctor_can_gather_evidence_but_auto_probe_cannot(monkeypatch):
    monkeypatch.setattr(adapters, "harness_version", lambda adapter: "1.5.14")
    monkeypatch.setattr(adapters, "installed", lambda adapter: True)
    monkeypatch.setattr(route_probe, "write_boundary_reason", lambda: None)
    monkeypatch.setattr(candidates, "live_user_policies", lambda *_: [])
    candidate = route_probe.candidate_from_spec(f"{ROUTE}@medium")
    adapter = adapters.load_all()["agy"]
    fp = route_probe.fingerprint(candidate, adapter)
    assert route_probe._static_refusal(candidate, adapter, fp, {"origin": "manual"}, {}) is None
    assert route_probe._static_refusal(candidate, adapter, fp, {"origin": "dispatch"}, {}) == (
        "route-denied", route_policy.HELIUM_PROBE_ONLY)
    deny = {"role_rules": [{"role": "executor", "route": f"{ROUTE}@medium", "state": "deny"}]}
    monkeypatch.setattr(candidates, "live_user_policies", lambda *_: [deny])
    assert route_probe._static_refusal(candidate, adapter, fp, {"origin": "manual"}, {})[0] == "route-denied"
