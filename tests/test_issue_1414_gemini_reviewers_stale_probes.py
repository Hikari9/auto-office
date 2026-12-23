"""#1414: Hydrogen@high is a code reviewer again, Neon has an agy reviewer launch profile, and doctor and
`office route policy` name a probe that went stale when agy was upgraded.

The real seed adapter, catalog and role policy run here. Only the installed-harness probes are stubbed: agy reads as
installed at a fake version. No model is called."""
import pytest

from office import adapters, candidates, db, doctor, route_policy, route_probe, routecmd, routing
from office.util import now_iso

INSTALLED = "1.2.3"
OLD = "1.0.0"
HYDROGEN_HIGH = "agy/gemini-4-hydrogen@high"
NEON_HIGH = "agy/gemini-4-neon@high"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(tmp_path / "runs.db"))
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "user-config.yaml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [])
    monkeypatch.setattr(adapters, "installed", lambda _a: True)
    monkeypatch.setattr(adapters, "route_version", lambda *_a: INSTALLED)
    monkeypatch.setattr(adapters, "harness_version", lambda _a: INSTALLED)
    return tmp_path


def _allow(*rules):
    """The user's live policy with exact allows; each rule is (role, route)."""
    return route_policy.user_policy({"routing": {"user_policy": {"role_rules": [
        {"role": role, "route": route, "state": "allow"} for role, route in rules]}}})


def _live(monkeypatch, *rules):
    policy = _allow(*rules)
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [policy])
    monkeypatch.setattr(candidates, "current_user_policies", lambda *_a, **_k: [policy])
    return policy


def _write_user_allow(tmp_path, *rules):
    lines = ["routing:", "  user_policy:", "    role_rules:"]
    for role, route in rules:
        lines += [f"    - role: {role}", f"      route: {route}", "      state: allow"]
    (tmp_path / "user-config.yaml").write_text("\n".join(lines) + "\n")


def _seed_pass(con, spec: str, version: str, *, vision: bool = False) -> None:
    """A passing exact probe (or vision proof) recorded on agy `version`."""
    cand = {**route_probe.candidate_from_spec(spec), "harness_version": version}
    adapter = route_probe._adapter(cand)
    if vision:
        from office import conformance
        con.execute("INSERT INTO capability_proofs(key, harness, harness_version, model, effort, adapter_hash, "
                    "capability, result, evidence_hash, details, proved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET harness=excluded.harness, harness_version=excluded.harness_version, model=excluded.model, effort=excluded.effort, adapter_hash=excluded.adapter_hash, capability=excluded.capability, result=excluded.result, evidence_hash=excluded.evidence_hash, details=excluded.details, proved_at=excluded.proved_at",
                    (conformance.key(cand, adapter, "vision"), "agy", version, cand["invocation_model_id"], cand["effort"],
                     adapters.adapter_hash(adapter), "vision", "pass", "x", "seeded", now_iso()))
        return
    fp = route_probe.fingerprint(cand, adapter)
    con.execute(
        "INSERT INTO route_probes(key, harness, harness_version, adapter_hash, profile, "
        "invocation_model_id, effort, result, reason_class, detail, probed_at, run_id, dispatch_id, attempt_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET harness=excluded.harness, harness_version=excluded.harness_version, adapter_hash=excluded.adapter_hash, profile=excluded.profile, invocation_model_id=excluded.invocation_model_id, effort=excluded.effort, result=excluded.result, reason_class=excluded.reason_class, detail=excluded.detail, probed_at=excluded.probed_at, run_id=excluded.run_id, dispatch_id=excluded.dispatch_id, attempt_id=excluded.attempt_id",
        (route_probe.key(cand, adapter), fp["harness"], fp["harness_version"], fp["adapter_hash"], fp["profile"],
         fp["invocation_model_id"], fp["effort"], "pass", None, "seeded pass", now_iso(), "run-1414", None, "att-1414"))


# ------------------------------------------------------------------ Neon reviewer profile

