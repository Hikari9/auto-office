"""Gemini Helium took Hydrogen's executor slots behind the same gate and stays held everywhere else.

The shipped catalog, adapter and role policy run here. Only the installed-harness probes are stubbed (agy reads as
installed at a fake version). No model is called.
"""
from pathlib import Path

import pytest

from office import adapters, candidates, db, dispatch, doctor, executor_slates, route_policy, route_probe, routing
from office import hydrogen_trials as h
from office import shipped_catalog, state
from office.state import Refused
from office.util import now_iso

ROUTE = "agy/gemini-helium"
HYDROGEN = "agy/gemini-4-hydrogen"
INSTALLED = "1.2.3"
EXECUTOR_EFFORTS = ("low", "medium", "high")
SIZE_EFFORT = {"XS": "low", "S": "medium", "M": "high"}
RISK = {"size_class": "S", "blast_radius": "repo", "irreversible": False}
DESC = {"task_size": "S", "bounds": "bounded", "domain": "docs"}
PINNED_ON = {"routing": {"hydrogen_trials": {"enabled": True}}}
OTHER = "claude/claude-sonnet-5-5@medium"
NON_EXECUTOR_ROLES = ("code_reviewer", "plan_reviewer", "visual_reviewer", "planner", "worker")
REVIEW_SPECS = {"code_reviewer": "high", "plan_reviewer": "high", "visual_reviewer": "low"}
BLOCKED_ROLES = ("integration_reviewer", "worker", "planner", "browser_verifier", "closeout_verifier")
ALL_EFFORTS = ("low", "medium", "high", "xhigh")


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


def _spec_cand(model_route: str, effort: str, **extra) -> dict:
    """A route as a user's exact allow admits it: available once its exact probe has passed."""
    return {**route_probe.candidate_from_spec(f"{model_route}@{effort}"), "harness_version": INSTALLED,
            "capabilities": ["code"], "dispatchable": True, "route_status": "available",
            "quota": {"status": "ok"}, **extra}


def _policy(route: str, *, role: str = "executor", source: str = "user", **rule) -> dict:
    return {"denied": [], "role_rules": [{"role": role, "route": route, "state": "allow", **rule}],
            "strict_roles": [], "ceilings": {}, "ceiling_sources": {}, "overkill": [],
            "sources": {"role_rules": source}}


def _seed_pass(con, cand: dict) -> None:
    adapter = route_probe._adapter(cand)
    fp = route_probe.fingerprint(cand, adapter)
    con.execute(
        "INSERT INTO route_probes(key, harness, harness_version, adapter_hash, profile, "
        "invocation_model_id, effort, result, reason_class, detail, probed_at, run_id, dispatch_id, attempt_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET harness=excluded.harness, harness_version=excluded.harness_version, adapter_hash=excluded.adapter_hash, profile=excluded.profile, invocation_model_id=excluded.invocation_model_id, effort=excluded.effort, result=excluded.result, reason_class=excluded.reason_class, detail=excluded.detail, probed_at=excluded.probed_at, run_id=excluded.run_id, dispatch_id=excluded.dispatch_id, attempt_id=excluded.attempt_id",
        (route_probe.key(cand, adapter), fp["harness"], fp["harness_version"], fp["adapter_hash"], fp["profile"],
         fp["invocation_model_id"], fp["effort"], "pass", None, "seeded pass", now_iso(), "run-helium", None, "att-helium"))
    con.commit()


def _route(tmp_path, cand, policy, *, size="S", role="executor"):
    db_path = tmp_path / "runs.db"
    with db.connect(db_path) as con:
        _seed_pass(con, cand)
    return routing.route({"role": role, "run_gear": size, "size_class": size, "runs_db": str(db_path),
                          "candidates": [cand], "user_policies": [policy], "allow_free_models": True})


def _rejections(decision):
    return [r for r in decision.get("rejected", []) if r.get("category") == "hydrogen-safety"]


# ------------------------------------------------------------------ catalog and policy

@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
def test_shipped_row_is_resolvable_and_only_the_executor_efforts_pass_the_pin_boundary(effort, monkeypatch):
    monkeypatch.setattr(adapters, "harness_version", lambda adapter: "1.5.14")
    row = route_probe.candidate_from_spec(f"{ROUTE}@{effort}")
    assert row["invocation_model_id"] == f"gemini-helium-{effort}"
    assert row["effort"] == effort
    assert row["discovery"] is True
    december = {"low": 34, "medium": 47, "high": 55, "xhigh": 59}[effort]
    assert row["benchmark_indexes"] == {shipped_catalog.load()["benchmark_index_version"]: december}
    if effort in EXECUTOR_EFFORTS:
        assert candidates.declared_candidate("agy", f"gemini-helium-{effort}", effort)["effort"] == effort
    else:
        with pytest.raises(Refused, match="probe-only"):
            candidates.declared_candidate("agy", f"gemini-helium-{effort}", effort)
    for role in NON_EXECUTOR_ROLES:
        if role in REVIEW_SPECS and effort == REVIEW_SPECS[role]:
            assert candidates.declared_candidate("agy", f"gemini-helium-{effort}", effort, role=role)["effort"] == effort
        else:
            with pytest.raises(Refused, match="probe-only"):
                candidates.declared_candidate("agy", f"gemini-helium-{effort}", effort, role=role)


def test_december_comparison_clears_the_floors_with_no_exception_and_hydrogens_scores_remain():
    """The single dated snapshot (2026-12-19): Helium 34/47/55 at the efforts it runs with, Hydrogen 32/44/52."""
    index = executor_slates.POLICY["benchmark_index"]
    assert index == "Artificial Analysis Engineering Index (2026-12-19)"
    rows = {(r["model_id"], r["effort"]): r for r in candidates.catalog_rows() if r["invocation_harness"] == "agy"}
    for size, floor in {"XS": 27, "S": 33, "M": 36}.items():
        assert executor_slates.POLICY["floors"][size] == floor
        effort = SIZE_EFFORT[size]
        helium = rows[("gemini-helium", effort)]
        assert helium["benchmark_indexes"][index] == {"XS": 34, "S": 47, "M": 55}[size] >= floor
        assert executor_slates.benchmark_gate(helium, size, executor_slates.POLICY) is None
        assert executor_slates.floor_exception(helium, size, "executor", executor_slates.POLICY) is None
        hydrogen = rows[("gemini-4-hydrogen", effort)]
        assert hydrogen["benchmark_indexes"][index] == {"XS": 32, "S": 44, "M": 52}[size]
    assert not [x for x in executor_slates.POLICY["floor_exceptions"] if x["model_id"] == "gemini-helium"]
    for effort in ("low", "medium", "high", "xhigh"):  # no November score is borrowed or mixed in
        assert set(rows[("gemini-helium", effort)]["benchmark_indexes"]) == {index}


def test_executor_slates_moved_to_helium_and_everything_else_is_unchanged():
    def rows(field):
        return {size: [(r["rung"], r["model_id"], r["effort"], r["harness"], r.get("conditional", False))
                       for r in entries] for size, entries in executor_slates.POLICY[field].items()}

    executor = rows("executor_preferred")
    assert (1, "gemini-helium", "low", "agy", True) in executor["XS"]
    assert (2, "gemini-helium", "medium", "agy", True) in executor["S"]
    assert (1, "gemini-helium", "high", "agy", True) in executor["M"]
    assert not any(m == "gemini-4-hydrogen" for size in executor.values() for _, m, *_ in size)
    worker = rows("worker_preferred")
    assert (1, "gemini-4-hydrogen", "low", "agy", True) in worker["XS"]
    assert (3, "gemini-4-hydrogen", "medium", "agy", True) in worker["S"]
    assert (1, "gemini-4-hydrogen", "high", "agy", True) in worker["M"]
    assert not any(m == "gemini-helium" for size in worker.values() for _, m, *_ in size)
    assert executor_slates.POLICY["policy_version"] != "owner-xs-xl-peers-2026-12-19-ei-repin"


def test_helium_catalog_rows_describe_the_gate_and_stay_gate_controlled():
    rows = [r for r in candidates.catalog_rows() if r["model_id"] == "gemini-helium"]
    assert {r["effort"] for r in rows} == {"low", "medium", "high", "xhigh"}
    for row in rows:
        assert row["dispatchable"] is False  # gate-controlled, as Hydrogen's is
        assert "pending qualification" not in row["discovery_reason"]
        if row["effort"] in EXECUTOR_EFFORTS:
            assert "Hydrogen gate" in row["discovery_reason"]
        else:
            assert "xhigh is not an automatic executor effort" in row["discovery_reason"]
        assert "held for reviewer roles, XL and xhigh" not in row["discovery_reason"]
        assert "held for every reviewer role" not in row["discovery_reason"]


# ------------------------------------------------------------------ what Helium no longer blocks, what it still blocks

@pytest.mark.parametrize("effort", EXECUTOR_EFFORTS)
@pytest.mark.parametrize("size", [None, "XS", "S", "M", "L"])
def test_the_executor_role_at_low_medium_high_is_no_longer_blocked(effort, size):
    cand = {"harness": "agy", "model_id": "gemini-helium", "invocation_model_id": f"gemini-helium-{effort}", "effort": effort}
    assert route_policy.hard_model_block(cand, "executor", size) is None
    assert route_policy.effective_role_state(cand, "executor", [], size)["state"] != "deny"


