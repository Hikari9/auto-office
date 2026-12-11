"""#1222: preserve soft-wrapped task acceptance criteria and interfaces."""
from __future__ import annotations

from conftest import PLAN_ONE, start_inline

from office import planfile, state


def test_submit_persists_complete_task_acceptance_and_interface_bullets(env):
    plan = PLAN_ONE.replace(
        "accept:\n- calc.add(2, 3) == 5\nvisual: none",
        "interfaces:\n"
        "- Addition returns a result with the documented\n"
        "  result shape: the sum of its integer inputs.\n"
        "accept:\n"
        "- calc.add(2, 3) returns\n"
        "  the expected sum of 5.\n"
        "- The behavior is unchanged for other inputs.\n"
        "visual: none",
    )
    assert plan != PLAN_ONE
    env.trust()
    start_inline(env, plan=plan)
    con = env.con()
    try:
        run_id = con.execute("SELECT id FROM runs").fetchone()[0]
        task = state.get_task(con, run_id, "T1")
        expected_accept = ["calc.add(2, 3) returns the expected sum of 5.",
                           "The behavior is unchanged for other inputs."]
        expected_interfaces = ["Addition returns a result with the documented result shape: the sum of its integer inputs."]
        assert task["accept"] == expected_accept
        assert task["interfaces"] == expected_interfaces
        persisted = state.current_plan(con, run_id)["tasks"][0]
        assert persisted["accept"] == expected_accept
        assert persisted["interfaces"] == expected_interfaces
    finally:
        con.close()


def test_only_deeper_indented_continuations_join_the_current_bullet():
    plan = PLAN_ONE.replace(
        "accept:\n- calc.add(2, 3) == 5\nvisual: none",
        "accept:\n"
        "  * calc.add(2, 3) returns\n"
        "    5 with the usual numeric type.\n"
        "  unwrapped task note, aligned with the bullet.\n"
        "    another note, not a continuation of the previous bullet.\n"
        "  - zero is supported.\n"
        "    visual: none",
    )
    task = planfile.parse(plan).tasks[0]
    assert task["accept"] == ["calc.add(2, 3) returns 5 with the usual numeric type.", "zero is supported."]
    assert task["notes"] == ["unwrapped task note, aligned with the bullet.",
                             "another note, not a continuation of the previous bullet."]
    assert task["visual"] == {"none": True}