@pytest.mark.parametrize("effort, has_profile", [("low", False), ("medium", True), ("high", True), ("xhigh", False)])
def test_agy_reviewer_profile_launches_neon_medium_and_high_only(home, effort, has_profile):
    agy = adapters.load_all()["agy"]
    assert bool(adapters.profile_for(agy, "reviewer", f"gemini-4-neon-{effort}", effort)) is has_profile
    assert not adapters.profile_for(agy, "reviewer", "claude-opus-5-5-high", "high")  # other agy models still have none


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
def test_a_user_allow_of_neon_dispatches_as_a_reviewer_and_no_allow_does_not(home, monkeypatch, role):
    def neon_high():
        rows = routecmd.policy(role=role, effective=True).data["effective"]
        return next(r for r in rows if r["route"] == NEON_HIGH)

    bare = neon_high()
    assert bare["dispatches"] is False and bare["state"] == "deny" and bare["source"] == "shipped", bare
    assert "no launch profile" not in bare["dispatch_reason"], bare
    _write_user_allow(home, (role, "agy@1/gemini-4-neon@high"))
    allowed = neon_high()
    assert allowed["dispatches"] is True and allowed["state"] == "allow" and allowed["source"] == "user", allowed
    assert allowed["dispatch_reason"] == "ready"
    # Neon medium was never allowed: still denied.
    medium = next(r for r in routecmd.policy(role=role, effective=True).data["effective"]
                  if r["route"] == "agy/gemini-4-neon@medium")
    assert medium["dispatches"] is False


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
def test_routing_selects_allowed_neon_as_a_reviewer_and_rejects_it_without_the_allow(home, monkeypatch, role):
    def build(policies):
        built, _ = candidates.build_candidates(None, role, probe=False, user_policies=policies, allow_policies=policies)
        return [c for c in built if (c["model_id"], c["effort"]) == ("gemini-4-neon", "high")]

    # No user config: the launch form exists, and routing still rejects Neon on the shipped deny.
    neon = build([])
    assert neon, "Neon high has an agy reviewer launch form"
    refused = routing.route({"role": role, "candidates": neon, "user_policies": [], "allow_free_models": True})
    assert refused.get("selected") is None, refused
    assert any(r["category"] == "role-deny" and "deny by shipped" in r["reason"] for r in refused["rejected"]), refused
    policy = _allow((role, "agy@1/gemini-4-neon@high"))
    selected = routing.route({"role": role, "candidates": build([policy]), "user_policies": [policy],
                              "allow_free_models": True})
    assert selected["status"] == "selected", selected
    assert selected["candidate"]["model_id"] == "gemini-4-neon"


# ------------------------------------------------------------------ stale probe report

def _stale_lines(monkeypatch, *rules):
    _live(monkeypatch, *rules)
    with db.connect() as con:
        return doctor.stale_gemini_probe_lines(con)


def test_doctor_names_an_allowed_hydrogen_route_whose_last_pass_was_on_an_older_agy(home, monkeypatch):
    with db.connect() as con:
        _seed_pass(con, HYDROGEN_HIGH, OLD)
    lines = _stale_lines(monkeypatch, ("code_reviewer", "agy@1/gemini-4-hydrogen@high"))
    assert len(lines) == 1, lines
    assert lines[0].startswith("stale probe agy/gemini-4-hydrogen@high (allowed for code_reviewer): ")
    assert f"last exact conformance pass on agy {OLD}, installed agy {INSTALLED}" in lines[0]
    assert lines[0].endswith("re-probe: office doctor --probe-route agy/gemini-4-hydrogen@high")


def test_doctor_prints_the_stale_line_in_its_report(home, monkeypatch):
    monkeypatch.setattr(doctor, "_visual_capture_status", lambda: ("visual capture: stubbed", False))
    monkeypatch.setattr(doctor, "_effective_config", lambda: None)
    with db.connect() as con:
        _seed_pass(con, HYDROGEN_HIGH, OLD)
    _live(monkeypatch, ("code_reviewer", "agy@1/gemini-4-hydrogen@high"))
    res = doctor.doctor()
    assert [line for line in res.lines if line.startswith("stale probe agy/gemini-4-hydrogen@high")], res.lines


@pytest.mark.parametrize("name, seeded, rules", [
    ("fresh-on-installed", INSTALLED, [("code_reviewer", "agy@1/gemini-4-hydrogen@high")]),
    ("never-passed", None, [("code_reviewer", "agy@1/gemini-4-hydrogen@high")]),
    ("not-allowed", OLD, []),
    ("other-effort-allowed", OLD, [("code_reviewer", "agy@1/gemini-4-hydrogen@medium")]),
])
def test_doctor_stays_quiet_unless_an_allowed_route_went_stale(home, monkeypatch, name, seeded, rules):
    if seeded:
        with db.connect() as con:
            _seed_pass(con, HYDROGEN_HIGH, seeded)
    assert _stale_lines(monkeypatch, *rules) == [], name


def test_a_pass_on_the_installed_version_outranks_an_older_one(home, monkeypatch):
    with db.connect() as con:
        _seed_pass(con, HYDROGEN_HIGH, OLD)
        _seed_pass(con, HYDROGEN_HIGH, INSTALLED)
    assert _stale_lines(monkeypatch, ("code_reviewer", "agy@1/gemini-4-hydrogen@high")) == []