@pytest.mark.parametrize("role", NON_EXECUTOR_ROLES)
@pytest.mark.parametrize("effort", EXECUTOR_EFFORTS)
def test_every_non_executor_role_stays_blocked_even_under_a_users_exact_allow(role, effort):
    cand = {"harness": "agy", "model_id": "gemini-helium", "invocation_model_id": f"gemini-helium-{effort}", "effort": effort}
    allow = _policy(f"{ROUTE}@{effort}", role=role)
    verdict = route_policy.effective_role_state(cand, role, [allow])
    if role in REVIEW_SPECS and effort == REVIEW_SPECS[role]:
        assert verdict["state"] == "allow" and h.user_allowed(verdict)
    else:
        assert verdict == {"state": "deny", "source": "hard-model-role-boundary", "reason": route_policy.HELIUM_PROBE_ONLY}
        assert not h.user_allowed(verdict)


@pytest.mark.parametrize("effort", EXECUTOR_EFFORTS)
def test_an_xl_executor_stays_blocked_even_under_a_users_exact_allow(effort):
    cand = {"harness": "agy", "model_id": "gemini-helium", "invocation_model_id": f"gemini-helium-{effort}", "effort": effort}
    allow = _policy(f"{ROUTE}@{effort}", sizes=["XL"])
    verdict = route_policy.effective_role_state(cand, "executor", [allow], "XL")
    assert verdict["state"] == "deny" and verdict["source"] == "hard-model-role-boundary"
    assert route_policy.effective_role_state(cand, "executor", [allow], "M")["state"] == "neutral"


@pytest.mark.parametrize("size", [None, "XS", "S", "M", "L", "XL"])
def test_xhigh_is_never_an_executor_even_under_a_users_exact_allow(size):
    cand = {"harness": "agy", "model_id": "gemini-helium", "invocation_model_id": "gemini-helium-xhigh", "effort": "xhigh"}
    verdict = route_policy.effective_role_state(cand, "executor", [_policy(f"{ROUTE}@xhigh")], size)
    assert verdict["state"] == "deny" and verdict["source"] == "hard-model-role-boundary"


def test_hydrogen_is_not_touched_by_the_helium_boundary():
    for role in ("executor", "code_reviewer", "plan_reviewer", "visual_reviewer"):
        for effort in ("low", "medium", "high", "xhigh"):
            cand = {"harness": "agy", "model_id": "gemini-4-hydrogen", "effort": effort,
                    "invocation_model_id": f"gemini-4-hydrogen-{effort}"}
            assert route_policy.hard_model_block(cand, role, "XL") is None
    cand = {"harness": "agy", "model_id": "gemini-4-hydrogen", "effort": "high", "invocation_model_id": "gemini-4-hydrogen-high"}
    allow = _policy(f"{HYDROGEN}@high", role="code_reviewer")
    assert h.user_allowed(route_policy.effective_role_state(cand, "code_reviewer", [allow]))


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer", "visual_reviewer"])
def test_a_reviewer_role_never_builds_a_helium_candidate_and_hydrogens_still_builds(home, role):
    effort = h.REVIEW_EFFORTS[role]
    allow = _policy(f"{HYDROGEN}@{effort}", role=role)
    allow["role_rules"].append({"role": role, "route": f"{ROUTE}@high", "state": "allow"})
    with db.connect() as con:
        built, skipped = candidates.build_candidates(con, role, probe=False, user_policies=[], allow_policies=[allow])
    helium_built = [(c["model_id"], c["effort"]) for c in built if h.gated_model(c) == h.HELIUM]
    if role == "visual_reviewer":
        # Visual review accepts @low only; @high allow is still denied by the boundary.
        assert helium_built == []
        assert any(s["category"] == "role-deny" and s["reason"] == route_policy.HELIUM_PROBE_ONLY
                   and s["candidate"].startswith("agy/gemini-helium@high") for s in skipped)
    else:
        assert helium_built == [("gemini-helium", effort)]
        assert any(s["category"] == "role-deny" and s["reason"] == route_policy.HELIUM_PROBE_ONLY
                   and s["candidate"].startswith("agy/gemini-helium@low") for s in skipped)
    assert [(c["model_id"], c["effort"]) for c in built if h.is_hydrogen(c)] == [("gemini-4-hydrogen", effort)]


def test_an_xl_task_builds_no_helium_executor_and_a_sized_one_does(home):
    def helium(size):
        built, _ = candidates.build_candidates(None, "executor", probe=False, user_policies=[], allow_policies=[],
                                               task_size=size, discovery={"enabled": True})
        return {c["effort"] for c in built if h.gated_model(c) == h.HELIUM}

    assert helium("S") == set(EXECUTOR_EFFORTS)  # never xhigh
    assert helium(None) == set(EXECUTOR_EFFORTS)
    assert helium("XL") == set()


# ------------------------------------------------------------------ routing: same gate, same table

def test_exact_user_allow_with_a_probe_pass_selects_helium_and_books_nothing(tmp_path):
    cand = _spec_cand(ROUTE, "medium")
    decision = _route(tmp_path, cand, _policy(f"{ROUTE}@medium"))
    assert decision["status"] == "selected", decision
    assert decision["selected"] == routing.candidate_id(cand)
    assert decision["candidate"]["hydrogen_user_allow"] is True and not _rejections(decision)
    with db.connect(tmp_path / "runs.db") as con:  # routing books nothing: dispatch does
        assert con.execute("SELECT COUNT(*) FROM hydrogen_trial_opportunities").fetchone()[0] == 0


@pytest.mark.parametrize("role", ["code_reviewer", "plan_reviewer", "visual_reviewer"])
def test_a_users_exact_allow_for_a_reviewer_role_does_not_select_helium(tmp_path, role):
    cand = _spec_cand(ROUTE, "high")
    decision = _route(tmp_path, cand, _policy(f"{ROUTE}@high", role=role), role=role)
    if role in ("code_reviewer", "plan_reviewer"):
        assert decision["status"] == "selected" and decision["selected"] == routing.candidate_id(cand)
        assert decision["candidate"]["hydrogen_user_allow"] is True
    else:
        assert decision["selected"] is None
        assert [(r["category"], r["reason"]) for r in decision["rejected"]] == [
            ("hydrogen-safety", f"Helium reviews only as the exact agy/{h.HELIUM}@low route")]


def test_a_users_exact_allow_does_not_select_an_xl_helium_executor(tmp_path):
    cand = _spec_cand(ROUTE, "high")
    decision = _route(tmp_path, cand, _policy(f"{ROUTE}@high"), size="XL")
    assert decision["selected"] is None
    assert any("Helium is excluded for XL" in r["reason"] for r in _rejections(decision)), decision["rejected"]


@pytest.mark.parametrize("size", ["XS", "S", "M", "L"])
def test_xhigh_is_rejected_for_an_executor_even_when_allowed_and_probed(tmp_path, size):
    cand = _spec_cand(ROUTE, "xhigh")
    decision = _route(tmp_path, cand, _policy(f"{ROUTE}@xhigh"), size=size)
    assert decision["selected"] is None
    assert [r["category"] for r in decision["rejected"]] == ["hydrogen-safety"]  # the gate's effort table says no first
    assert "@xhigh" in decision["rejected"][0]["reason"]


@pytest.mark.parametrize("effort,selected", [("low", True), ("medium", True), ("high", True), ("xhigh", False)])
def test_a_manual_route_reaches_the_policy_boundary_that_holds_xhigh(tmp_path, effort, selected):
    """--as takes any effort in the gate, so the hard model boundary is what keeps Helium xhigh from executing."""
    cand = _spec_cand(ROUTE, effort)
    db_path = tmp_path / "runs.db"
    with db.connect(db_path) as con:
        _seed_pass(con, cand)
    cid = routing.candidate_id(cand)
    decision = routing.route({"role": "executor", "run_gear": "S", "size_class": "S", "runs_db": str(db_path),
                              "candidates": [cand], "user_policies": [], "allow_free_models": True,
                              "manual_route": True, "declared_route": cid, "exact_route": cid})
    assert (decision["status"] == "selected") is selected, decision
    if not selected:
        assert [(r["category"], r["reason"]) for r in decision["rejected"]] == [("role-deny", route_policy.HELIUM_PROBE_ONLY)]


@pytest.mark.parametrize("size,effort,ok", [
    ("XS", "low", True), ("XS", "medium", False), ("S", "medium", True), ("S", "high", False),
    ("M", "high", True), ("M", "low", False), ("L", "high", True), ("L", "medium", False)])
def test_the_size_effort_table_is_hydrogens_for_helium_executors(tmp_path, size, effort, ok):
    cand = _spec_cand(ROUTE, effort)
    decision = _route(tmp_path, cand, _policy(f"{ROUTE}@{effort}"), size=size)
    assert (decision["status"] == "selected") is ok, decision
    (tmp_path / "hydrogen").mkdir()
    hydrogen = _route(tmp_path / "hydrogen", _spec_cand(HYDROGEN, effort), _policy(f"{HYDROGEN}@{effort}"), size=size)
    assert (hydrogen["status"] == "selected") is ok


# ------------------------------------------------------------------ gate parity, naming and pins

def _normalized(refusal, model, name):
    return None if refusal is None else tuple(
        part.replace("hydrogen_trials", "<config>").replace(model, "<model>").replace(name, "<name>")
        .replace(name.lower(), "<name>") for part in refusal)


