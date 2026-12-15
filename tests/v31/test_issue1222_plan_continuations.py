"""#1222: preserve soft-wrapped task acceptance criteria and interfaces."""
from __future__ import annotations

from conftest import PLAN_ONE

from office import planfile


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
