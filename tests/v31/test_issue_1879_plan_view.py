"""#1879: the plan diagram of a real run says per task whether it counts as frontend, by the rule routing uses."""
from __future__ import annotations

from conftest import PLAN_TWO, start_inline

from office import briefs


def test_the_diagram_of_a_run_says_frontend_yes_or_no(env):
    env.trust()
    plan = PLAN_TWO.replace("scope: mul.py", "scope: mul.py\ndomain: ui", 1)
    start_inline(env, plan=plan)
    code, out = env.office("inspect", "plan")
    assert code == 0, out
    assert "frontend: yes (descriptor domain is ui)" in out, out
    assert "frontend: no (0 of " in out, out


def test_the_planner_brief_asks_for_the_domain(env):
    env.trust()
    start_inline(env, plan=PLAN_TWO)
    con = env.con()
    run = dict(con.execute("SELECT * FROM runs").fetchone())
    text = briefs.planner_brief(con, {**run, "gates": {"review_contract": "convergence-v1"}},
                                {"requirements": {}, "requirements_version": 1})
    assert "Set `domain: ui` on every task that mainly changes what people see" in text