@pytest.mark.parametrize("size", [None, "XS", "S", "M", "L", "XL", "XXL"])
@pytest.mark.parametrize("effort", [None, "none", "low", "medium", "high", "xhigh"])
@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_helium_executor_refusals_equal_hydrogens_with_the_model_named(size, effort, manual, allowed, enabled):
    config = {"routing": {"hydrogen_trials": {"enabled": enabled}}}

    def refusal(route, harness="agy"):
        cand = {**route_probe.candidate_from_spec(f"{route}@low"), "harness": harness, "effort": effort}
        return h.executor_refusal(cand, size=size, manual=manual, config=config, risk=RISK, descriptor=DESC,
                                  user_allowed=allowed)

    assert _normalized(refusal(ROUTE), "gemini-helium", "Helium") == _normalized(refusal(HYDROGEN), "gemini-4-hydrogen", "Hydrogen")
    assert _normalized(refusal(ROUTE, "claude"), "gemini-helium", "Helium") == _normalized(refusal(HYDROGEN, "claude"), "gemini-4-hydrogen", "Hydrogen")


def test_refusal_codes_and_messages_name_the_model_that_was_refused():
    helium, hydrogen = _spec_cand(ROUTE, "high"), _spec_cand(HYDROGEN, "high")
    code, message, next_step = h.executor_refusal(helium, size="XL", manual=True)
    assert code == "helium-xl-excluded" and "Helium" in message and "Hydrogen" not in message + next_step
    code, message, _ = h.executor_refusal(hydrogen, size="XL", manual=True)
    assert code == "hydrogen-xl-excluded" and "Hydrogen" in message and "Helium" not in message
    for size, tail in ((None, "no-task-size"), ("S", "effort-mismatch")):
        refused = h.executor_refusal(_spec_cand(ROUTE, "low"), size=size, manual=False, user_allowed=True)
        assert refused[0] == f"helium-{tail}" and "Hydrogen" not in " ".join(refused)
    assert h.executor_refusal(_spec_cand(ROUTE, "medium"), size="S", manual=False, config={}, risk=RISK,
                              descriptor=DESC)[0] == "helium-canary-disabled"
    assert h.executor_refusal(_spec_cand(ROUTE, "medium"), size="S", manual=False, config=PINNED_ON, risk={},
                              descriptor={})[0] == "helium-task-not-safe"
    assert h.route_refusal(_spec_cand(ROUTE, "high"), role="integration_reviewer", size="M", manual=False,
                           user_allowed=True) == (
        "Helium is an executor, a code, plan or visual reviewer only (never a worker, planner or other reviewer)")
    assert h.route_refusal(_spec_cand(ROUTE, "high"), role="code_reviewer", size=None, manual=False,
                           user_allowed=True) is None
    assert h.route_refusal(_spec_cand(ROUTE, "high"), role="code_reviewer", size=None, manual=False,
                           user_allowed=False) == (
        f"Helium review needs the user's exact allow of {ROUTE}@high for code_reviewer")
    assert h.route_refusal(_spec_cand(ROUTE, "medium"), role="code_reviewer", size=None, manual=False,
                           user_allowed=True) == f"Helium reviews only as the exact {ROUTE}@high route"
    # Hydrogen texts stay byte-identical to before.
    assert h.route_refusal(_spec_cand(HYDROGEN, "medium"), role="code_reviewer", size=None, manual=False,
                           user_allowed=True) == f"Hydrogen reviews only as the exact {HYDROGEN}@high route"
    assert h.route_refusal(_spec_cand(HYDROGEN, "high"), role="code_reviewer", size=None, manual=False,
                           user_allowed=False) == (
        f"Hydrogen review needs the user's exact allow of {HYDROGEN}@high for code_reviewer")
    assert h.route_refusal(_spec_cand(HYDROGEN, "high"), role="integration_reviewer", size=None, manual=False,
                           user_allowed=True) == (
        "Hydrogen is an executor, a code, plan or visual reviewer only (never a worker, planner or other reviewer)")


def test_manual_denial_names_the_model_and_asks_for_an_exact_probe(home):
    with db.connect() as con:
        code, message, next_step = h.manual_denial(con, _spec_cand(ROUTE, "medium"), role="executor", size="S")
        assert code == "helium-no-probe" and "Helium" in message and "Hydrogen" not in message
        assert next_step == "run office doctor --probe-route agy/gemini-helium@medium, then retry"
        _seed_pass(con, _spec_cand(ROUTE, "medium"))
        assert h.manual_denial(con, _spec_cand(ROUTE, "medium"), role="executor", size="S") is None
        code, _, next_step = h.manual_denial(con, _spec_cand(ROUTE, "medium"), role="code_reviewer", size="S", user_allowed=True)
        assert code == "helium-role-refused" and "exact allow" not in next_step
        code, _, next_step = h.manual_denial(con, _spec_cand(ROUTE, "high"), role="code_reviewer", size="S", user_allowed=False)
        assert code == "helium-role-refused" and next_step.endswith("or add the user's exact allow")
        code, _, next_step = h.manual_denial(con, _spec_cand(ROUTE, "high"), role="integration_reviewer", size="S", user_allowed=True)
        assert code == "helium-role-refused" and "exact allow" not in next_step
        code, _, next_step = h.manual_denial(con, _spec_cand(HYDROGEN, "medium"), role="executor", size="S")
        assert code == "hydrogen-no-probe" and next_step.startswith("run office doctor --probe-route agy/gemini-4-hydrogen@medium")
        code, _, next_step = h.manual_denial(None, _spec_cand(HYDROGEN, "medium"), role="plan_reviewer", size="S")
        assert code == "hydrogen-role-refused" and next_step.endswith("or add the user's exact allow")


def _size(monkeypatch, size):
    monkeypatch.setattr(candidates.state, "get_run", lambda *_: {"risk": {"size_class": size}} if size else {})
    monkeypatch.setattr(candidates.state, "get_task", lambda *_: {"descriptor": {"task_size": size}} if size else {})


def _pass_for(model, effort):
    cand = candidates.declared_candidate("agy", model, effort)
    with db.connect() as con:
        _seed_pass(con, cand)


def _decide(spec):
    return candidates.declared_decision(spec, role="executor", config={}, run_id="r1", scope="T1")


@pytest.mark.parametrize("size", ["XS", "S", "M", "L"])
@pytest.mark.parametrize("model", ["gemini-helium", "gemini-4-hydrogen"])
@pytest.mark.parametrize("effort", EXECUTOR_EFFORTS)
def test_an_explicit_as_pin_dispatches_for_helium_and_hydrogen_alike_after_a_probe_pass(home, monkeypatch, size, model, effort):
    _size(monkeypatch, size)
    _pass_for(model, effort)
    assert _decide(f"agy/{model}@{effort}")["candidate"]["model_id"] == model


@pytest.mark.parametrize("model,prefix", [("gemini-helium", "helium"), ("gemini-4-hydrogen", "hydrogen")])
@pytest.mark.parametrize("effort", EXECUTOR_EFFORTS)
def test_an_xl_pin_is_refused_with_the_models_own_code(home, monkeypatch, model, prefix, effort):
    _size(monkeypatch, "XL")
    with pytest.raises(Refused) as xl:
        _decide(f"agy/{model}@{effort}")
    assert xl.value.category == f"{prefix}-xl-excluded"


def test_a_pin_without_an_effort_is_refused_for_both_models_with_the_models_own_code(home, monkeypatch):
    _size(monkeypatch, "S")
    with pytest.raises(Refused) as helium:
        candidates.declared_candidate("agy", "gemini-helium", None, role="executor")
    assert helium.value.category == "helium-effort-missing" and "Hydrogen" not in helium.value.message
    named = candidates.declared_candidate("agy", "gemini-4-hydrogen", None, role="executor")
    assert named["effort"] == "none"  # Hydrogen's gate refuses it as hydrogen-effort-missing
    code, _, _ = h.executor_refusal(named, size="S", manual=True)
    assert code == "hydrogen-effort-missing"


@pytest.mark.parametrize("model,prefix", [("gemini-helium", "helium"), ("gemini-4-hydrogen", "hydrogen")])
def test_pin_refusals_carry_the_model_in_their_code(home, monkeypatch, model, prefix):
    _size(monkeypatch, "S")
    with pytest.raises(Refused) as unprobed:
        _decide(f"agy/{model}@medium")
    assert unprobed.value.category == f"{prefix}-no-probe"
    _size(monkeypatch, None)
    with pytest.raises(Refused) as unsized:
        candidates.declared_decision(f"agy/{model}@high", role="executor", config={}, run_id=None, scope=None)
    assert unsized.value.category == f"{prefix}-no-task-size"


def test_a_helium_pin_for_xhigh_or_a_reviewer_stays_refused_and_hydrogens_does_not(home, monkeypatch):
    _size(monkeypatch, "S")
    with pytest.raises(Refused, match="probe-only"):
        candidates.declared_decision(f"{ROUTE}@xhigh", role="executor", config={}, run_id="r1", scope="T1")
    for role in ("code_reviewer", "plan_reviewer"):
        with pytest.raises(Refused) as no_allow:
            candidates.declared_decision(f"{ROUTE}@high", role=role, config={}, run_id="r1", scope="T1")
        assert no_allow.value.category == "helium-role-refused"
    with pytest.raises(Refused, match="probe-only"):
        candidates.declared_decision(f"{ROUTE}@high", role="visual_reviewer", config={}, run_id="r1", scope="T1")
    with pytest.raises(Refused, match="probe-only"):
        candidates.declared_decision(f"{ROUTE}@high", role="integration_reviewer", config={}, run_id="r1", scope="T1")
    _pass_for("gemini-4-hydrogen", "xhigh")
    assert _decide(f"{HYDROGEN}@xhigh")["candidate"]["effort"] == "xhigh"  # Hydrogen's pin takes any effort, as before


