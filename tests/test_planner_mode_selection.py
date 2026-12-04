"""#1459: with no --planner, Office picks inline or dedicated from the intake size and the goal's requirements.

The pick is one pure function (planner_eligibility.choose_planner) with named thresholds. It applies only when
--planner is absent and the orchestrator is listed or undeclared; --planner overrides it. The pick and its reason
are recorded in gates.planner_eligibility and printed by office start.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_V31 = ROOT / "tests" / "v31"
MANUAL = {"OFFICE_JOBS": "manual"}


def _v31_conftest():
    if "v31_env" not in sys.modules:
        sys.path.insert(0, str(_V31))
        spec = importlib.util.spec_from_file_location("v31_env", _V31 / "conftest.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["v31_env"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["v31_env"]


@pytest.fixture
def cenv(tmp_path, monkeypatch):
    v = _v31_conftest()
    e = v.Env(tmp_path, monkeypatch, contract=None)
    e.trust_snapshots = {}
    return v._activate(e, monkeypatch)


def _gates(env) -> dict:
    con = env.con()
    try:
        row = con.execute("SELECT gates_json FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()
        return json.loads(row["gates_json"])["planner_eligibility"]
    finally:
        con.close()


def _start(env, goal, *args):
    env.trust()
    code, out = env.office("start", goal, *args, env=MANUAL)
    assert code == 0, out
    return out


THREE = "Improve the CLI:\n1. add --json output\n2. add a --quiet flag\n- document both in the README\n"
TWO = "Improve the CLI:\n- add --json output\n- add a --quiet flag\n"


# ------------------------------------------------------------------ the pure rule

def test_thresholds_are_named_constants():
    from office import planner_eligibility as pe
    assert pe.DEDICATED_SIZES == ("XL",)
    assert pe.REQUIREMENTS_SIZES == ("L",)
    assert pe.MIN_DEDICATED_REQUIREMENTS == 3


@pytest.mark.parametrize("size", [None, "XS", "S", "M"])
def test_default_is_inline(size):
    from office import planner_eligibility as pe
    mode, reason = pe.choose_planner(size, THREE)
    assert mode == "inline" and "inline" in reason


def test_xl_is_dedicated_whatever_the_goal():
    from office import planner_eligibility as pe
    mode, reason = pe.choose_planner("XL", "one line goal")
    assert mode == "dedicated" and "XL" in reason


def test_l_with_three_requirements_is_dedicated():
    from office import planner_eligibility as pe
    assert pe.stated_requirements(THREE) == 3
    mode, reason = pe.choose_planner("L", THREE)
    assert mode == "dedicated" and "3 stated requirements" in reason


def test_l_with_two_requirements_is_inline():
    from office import planner_eligibility as pe
    assert pe.stated_requirements(TWO) == 2
    assert pe.choose_planner("L", TWO)[0] == "inline"


def test_repeated_requirement_lines_count_once():
    from office import planner_eligibility as pe
    assert pe.stated_requirements("- add json\n- Add  JSON\n- add quiet\n") == 2
    assert pe.choose_planner("L", "- add json\n- add json\n- add json\n")[0] == "inline"


def test_inline_numbered_markers_in_a_one_line_goal_count():
    from office import planner_eligibility as pe
    goal = "Fix routing: (1) add json output (2) add quiet flag (3) drop the legacy alias (1) see above"
    assert pe.stated_requirements(goal) == 3
    assert pe.choose_planner("L", goal)[0] == "dedicated"
    assert pe.stated_requirements("Fix routing (see #12) and f(1) call") == 0


def test_intake_size_prefers_size_class_then_a_sized_gear():
    from office import planner_eligibility as pe
    assert pe.intake_size("XL", "S") == "XL"
    assert pe.intake_size(None, "L") == "L"
    assert pe.intake_size(None, "greenfield") is None


def test_office_pick_never_raises_planner_listed_but_keeps_planner_consent():
    from office import config as cfg, planner_eligibility as pe
    from office.state import Refused
    config = cfg.load_yaml(cfg.default_config_path())
    listed = pe.check(config, "XL", "claude/opus@high")
    assert listed["listed"] is True, listed
    pick = pe.choose_planner("XL", "goal")
    assert pe.resolve(listed, None, None, choice=pick) == ("dedicated", [])
    with pytest.raises(Refused) as user_dedicated:  # the user's own --planner dedicated keeps its rule
        pe.resolve(listed, "dedicated", "use one", choice=pick)
    assert user_dedicated.value.category == "planner-listed"
    unlisted = pe.check(config, "XL", "claude/opus@medium")
    assert unlisted["listed"] is False, unlisted
    with pytest.raises(Refused) as consent:
        pe.resolve(unlisted, None, None, choice=pick)
    assert consent.value.category == "planner-consent"


def test_choice_record_names_who_picked():
    from office import planner_eligibility as pe
    assert pe.choice_record(None, "dedicated", ("dedicated", "size XL")) == {
        "planner_choice_by": "office", "planner_choice_reason": "size XL"}
    assert pe.choice_record("inline", "inline", ("dedicated", "size XL"))["planner_choice_by"] == "user"


# ------------------------------------------------------------------ office start

def test_start_default_plans_inline_and_records_office_reason(cenv):
    out = _start(cenv, "fix a typo", "--gear", "S")
    rec = _gates(cenv)
    assert rec["planner"] == "inline" and rec["planner_choice_by"] == "office"
    assert "size S" in rec["planner_choice_reason"]
    assert "planner: inline (by office:" in out, out


def test_start_xl_queues_a_dedicated_planner_picked_by_office(cenv):
    out = _start(cenv, "rebuild the scheduler", "--gear", "XL")
    rec = _gates(cenv)
    assert rec["planner"] == "dedicated", rec
    assert rec["planner_choice_by"] == "office" and "XL" in rec["planner_choice_reason"]
    assert "planner P1 queued" in out and "planner: dedicated (by office:" in out, out


def test_start_size_class_xl_overrides_a_smaller_gear(cenv):
    _start(cenv, "rebuild the scheduler", "--gear", "M", "--size-class", "XL")
    assert _gates(cenv)["planner"] == "dedicated"


def test_start_l_with_three_requirements_is_dedicated(cenv):
    _start(cenv, THREE, "--gear", "L")
    rec = _gates(cenv)
    assert rec["planner"] == "dedicated" and "3 stated requirements" in rec["planner_choice_reason"]


def test_start_l_with_two_requirements_is_inline(cenv):
    _start(cenv, TWO, "--gear", "L")
    assert _gates(cenv)["planner"] == "inline"


def test_planner_inline_overrides_an_xl_pick(cenv):
    out = _start(cenv, "rebuild the scheduler", "--gear", "XL", "--planner", "inline")
    rec = _gates(cenv)
    assert rec["planner"] == "inline" and rec["planner_choice_by"] == "user"
    assert rec["planner_choice_reason"] == "--planner inline"
    assert "planner P1 queued" not in out


def test_planner_dedicated_overrides_an_inline_pick(cenv):
    out = _start(cenv, "fix a typo", "--gear", "S", "--planner", "dedicated", "--quote", "use a planner")
    rec = _gates(cenv)
    assert rec["planner"] == "dedicated" and rec["planner_choice_by"] == "user"
    assert "planner P1 queued" in out, out


def test_reason_is_in_the_started_event_and_inspect(cenv):
    _start(cenv, "rebuild the scheduler", "--gear", "XL")
    con = cenv.con()
    try:
        row = con.execute("SELECT payload_json FROM events WHERE kind='run.started' ORDER BY seq DESC LIMIT 1").fetchone()
    finally:
        con.close()
    rec = json.loads(row["payload_json"])["planner_eligibility"]
    assert rec["planner_choice_by"] == "office" and rec["planner_choice_reason"]
    code, out = cenv.office("inspect", "run")
    assert code == 0 and "planner: dedicated (by office:" in out, out