def test_doctor_names_a_shipped_allowed_neon_route_and_a_stale_vision_proof(home, monkeypatch):
    with db.connect() as con:
        _seed_pass(con, NEON_HIGH, OLD)  # Neon high is a shipped executor allow at L and XL
        _seed_pass(con, "agy/gemini-4-hydrogen@low", OLD, vision=True)
    lines = _stale_lines(monkeypatch, ("visual_reviewer", "agy@1/gemini-4-hydrogen@low"))
    neon = [line for line in lines if line.startswith("stale probe agy/gemini-4-neon@high ")]
    assert neon and f"agy {OLD}, installed agy {INSTALLED}" in neon[0]
    assert neon[0].endswith("re-probe: office doctor --probe-route agy/gemini-4-neon@high")
    vision = [line for line in lines if "vision proof" in line]
    assert vision == [f"stale probe agy/gemini-4-hydrogen@low vision proof (allowed for visual_reviewer): last pass on agy "
                      f"{OLD}, installed agy {INSTALLED}; re-probe: office doctor --probe-vision"]


def test_route_policy_names_the_stale_probe_on_a_row_blocked_only_by_it(home):
    _write_user_allow(home, ("executor", "agy@1/gemini-4-hydrogen@medium"))
    with db.connect() as con:
        _seed_pass(con, "agy/gemini-4-hydrogen@medium", OLD)

    def row():
        rows = routecmd.policy(role="executor", effective=True, size="S").data["effective"]
        return next(r for r in rows if r["route"] == "agy/gemini-4-hydrogen@medium")

    stale = row()
    assert stale["dispatches"] is False
    assert (f"cannot dispatch until a fresh exact probe passes: the probe is stale for agy {OLD} vs {INSTALLED}; "
            "run office doctor --probe-route agy/gemini-4-hydrogen@medium") in stale["dispatch_reason"], stale
    with db.connect() as con:
        _seed_pass(con, "agy/gemini-4-hydrogen@medium", INSTALLED)
    fresh = row()
    assert fresh["dispatches"] is True and "stale" not in fresh["dispatch_reason"], fresh


def test_route_policy_without_any_probe_keeps_the_plain_reason(home):
    _write_user_allow(home, ("executor", "agy@1/gemini-4-hydrogen@medium"))
    rows = routecmd.policy(role="executor", effective=True, size="S").data["effective"]
    reason = next(r for r in rows if r["route"] == "agy/gemini-4-hydrogen@medium")["dispatch_reason"]
    assert reason.endswith("cannot dispatch until a fresh exact probe passes") and "stale" not in reason


def _neon_row(role, size=None, route="agy/gemini-4-neon@high"):
    rows = routecmd.policy(role=role, effective=True, size=size).data["effective"]
    return next(r for r in rows if r["route"] == route)


@pytest.mark.parametrize("size", ["L", "XL"])
def test_route_policy_names_a_stale_probe_on_the_shipped_neon_executor_row(home, size):
    with db.connect() as con:
        _seed_pass(con, NEON_HIGH, OLD)
    row = _neon_row("executor", size)
    assert row["state"] == "allow" and row["dispatches"] is True, row
    assert (f"the probe is stale for agy {OLD} vs {INSTALLED}; run office doctor --probe-route {NEON_HIGH}"
            ) in row["dispatch_reason"], row
    with db.connect() as con:
        _seed_pass(con, NEON_HIGH, INSTALLED)
    fresh = _neon_row("executor", size)
    assert fresh["dispatches"] is True and fresh["dispatch_reason"] == "ready", fresh


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer"])
def test_route_policy_names_a_stale_probe_on_a_user_allowed_neon_reviewer_row(home, role):
    _write_user_allow(home, (role, NEON_HIGH))
    with db.connect() as con:
        _seed_pass(con, NEON_HIGH, OLD)
    row = _neon_row(role)
    assert row["state"] == "allow" and row["source"] == "user" and row["dispatches"] is True, row
    assert (f"the probe is stale for agy {OLD} vs {INSTALLED}; run office doctor --probe-route {NEON_HIGH}"
            ) in row["dispatch_reason"], row
    # The text matches what doctor prints for the same route.
    assert any(f"last exact conformance pass on agy {OLD}, installed agy {INSTALLED}; re-probe: "
               f"office doctor --probe-route {NEON_HIGH}" in line for line in _stale_lines_for(home)), _stale_lines_for(home)


def _stale_lines_for(home):
    with db.connect() as con:
        return doctor.stale_gemini_probe_lines(con)


def test_route_policy_keeps_the_plain_neon_reason_without_a_probe(home):
    assert _neon_row("executor", "L")["dispatch_reason"] == "ready"