# ------------------------------------------------------------------ probes

def test_manual_doctor_can_gather_evidence_and_dispatch_probes_serve_only_the_executor_efforts(monkeypatch):
    monkeypatch.setattr(adapters, "harness_version", lambda adapter: "1.5.14")
    monkeypatch.setattr(adapters, "installed", lambda adapter: True)
    monkeypatch.setattr(route_probe, "write_boundary_reason", lambda: None)
    monkeypatch.setattr(candidates, "live_user_policies", lambda *_: [])
    adapter = adapters.load_all()["agy"]

    def refusal(effort, origin, role=None):
        cand = route_probe.candidate_from_spec(f"{ROUTE}@{effort}")
        ctx = {"origin": origin, **({"role": role} if role else {})}
        return route_probe._static_refusal(cand, adapter, route_probe.fingerprint(cand, adapter), ctx, {})

    for effort in ("low", "medium", "high", "xhigh"):
        assert refusal(effort, "manual") is None
    for review_role, review_effort in REVIEW_SPECS.items():
        assert refusal(review_effort, "manual", review_role) is None
    for effort in EXECUTOR_EFFORTS:
        assert refusal(effort, "dispatch") is None
        assert refusal(effort, "dispatch", "executor") is None
        for review_role, review_effort in REVIEW_SPECS.items():
            refused = refusal(effort, "dispatch", review_role)
            assert refused is not None and refused[0] == "route-denied"
            if effort == review_effort:
                assert "no automatic reviewer discovery" in refused[1]
            else:
                assert refused[1] == route_policy.HELIUM_PROBE_ONLY
            assert refusal(effort, "preflight", review_role)[0] == "route-denied"
    assert refusal("xhigh", "dispatch") == ("route-denied", route_policy.HELIUM_PROBE_ONLY)
    assert refusal("xhigh", "dispatch", "code_reviewer") == ("route-denied", route_policy.HELIUM_PROBE_ONLY)
    assert refusal("high", "dispatch", "integration_reviewer") == ("route-denied", route_policy.HELIUM_PROBE_ONLY)
    deny = {"role_rules": [{"role": "executor", "route": f"{ROUTE}@medium", "state": "deny"}]}
    monkeypatch.setattr(candidates, "live_user_policies", lambda *_: [deny])
    assert refusal("medium", "manual")[0] == "route-denied"
    deny_high = {"role_rules": [{"role": "executor", "route": f"{ROUTE}@high", "state": "deny"}]}
    monkeypatch.setattr(candidates, "live_user_policies", lambda *_: [deny_high])
    assert refusal("high", "manual")[0] == "route-denied"


# ------------------------------------------------------------------ the ledger counts each model on its own

def _book(con, run, model, *, experiment=True):
    with db.transaction(con):
        return h.book(con, run, "T1", OTHER, experiment=experiment, fallback_route=OTHER, model=model)


def _warm(con, n=19):
    for i in range(n):
        assert not _book(con, f"prior-{i}", None, experiment=False)["experimental"]


def test_a_hydrogen_opportunity_does_not_consume_heliums_rolling_cap_and_the_reverse(tmp_path):
    with db.connect(tmp_path / "runs.db") as con:
        _warm(con)
        assert [_book(con, f"hy-{i}", h.MODEL)["experimental"] for i in range(3)] == [True] * 3
        assert _book(con, "hy-4", h.MODEL)["blocked"] == "rolling-cap"
        # Hydrogen's cap is spent; Helium has its own three.
        assert h.snapshot(con, h.HELIUM)["trial_used"] == 0 and h.snapshot(con, h.MODEL)["trial_used"] == 3
        assert [_book(con, f"he-{i}", h.HELIUM)["experimental"] for i in range(3)] == [True] * 3
        assert _book(con, "he-4", h.HELIUM)["blocked"] == "rolling-cap"
        assert _book(con, "hy-5", h.MODEL)["blocked"] == "rolling-cap"
        assert h.snapshot(con, h.HELIUM)["trial_used"] == 3 and h.snapshot(con, h.MODEL)["trial_used"] == 3


def test_the_per_run_trial_cap_is_per_model(tmp_path):
    with db.connect(tmp_path / "runs.db") as con:
        _warm(con)
        assert _book(con, "R", h.MODEL)["experimental"]
        assert _book(con, "R", h.HELIUM)["experimental"]
        assert _book(con, "R", h.HELIUM)["blocked"] == "one-trial-per-run"
        assert _book(con, "R", h.MODEL)["blocked"] == "one-trial-per-run"


def test_a_row_with_no_model_is_hydrogens(tmp_path):
    with db.connect(tmp_path / "runs.db") as con:
        with db.transaction(con):
            con.execute("INSERT INTO hydrogen_trial_opportunities(id, run_id, task_id, selected_route, experimental, created_at) "
                        "VALUES ('legacy','R','T','x',1,?)", (now_iso(),))
            con.execute("INSERT INTO hydrogen_trial_opportunities(id, run_id, task_id, selected_route, experimental, "
                        "created_at, canary) VALUES ('legacy-canary','R2','T','x',1,?,1)", (now_iso(),))
        assert h.snapshot(con)["trial_used"] == 1 and h.snapshot(con, h.HELIUM)["trial_used"] == 0
        assert h.canary_spent(con) == 1 and h.canary_spent(con, h.HELIUM) == 0
        assert h._run_canaries(con, "R2") == 1 and h._run_canaries(con, "R2", h.HELIUM) == 0


def test_canary_budget_and_per_run_canary_are_counted_per_model(tmp_path):
    with db.connect(tmp_path / "runs.db") as con:
        for i in range(3):
            with db.transaction(con):
                assert h.book_canary(con, f"H{i}", "T", OTHER, 3, h.MODEL)["canary"] is True
        assert h.canary_spent(con, h.MODEL) == 3 and h.canary_spent(con, h.HELIUM) == 0
        assert h.canary_progress(con, 3, h.MODEL)["complete"] is True
        assert h.canary_progress(con, 3, h.HELIUM) == {"budget": 3, "spent": 0, "remaining": 3, "complete": False}
        run = {"id": "R9", "gates": {"code_review": True}, "risk": RISK}
        task = {"id": "T1", "descriptor": DESC}
        assert not h.canary_active(con, PINNED_ON, run, task, 3, h.MODEL)
        assert h.canary_active(con, PINNED_ON, run, task, 3, h.HELIUM)
        with db.transaction(con):
            booked = h.book_canary(con, "R9", "T", OTHER, 3, h.HELIUM)
        assert booked["canary"] is True and booked["spent"] == 1
        assert not h.canary_active(con, PINNED_ON, run, task, 3, h.HELIUM)  # one per run, for Helium
        # Helium's canary in R9 left Hydrogen's room (a budget of 4 over its 3 spent) untouched.
        assert h.canary_active(con, PINNED_ON, run, task, 4, h.MODEL)


def test_a_hydrogen_canary_in_a_run_does_not_use_that_runs_helium_canary(tmp_path):
    with db.connect(tmp_path / "runs.db") as con:
        with db.transaction(con):
            h.book_canary(con, "R1", "T", OTHER, 10, h.MODEL)
        assert h._run_canaries(con, "R1", h.HELIUM) == 0
        with db.transaction(con):
            assert h.book_canary(con, "R1", "T", OTHER, 10, h.HELIUM)["blocked"] is None


def _canary_decision(model_route, effort="medium", model=None):
    cand = {**route_probe.candidate_from_spec(f"{model_route}@{effort}"), "hydrogen_user_allow": True}
    return {"status": "selected", "selected": f"{model_route}@{effort}", "candidate": cand,
            "hydrogen_canary": {"budget": 10, "spent": 0, **({"model": model} if model else {})}}


def _settle(con, monkeypatch, run, decision, budget=10, *, task_size="S"):
    monkeypatch.setattr(state, "pinned_config", lambda r: PINNED_ON)
    monkeypatch.setattr(h, "live_budget", lambda r: budget)
    with db.transaction(con):
        return dispatch.settle_discovery(con, run, {"id": "T1", "descriptor": {**DESC, "task_size": task_size}},
                                         decision, launching=True)


def _run(rid="R1"):
    return {"id": rid, "gates": {"code_review": True}, "risk": RISK, "repo_root": None}


def test_settle_books_a_helium_canary_against_helium_only(tmp_path, monkeypatch, home):
    with db.connect() as con:
        settled = _settle(con, monkeypatch, _run("R1"), _canary_decision(ROUTE, model=h.HELIUM))
        assert settled["hydrogen_counter"]["canary"] is True and settled["hydrogen_counter"]["spent"] == 1
        rows = [tuple(r) for r in con.execute("SELECT experimental, canary, model FROM hydrogen_trial_opportunities")]
        assert rows == [(1, 1, "gemini-helium")]
        assert h.canary_spent(con, h.HELIUM) == 1 and h.canary_spent(con, h.MODEL) == 0
        hydrogen = _settle(con, monkeypatch, _run("R2"), _canary_decision(HYDROGEN))
        assert hydrogen["hydrogen_counter"]["spent"] == 1  # Hydrogen's own first, not 2
        assert h.canary_spent(con, h.HELIUM) == 1 and h.canary_spent(con, h.MODEL) == 1


def test_an_automatic_helium_launch_without_a_trial_is_refused_with_its_own_code(home, monkeypatch):
    cand = _spec_cand(ROUTE, "medium")
    decision = {"status": "selected", "selected": routing.candidate_id(cand), "candidate": {**cand, "hydrogen_user_allow": False}}
    with db.connect() as con, pytest.raises(Refused) as refused:
        _settle(con, monkeypatch, _run(), decision)
    assert "Helium" in refused.value.message and "Hydrogen" not in refused.value.message
    assert getattr(refused.value, "category", None) == "helium-trial-required"


def _trial_decision(model_route, effort="medium"):
    cand = {**route_probe.candidate_from_spec(f"{model_route}@{effort}"), "route_status": "probe-passed", "probe_key": "k"}
    fallback_cand = _spec_cand("claude/claude-sonnet-5-5", "medium")
    fallback = {"status": "selected", "selected": OTHER, "candidate": fallback_cand}
    return {"status": "selected", "selected": f"{model_route}@{effort}", "candidate": cand,
            "discovery_link": {"attempt_id": "att-1", "candidate": f"{model_route}@{effort}", "probe_key": "k",
                               "policy_digest": "d", "intent": "trial"},
            "trial": {"fallback": fallback, "reason": "discovery"}}


def test_a_helium_trial_is_booked_against_helium_and_blocked_on_its_own_cap(tmp_path, monkeypatch, home):
    monkeypatch.setattr(dispatch, "_trial_blocked", lambda *a, **k: None)
    monkeypatch.setattr(route_probe, "status", lambda con, cand, **k: {"result": "pass"})
    monkeypatch.setattr(executor_slates, "benchmark_gate", lambda *a, **k: None)
    with db.connect() as con:
        _warm(con)
        for i in range(3):
            settled = _settle(con, monkeypatch, _run(f"HE{i}"), _trial_decision(ROUTE))
            assert settled["trial_record"]["route"] == f"{ROUTE}@medium" and settled["hydrogen_counter"]["experimental"]
        fourth = _settle(con, monkeypatch, _run("HE3"), _trial_decision(ROUTE))
        assert "trial_record" not in fourth and fourth["discovery_link"]["blocked"] == "rolling-cap"
        # Hydrogen's trials are untouched by Helium's three.
        hydrogen = _settle(con, monkeypatch, _run("HY0"), _trial_decision(HYDROGEN))
        assert hydrogen["trial_record"]["route"] == f"{HYDROGEN}@medium"
        models = [r[0] for r in con.execute("SELECT model FROM hydrogen_trial_opportunities WHERE experimental=1 ORDER BY seq")]
        assert models == ["gemini-helium"] * 3 + ["gemini-4-hydrogen"]


# ------------------------------------------------------------------ the canary preference is per model in routing

def _canary_route(tmp_path, canary, specs):
    cands = [_spec_cand(spec, "medium") for spec in specs] + [_spec_cand("claude/claude-sonnet-5-5", "medium")]
    db_path = tmp_path / "runs.db"
    with db.connect(db_path) as con:
        for cand in cands[:-1]:
            _seed_pass(con, cand)
    policy = {"denied": [], "role_rules": [{"role": "executor", "route": f"{spec}@medium", "state": "allow"}
                                           for spec in (*specs, "claude/claude-sonnet-5-5")],
              "strict_roles": [], "ceilings": {}, "ceiling_sources": {}, "overkill": [], "sources": {"role_rules": "user"}}
    return routing.route({"role": "executor", "run_gear": "S", "size_class": "S", "runs_db": str(db_path),
                          "candidates": cands, "user_policies": [policy], "allow_free_models": True,
                          "preferred_seed": [{"model_id": "claude-sonnet-5-5", "effort": "medium", "harness": "claude"}],
                          "slate_anchor": True, "hydrogen_canary": canary}), cands


def test_the_canary_prefers_the_model_it_was_counted_for(tmp_path):
    both = (ROUTE, HYDROGEN)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    decision, cands = _canary_route(tmp_path / "a", {"budget": 10, "spent": 0, "model": "gemini-helium"}, both)
    helium = routing.candidate_id(cands[0])
    assert decision["selected"] == helium and decision["slate"][0]["reason"] == "helium canary 1/10"
    assert decision["hydrogen_canary"]["route"] == helium and decision["hydrogen_canary"]["model"] == "gemini-helium"
    decision, cands = _canary_route(tmp_path / "b", {"budget": 10, "spent": 0}, both)
    assert decision["selected"] == routing.candidate_id(cands[1])  # no model key: Hydrogen's, as before
    assert decision["slate"][0]["reason"] == "hydrogen canary 1/10" and "model" not in decision["hydrogen_canary"]


# ------------------------------------------------------------------ quota and doctor

def test_agy_quota_attribution_reads_helium_as_the_gemini_family_so_the_reserve_applies():
    quota = {"status": "ok", "tightest_remaining_percent": 90, "families": {
        "gemini": {"status": "ok", "tightest_remaining_percent": 4},
        "gemini-4": {"status": "ok", "tightest_remaining_percent": 70},
        "claude": {"status": "ok", "tightest_remaining_percent": 85}}}
    for model, invocation in (("gemini-helium", "gemini-helium-medium"), ("gemini-helium", "gemini-helium")):
        cand = {"harness": "agy", "model_id": model, "invocation_model_id": invocation}
        assert candidates.model_family(cand["model_id"]) == candidates.model_family(cand["invocation_model_id"]) == "gemini"
        scoped = candidates.quota_for_candidate(cand, quota)
        assert scoped["tightest_remaining_percent"] == 4
        assert routing._quota_gate({**cand, "quota": scoped}, 20) == (6, "projected quota crosses the protected reserve", "quota")
    hydrogen = candidates.quota_for_candidate({"harness": "agy", "model_id": "gemini-4-hydrogen"}, quota)
    assert hydrogen["tightest_remaining_percent"] == 70  # Hydrogen keeps its own generation key


def test_doctors_stale_probe_list_includes_helium(home, monkeypatch):
    assert "gemini-helium" in doctor.GEMINI_PROBED_MODELS
    policy = route_policy.user_policy({"routing": {"user_policy": {"role_rules": [
        {"role": "executor", "route": f"{ROUTE}@medium", "state": "allow"}]}}})
    monkeypatch.setattr(candidates, "current_user_policies", lambda *_a, **_k: [policy])
    with db.connect() as con:
        old = {**route_probe.candidate_from_spec(f"{ROUTE}@medium"), "harness_version": "1.0.0"}
        _seed_pass(con, old)
        lines = doctor.stale_gemini_probe_lines(con)
    assert len(lines) == 1, lines
    assert lines[0].startswith("stale probe agy/gemini-helium@medium (allowed for executor): ")
    assert lines[0].endswith("re-probe: office doctor --probe-route agy/gemini-helium@medium")


# ------------------------------------------------------------------ trial fallbacks, window, route_role canary, route policy view

@pytest.mark.parametrize("candidate_route,fallback_route,expected", [
    (ROUTE, "claude/claude-sonnet-5-5", None),
    (ROUTE, ROUTE, "fallback-must-be-known-working-non-helium"),
    (ROUTE, HYDROGEN, "fallback-must-be-known-working-non-helium"),
    (HYDROGEN, HYDROGEN, "fallback-must-be-known-working-non-hydrogen"),
    (HYDROGEN, ROUTE, "fallback-must-be-known-working-non-hydrogen"),
    (HYDROGEN, "claude/claude-sonnet-5-5", None)])
def test_a_gated_trials_fallback_must_be_a_known_working_non_gated_route(monkeypatch, candidate_route, fallback_route, expected):
    monkeypatch.setattr(route_probe, "status", lambda con, cand, **k: {"result": "pass"})
    monkeypatch.setattr(executor_slates, "benchmark_gate", lambda *a, **k: None)
    candidate = _spec_cand(candidate_route, "medium")
    fallback = {"status": "selected", "selected": "x", "candidate": _spec_cand(fallback_route, "medium")}
    refusal = h.trial_refusal(None, _run(), {"id": "T1", "descriptor": DESC}, candidate, fallback, PINNED_ON)
    assert refusal == expected


def test_the_window_is_shared_so_old_trials_age_out_of_it_whichever_model_ran_them(tmp_path):
    with db.connect(tmp_path / "runs.db") as con:
        _warm(con)
        assert _book(con, "he-first", h.HELIUM)["experimental"]
        for i in range(2):
            assert _book(con, f"hy-{i}", h.MODEL)["experimental"]
        assert h.snapshot(con, h.HELIUM) == {**h.snapshot(con, h.HELIUM), "previous": 19, "trial_used": 1, "cold_start": False}
        # Ordinary launches of any route slide the last-19 window: Helium's first trial leaves it before Hydrogen's two.
        for i in range(16):
            _book(con, f"later-{i}", None, experiment=False)
        assert (h.snapshot(con, h.HELIUM)["trial_used"], h.snapshot(con, h.MODEL)["trial_used"]) == (1, 2)
        _book(con, "later-16", None, experiment=False)
        assert (h.snapshot(con, h.HELIUM)["trial_used"], h.snapshot(con, h.MODEL)["trial_used"]) == (0, 2)
        _book(con, "later-17", None, experiment=False)
        assert (h.snapshot(con, h.HELIUM)["trial_used"], h.snapshot(con, h.MODEL)["trial_used"]) == (0, 1)


def test_a_legacy_row_with_no_model_spends_hydrogens_cap_in_book_and_not_heliums(tmp_path):
    with db.connect(tmp_path / "runs.db") as con:
        _warm(con)
        with db.transaction(con):
            for i in range(3):
                con.execute("INSERT INTO hydrogen_trial_opportunities(id, run_id, task_id, selected_route, experimental, "
                            "created_at) VALUES (?,?,?,?,1,?)", (f"legacy{i}", f"L{i}", "T", OTHER, now_iso()))
        assert _book(con, "new-he", h.HELIUM)["experimental"]
        assert _book(con, "new-hy", h.MODEL)["blocked"] == "rolling-cap"
        assert _book(con, "new-none", None)["experimental"] is False  # an ordinary launch is never a trial


class _Routed(Exception):
    pass


def _canary_request(monkeypatch, allowed, *, budget=10, hydrogen_spent=0):
    """The request route_role hands to routing.route for a safe S executor task, captured at the routing seam."""
    policy = {"denied": [], "role_rules": [{"role": "executor", "route": f"{route}@medium", "state": "allow"}
                                           for route in allowed],
              "strict_roles": [], "ceilings": {}, "ceiling_sources": {}, "overkill": [], "sources": {"role_rules": "user"}}
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [policy])
    monkeypatch.setattr(candidates.state, "get_task", lambda *_a, **_k: {"scope": ["a.py"], "descriptor": {}})
    monkeypatch.setattr(candidates, "_effective_task_descriptor", lambda *_a, **_k: dict(DESC))
    monkeypatch.setattr(h, "live_budget", lambda run: budget)
    seen = {}

    def capture(request, **_kwargs):
        seen["request"] = request
        raise _Routed

    monkeypatch.setattr(routing, "route", capture)
    run = {"id": "r1", "gear": "S", "risk": RISK, "gates": {"code_review": True}}
    with db.connect() as con:
        for i in range(hydrogen_spent):
            with db.transaction(con):
                h.book_canary(con, f"old{i}", "T", OTHER, budget, h.MODEL)
        with pytest.raises(_Routed):
            candidates.route_role(con, PINNED_ON, run, "executor", task_id="T1", probe=False)
    return seen["request"]


def test_route_role_gives_the_canary_to_the_model_whose_route_the_user_allowed(home, monkeypatch):
    # Hydrogen has canary room but no allowed route here: it must not hide Helium's canary.
    request = _canary_request(monkeypatch, [ROUTE])
    assert request["hydrogen_canary"] == {"budget": 10, "spent": 0, "remaining": 10, "complete": False, "model": "gemini-helium"}


def test_route_role_prefers_hydrogens_canary_while_it_has_room_and_then_helium(home, monkeypatch):
    both = [ROUTE, HYDROGEN]
    first = _canary_request(monkeypatch, both)
    assert "model" not in first["hydrogen_canary"]  # Hydrogen, exactly as before
    spent = _canary_request(monkeypatch, both, budget=3, hydrogen_spent=3)
    assert spent["hydrogen_canary"]["model"] == "gemini-helium" and spent["hydrogen_canary"]["spent"] == 0


def test_route_role_adds_no_canary_when_no_gated_route_is_allowed(home, monkeypatch):
    assert "hydrogen_canary" not in _canary_request(monkeypatch, [])


def test_route_policy_shows_heliums_own_rules_and_leaves_hydrogens_text_alone(home):
    from office import routecmd
    rows = {r["route"]: r for r in routecmd.policy(role="executor", effective=True, size="S").data["effective"]}
    helium = rows[f"{ROUTE}@medium"]
    assert helium["dispatches"] is False and helium["technical_dispatchable"] is False
    assert helium["dispatch_reason"].startswith("automatic Helium canary is disabled pending exact qualification; "
                                                "Helium executes XS-L tasks (low, medium and high, never xhigh or XL) "
                                                "and reviews code and plans (@high) and visuals (@low) only as the "
                                                "exact user-allowed agy/gemini-helium route for that role; "
                                                "never a planner, worker or other reviewer; ")
    assert "executor only" not in helium["dispatch_reason"]
    assert "(counted per model)" in helium["dispatch_reason"] and "Hydrogen" not in helium["dispatch_reason"]
    assert rows[f"{ROUTE}@xhigh"]["dispatches"] is False
    hydrogen = rows[f"{HYDROGEN}@medium"]["dispatch_reason"]
    assert hydrogen.startswith("automatic Hydrogen canary is disabled pending exact qualification; "
                               "Hydrogen executes XS-L tasks and reviews code and plans (@high) and visuals (@low) only as the exact "
                               "user-allowed agy/gemini-4-hydrogen route for that role; never XL; ")
    assert "Helium" not in hydrogen
    reviewer = {r["route"]: r for r in routecmd.policy(role="code_reviewer", effective=True).data["effective"]}
    assert reviewer[f"{ROUTE}@high"]["state"] == "neutral" and reviewer[f"{ROUTE}@high"]["dispatches"] is False
    assert "executor only" not in reviewer[f"{ROUTE}@high"]["dispatch_reason"]
    assert reviewer[f"{ROUTE}@low"]["state"] == "deny" and reviewer[f"{ROUTE}@low"]["dispatches"] is False


@pytest.mark.parametrize("cand", [
    {"model_id": "gemini-helium"}, {"invocation_model_id": "gemini-helium-high"}, {"alias_resolved_to": "gemini-helium"},
    {"model_id": "google/gemini-helium"}, {"invocation_model_id": "models/Gemini-Helium-Medium"},
    {"model_id": "x", "lineage_key": "google/gemini-helium"}])
def test_every_spelling_of_helium_is_recognized_so_the_boundary_and_gate_cannot_be_dodged(cand):
    assert route_policy.is_helium(cand) and h.gated_model(cand) == h.HELIUM
    assert route_policy.hard_model_block({**cand, "effort": "low"}, "code_reviewer") == route_policy.HELIUM_PROBE_ONLY


@pytest.mark.parametrize("cand", [{"model_id": "gemini-4-hydrogen"}, {"invocation_model_id": "gemini-4-hydrogen-high"},
                                  {"model_id": "gemini-4-neon"}, {"model_id": "gemini-helium-2"}, {}])
def test_other_models_are_not_helium(cand):
    assert not route_policy.is_helium(cand)
    assert h.gated_model(cand) == (h.MODEL if "hydrogen" in str(cand) else None)


def test_the_model_column_is_part_of_the_schema_and_its_version_moved(tmp_path):
    assert db.SCHEMA_VERSION >= 22  # the version records the added column (the additive pass still migrates old files)
    with db.connect(tmp_path / "runs.db") as con:
        assert "model" in db.column_names(con, "hydrogen_trial_opportunities")


# ------------------------------------------------------------------ Helium reviewer roles (#1774)

def _write_user_rules(tmp_path, *rules):
    lines = ["routing:", "  user_policy:", "    role_rules:"]
    for rule in rules:
        lines.append(f"    - role: {rule['role']}")
        lines.append(f"      route: {rule['route']}")
        lines.append(f"      state: {rule.get('state', 'allow')}")
        if rule.get("wildcard"):
            lines.append("      wildcard: true")
        if "sizes" in rule:
            lines.append(f"      sizes: [{', '.join(rule['sizes'])}]")
    (tmp_path / "user-config.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _seed_versioned_pass(con, spec: str, version: str) -> None:
    cand = {**route_probe.candidate_from_spec(spec), "harness_version": version}
    adapter = route_probe._adapter(cand)
    fp = route_probe.fingerprint(cand, adapter)
    con.execute(
        "INSERT INTO route_probes(key, harness, harness_version, adapter_hash, profile, "
        "invocation_model_id, effort, result, reason_class, detail, probed_at, run_id, dispatch_id, attempt_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET harness=excluded.harness, "
        "harness_version=excluded.harness_version, adapter_hash=excluded.adapter_hash, profile=excluded.profile, "
        "invocation_model_id=excluded.invocation_model_id, effort=excluded.effort, result=excluded.result, "
        "reason_class=excluded.reason_class, detail=excluded.detail, probed_at=excluded.probed_at, "
        "run_id=excluded.run_id, dispatch_id=excluded.dispatch_id, attempt_id=excluded.attempt_id",
        (route_probe.key(cand, adapter), fp["harness"], fp["harness_version"], fp["adapter_hash"], fp["profile"],
         fp["invocation_model_id"], fp["effort"], "pass", None, "seeded pass", now_iso(), "run-1774", None, "att-1774"))
    con.commit()


@pytest.mark.parametrize("role,effort", list(REVIEW_SPECS.items()))
def test_helium_reviewer_hard_model_block_ignores_size_including_xl(role, effort):
    for size in (None, "XS", "S", "M", "L", "XL"):
        cand = {"harness": "agy", "model_id": "gemini-helium", "invocation_model_id": f"gemini-helium-{effort}", "effort": effort}
        assert route_policy.hard_model_block(cand, role, size) is None
    for wrong in ALL_EFFORTS:
        if wrong == effort:
            continue
        cand = {"harness": "agy", "model_id": "gemini-helium", "invocation_model_id": f"gemini-helium-{wrong}", "effort": wrong}
        assert route_policy.hard_model_block(cand, role, None) == route_policy.HELIUM_PROBE_ONLY
    assert "code and plans at high" in route_policy.HELIUM_PROBE_ONLY
    assert "visuals at low" in route_policy.HELIUM_PROBE_ONLY
    assert "integration review" in route_policy.HELIUM_PROBE_ONLY


@pytest.mark.parametrize("role,effort", list(REVIEW_SPECS.items()))
def test_helium_reviewer_real_pipeline_admits_exact_allow_with_fresh_probe(home, monkeypatch, role, effort):
    spec = f"{ROUTE}@{effort}"
    pol = _policy(spec, role=role)
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [pol])
    _write_user_rules(home, {"role": role, "route": spec})
    with db.connect() as con:
        _seed_versioned_pass(con, spec, INSTALLED)
        built, _ = candidates.build_candidates(con, role, probe=False, user_policies=[], allow_policies=[pol])
        he = [c for c in built if h.gated_model(c) == h.HELIUM]
        assert [(c["model_id"], c["effort"]) for c in he] == [("gemini-helium", effort)]
        assert "user_allow_sizes" not in he[0]  # unsized: review carries no task size
        seeded = {"roles": {role: {"preferred_seed": [{"model_id": "gemini-helium", "harness": "agy", "effort": effort}]}}}
        for risk in ({"size_class": "S"}, {}):
            decision = candidates.route_role(con, seeded, {"gear": "S", "risk": risk},
                                             role, probe=False, observe=True)
            assert decision["selected"] == routing.candidate_id(he[0]), (risk, decision)
            assert decision["candidate"]["hydrogen_user_allow"] is True
    # declared_decision (manual --review-as) with run_id and no scope succeeds with exact allow + fresh probe
    declared = candidates.declared_decision(spec, flag="--review-as", role=role, config={}, run_id="r1")
    assert declared["candidate"]["model_id"] == "gemini-helium" and declared["candidate"]["effort"] == effort


@pytest.mark.parametrize("role,effort", list(REVIEW_SPECS.items()))
@pytest.mark.parametrize("wrong", ALL_EFFORTS)
def test_helium_reviewer_refuses_every_wrong_effort_end_to_end(home, monkeypatch, role, effort, wrong):
    if wrong == effort:
        pytest.skip("tested as admitted effort")
    spec = f"{ROUTE}@{wrong}"
    pol = _policy(spec, role=role)
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [pol])
    with db.connect() as con:
        _seed_versioned_pass(con, spec, INSTALLED)
        built, skipped = candidates.build_candidates(con, role, probe=False, user_policies=[], allow_policies=[pol])
        assert not [c for c in built if h.gated_model(c) == h.HELIUM]
        assert any(s["candidate"] == spec and s["category"] == "role-deny" for s in skipped)
    with pytest.raises(Refused) as exc:
        candidates.declared_decision(spec, flag="--review-as", role=role, config={}, run_id="r1")
    assert exc.value.category == "route-denied"


@pytest.mark.parametrize("role,effort", list(REVIEW_SPECS.items()))
@pytest.mark.parametrize("kind", ["no-allow", "wildcard-allow", "all-role-allow", "other-role-allow"])
def test_helium_reviewer_refuses_missing_broad_all_role_or_other_role_allow(home, monkeypatch, role, effort, kind):
    spec = f"{ROUTE}@{effort}"
    other_role = "plan_reviewer" if role == "code_reviewer" else "code_reviewer"
    if kind == "no-allow":
        pols = []
    elif kind == "wildcard-allow":
        pols = [_policy(ROUTE, role=role, wildcard=True)]
    elif kind == "all-role-allow":
        pols = [_policy(spec, role="*", wildcard=True)]
    else:
        pols = [_policy(spec, role=other_role)]
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: pols)
    with db.connect() as con:
        _seed_versioned_pass(con, spec, INSTALLED)
        built, _ = candidates.build_candidates(con, role, probe=False, user_policies=[], allow_policies=pols)
        assert not [c for c in built if h.gated_model(c) == h.HELIUM], (role, kind, built)
        seeded = {"roles": {role: {"preferred_seed": [{"model_id": "gemini-helium", "harness": "agy", "effort": effort}]}}}
        decision = candidates.route_role(con, seeded, {"gear": "S", "risk": {"size_class": "S"}},
                                         role, probe=False, observe=True)
        assert "gemini-helium" not in (decision.get("selected") or ""), (role, kind, decision)
    with pytest.raises(Refused) as exc:
        candidates.declared_decision(spec, flag="--review-as", role=role, config={}, run_id="r1")
    assert exc.value.category == "helium-role-refused"


@pytest.mark.parametrize("role,effort", list(REVIEW_SPECS.items()))
@pytest.mark.parametrize("probe_state", ["missing", "stale"])
def test_helium_reviewer_refuses_missing_or_stale_probe_end_to_end(home, monkeypatch, role, effort, probe_state):
    spec = f"{ROUTE}@{effort}"
    pol = _policy(spec, role=role)
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [pol])
    _write_user_rules(home, {"role": role, "route": spec})
    with db.connect() as con:
        if probe_state == "stale":
            _seed_versioned_pass(con, spec, "1.0.0")
        seeded = {"roles": {role: {"preferred_seed": [{"model_id": "gemini-helium", "harness": "agy", "effort": effort}]}}}
        decision = candidates.route_role(con, seeded, {"gear": "S", "risk": {"size_class": "S"}},
                                         role, probe=False, observe=True)
        assert "gemini-helium" not in (decision.get("selected") or ""), decision
        assert any(
            r.get("candidate") == f"agy@1/gemini-helium@{effort}"
            and r.get("category") == "hydrogen-safety"
            and "fresh exact harness/model/effort conformance receipt" in str(r.get("reason"))
            for r in decision.get("rejected", [])
        ), (probe_state, decision.get("rejected"))
    with pytest.raises(Refused) as exc:
        candidates.declared_decision(spec, flag="--review-as", role=role, config={}, run_id="r1")
    assert exc.value.category == "helium-no-probe"
    assert f"office doctor --probe-route {spec}" in exc.value.next_step


@pytest.mark.parametrize("role", BLOCKED_ROLES)
def test_blocked_roles_stay_refused_for_helium_under_exact_allow_and_probe(home, monkeypatch, role):
    spec = f"{ROUTE}@high"
    pol = _policy(spec, role=role)
    monkeypatch.setattr(candidates, "required_user_policies", lambda *_: [pol])
    with db.connect() as con:
        _seed_versioned_pass(con, spec, INSTALLED)
        built, skipped = candidates.build_candidates(con, role, probe=False, user_policies=[], allow_policies=[pol])
        assert not [c for c in built if h.gated_model(c) == h.HELIUM]
        assert any(s["category"] == "role-deny" and s["reason"] == route_policy.HELIUM_PROBE_ONLY
                   and s["candidate"].startswith(ROUTE) for s in skipped)
    with pytest.raises(Refused) as exc:
        candidates.declared_decision(spec, role=role, config={}, run_id="r1", scope="T1")
    assert exc.value.category == "route-denied"


def test_both_hydrogen_and_helium_allowed_at_once_behave_identically(home, monkeypatch):
    for role, effort in REVIEW_SPECS.items():
        he_spec, hy_spec = f"{ROUTE}@{effort}", f"{HYDROGEN}@{effort}"
        pol = {"denied": [], "role_rules": [
            {"role": role, "route": he_spec, "state": "allow"},
            {"role": role, "route": hy_spec, "state": "allow"},
        ], "strict_roles": [], "ceilings": {}, "ceiling_sources": {}, "overkill": [], "sources": {"role_rules": "user"}}
        monkeypatch.setattr(candidates, "required_user_policies", lambda *_, p=pol: [p])
        with db.connect() as con:
            _seed_versioned_pass(con, he_spec, INSTALLED)
            _seed_versioned_pass(con, hy_spec, INSTALLED)
            built, _ = candidates.build_candidates(con, role, probe=False, user_policies=[], allow_policies=[pol])
            found = {(c["model_id"], c["effort"]) for c in built if h.gated_model(c)}
            assert found == {("gemini-helium", effort), ("gemini-4-hydrogen", effort)}
            he_decl = candidates.declared_decision(he_spec, flag="--review-as", role=role, config={}, run_id="r1")
            hy_decl = candidates.declared_decision(hy_spec, flag="--review-as", role=role, config={}, run_id="r1")
            assert he_decl["candidate"]["model_id"] == "gemini-helium"
            assert hy_decl["candidate"]["model_id"] == "gemini-4-hydrogen"


def test_vision_probe_lists_helium_low_beside_hydrogen_low_and_never_without_flag(home, monkeypatch):
    with db.connect() as con:
        built, _ = candidates.build_candidates(con, "visual_reviewer", probe=False, vision_probe=True)
        gated = {routing.candidate_id(c): c for c in built if h.gated_model(c)}
        assert set(gated) == {"agy@1/gemini-4-hydrogen@low", "agy@1/gemini-helium@low"}
        assert all(c.get("vision_probe") is True and c.get("user_allowed") is None for c in gated.values())
        assert all(c.get("vision_probe") is None for c in built if not h.gated_model(c))
        for cid, cand in gated.items():
            decision = routing.route(
                {"role": "visual_reviewer", "run_gear": "S", "size_class": "S",
                 "candidates": [cand], "user_policies": []},
                connection=con,
            )
            assert decision["selected"] is None, (cid, decision)
            assert any(
                r["category"] == "hydrogen-safety" and "needs the user's exact allow" in r["reason"]
                for r in decision["rejected"]
            ), (cid, decision)
        bare, _ = candidates.build_candidates(con, "visual_reviewer", probe=False)
        assert not [c for c in bare if h.gated_model(c)]
        for other_role in ("code_reviewer", "plan_reviewer", "integration_reviewer"):
            other, _ = candidates.build_candidates(con, other_role, probe=False, vision_probe=True)
            assert not [c for c in other if h.gated_model(c)], other_role
    # Non-agy rows matching a gated model name are never listed for vision_probe or lifted by hard_model_block.
    orig_rows = candidates.catalog_rows
    non_agy = [
        {"invocation_harness": "codex", "model_id": "gemini-helium", "invocation_model_id": "gemini-helium-low",
         "effort": "low", "dispatchable": False},
        {"invocation_harness": "claude", "model_id": "gemini-4-hydrogen", "invocation_model_id": "gemini-4-hydrogen-low",
         "effort": "low", "dispatchable": False},
    ]
    assert route_policy.hard_model_block(non_agy[0], "visual_reviewer") == route_policy.HELIUM_PROBE_ONLY
    monkeypatch.setattr(candidates, "catalog_rows", lambda: [*orig_rows(), *non_agy])
    with db.connect() as con:
        built_extra, _ = candidates.build_candidates(con, "visual_reviewer", probe=False, vision_probe=True)
    assert {routing.candidate_id(c) for c in built_extra if h.gated_model(c)} == {
        "agy@1/gemini-4-hydrogen@low", "agy@1/gemini-helium@low"
    }
    vision = adapters.profile(adapters.load_all()["agy"], "vision")
    assert vision["max_images"] == 120


def test_doctor_probe_all_probes_helium_low_even_outside_top_six(home, monkeypatch):
    from office import config as office_config, conformance
    orig_build = candidates.build_candidates
    orig_resolve = office_config.resolve
    probed = []
    info = {}
    seed = [
        {"harness": "codex", "model_id": "gpt-6.1-terra", "effort": "low"},
        {"harness": "claude", "model_id": "claude-opus-5-6", "effort": "low"},
        {"harness": "claude", "model_id": "sonnet", "effort": "high"},
        {"harness": "claude", "model_id": "haiku", "effort": "high"},
        {"harness": "claude", "model_id": "opus", "effort": "low"},
        {"harness": "claude", "model_id": "opus", "effort": "high"},
    ]
    monkeypatch.setattr(conformance, "proof_status", lambda *_a, **_k: None)

    def ranked_six_ahead(*args, **kwargs):
        cfg, src = orig_resolve(*args, **kwargs)
        cfg = dict(cfg)
        roles = dict(cfg.get("roles") or {})
        vis = dict(roles.get("visual_reviewer") or {})
        vis["preferred_seed"] = list(seed)
        roles["visual_reviewer"] = vis
        cfg["roles"] = roles
        return cfg, src

    def build_with_overwritten_reason(*args, **kwargs):
        built, skipped = orig_build(*args, **kwargs)
        for cand in built:
            # Simulate status_reason being overwritten (e.g. by discovery refinement or catalog text).
            if h.gated_model(cand):
                cand["status_reason"] = "catalog invocation available"
        rank = {id(c): routing.preferred_rank(c, seed) for c in built}
        ordered = sorted(built, key=lambda c: rank[id(c)] if rank[id(c)] is not None else len(seed))
        info["top_six"] = [routing.candidate_id(c) for c in ordered[:6]]
        info["hydrogen_index"] = next(i for i, c in enumerate(ordered) if h.gated_model(c) == h.MODEL)
        info["helium_index"] = next(i for i, c in enumerate(ordered) if h.gated_model(c) == h.HELIUM)
        info["extra"] = [routing.candidate_id(c) for c in ordered[6:] if c.get("vision_probe") is True]
        decoy = next(c for c in ordered[6:] if not c.get("vision_probe") and not h.gated_model(c))
        decoy["status_reason"] = "dispatchable (vision-probe: decoy)"
        info["decoy_id"] = routing.candidate_id(decoy)
        return built, skipped

    def fake_probe(_con, _run, cand, _adapter):
        triple = routing.candidate_id(cand)
        probed.append(triple)
        return {"triple": triple, "result": "pass", "detail": "ok"}

    monkeypatch.setattr(office_config, "resolve", ranked_six_ahead)
    monkeypatch.setattr(candidates, "build_candidates", build_with_overwritten_reason)
    monkeypatch.setattr(conformance, "probe_vision", fake_probe)
    with db.connect() as con:
        lines = doctor._probe_all(con)
    assert info["hydrogen_index"] >= 6 and info["helium_index"] >= 6, info
    assert probed[:6] == info["top_six"], (probed, info["top_six"])
    assert set(probed[6:]) == {"agy@1/gemini-4-hydrogen@low", "agy@1/gemini-helium@low"}, (probed, lines)
    assert len(probed) == 6 + len(info["extra"]), (probed, info["extra"])
    assert info["decoy_id"] not in probed, (probed, info["decoy_id"])


def test_slate_entry_prints_exact_allow_for_helium_reviewers():
    from office import routecmd
    for role, effort in REVIEW_SPECS.items():
        text = routecmd._slate_entry({"harness": "agy", "model_id": "gemini-helium", "effort": effort,
                                      "conditional": True}, role)
        assert f"the user's exact allow: office route allow agy/gemini-helium@{effort} --role {role}" in text
    exec_text = routecmd._slate_entry({"harness": "agy", "model_id": "gemini-helium", "effort": "medium",
                                       "conditional": True}, "executor")
    assert "the Helium gate (hydrogen_trials)" in exec_text


@pytest.mark.parametrize("role,effort", list(REVIEW_SPECS.items()))
@pytest.mark.parametrize("missing", [None, "", "none"])
def test_helium_declared_review_without_effort_names_effort_missing(home, role, effort, missing):
    with pytest.raises(Refused) as exc:
        candidates.declared_candidate("agy", "gemini-helium", missing, role=role)
    assert exc.value.category == "helium-effort-missing"
    assert f"@{effort}" in exc.value.next_step


@pytest.mark.parametrize("role,effort,kind", [
    ("code_reviewer", "high", "code"),
    ("plan_reviewer", "high", "plan"),
    ("visual_reviewer", "low", "visual"),
])
def test_route_policy_shows_helium_reviewer_voting_missing_and_stale(home, role, effort, kind):
    from office import routecmd
    spec = f"{ROUTE}@{effort}"
    _write_user_rules(home, {"role": role, "route": spec})

    def row():
        rows = routecmd.policy(role=role, effective=True).data["effective"]
        return next(r for r in rows if r["route"] == spec)

    missing = row()
    assert missing["dispatches"] is False and f"user allow as a {kind} reviewer" in missing["dispatch_reason"]
    assert "executor only" not in missing["dispatch_reason"]
    with db.connect() as con:
        _seed_versioned_pass(con, spec, "1.0.0")
    stale = row()
    assert stale["dispatches"] is False and "stale for agy 1.0.0 vs 1.2.3" in stale["dispatch_reason"]
    with db.connect() as con:
        _seed_versioned_pass(con, spec, INSTALLED)
    fresh = row()
    assert fresh["dispatches"] is True and fresh["dispatch_reason"].startswith(
        f"user allow; exact probe passed; a voting {kind} reviewer")
    assert "executor only" not in fresh["dispatch_reason"]


@pytest.mark.parametrize("role,effort", list(REVIEW_SPECS.items()))
def test_validate_seed_accepts_helium_reviewer_only_with_exact_allow(home, role, effort):
    from office import configcmd
    entry = {"model_id": "gemini-helium", "harness": "agy", "effort": effort}

    def cfg(*rules):
        return {"routing": {"user_policy": {"role_rules": list(rules)}}}

    exact = {"role": role, "route": f"{ROUTE}@{effort}", "state": "allow"}
    assert configcmd.validate_seed([entry], role=role, config=cfg(exact)) == []
    other_role = "plan_reviewer" if role != "plan_reviewer" else "code_reviewer"
    wrong_effort = "medium"
    for bad_cfg, bad_entry, bad_role in (
        (cfg(), entry, role),
        (cfg({"role": other_role, "route": f"{ROUTE}@{effort}", "state": "allow"}), entry, role),
        (cfg({"role": role, "route": ROUTE, "state": "allow", "wildcard": True}), entry, role),
        (cfg({"role": role, "route": f"{ROUTE}@{wrong_effort}", "state": "allow"}), entry, role),
        (cfg(exact), {k: v for k, v in entry.items() if k != "effort"}, role),
        (cfg(exact), entry, None),
    ):
        problems = configcmd.validate_seed([bad_entry], role=bad_role, config=bad_cfg)
        assert any("not dispatchable" in p for p in problems), (role, bad_cfg, bad_entry, problems)
