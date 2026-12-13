"""#1125: make advisory reviewer routes unambiguous on convergence plans."""
from __future__ import annotations

import pytest
from conftest import PLAN_TWO, start_inline

from office import plan_view

CONVERGENCE = {"gates": {"review_contract": "convergence-v1", "code_review": True}}
LANE_NOTE = "lane convergence preview, not per-task review"


def test_convergence_submit_and_inspect_label_advisory_reviewer_routes(env):
    env.trust()
    out = start_inline(env, plan=PLAN_TWO)
    shown = [line for line in out.splitlines() if line.lstrip().startswith("review:")]
    assert len(shown) == 2 and all(LANE_NOTE in line for line in shown), out

    code, data = env.ojson("inspect", "plan")
    assert code == 0, data
    reviewed = [line for line in data["lines"] if line.lstrip().startswith("review:")]
    assert reviewed == shown, data
    # The machine-readable diagram still exposes the existing stable field and route value.
    for item, line in zip(data["data"]["diagram"]["tasks"].values(), reviewed, strict=True):
        assert line.lstrip().startswith(f"review: {item['review']}"), data


@pytest.mark.review_contract("v3.1")
def test_legacy_inspect_keeps_per_task_reviewer_label(env):
    env.trust()
    start_inline(env, plan=PLAN_TWO)
    code, data = env.ojson("inspect", "plan")
    assert code == 0, data
    shown = [line for line in data["lines"] if line.lstrip().startswith("review:")]
    assert len(shown) == 2 and all(LANE_NOTE not in line for line in shown), data


def test_reviewer_route_change_label_preserves_the_legacy_output():
    task = {"title": "Build", "base": None, "needs": [], "route": "codex/executor@high",
            "review": "codex/reviewer@high"}
    prev = {"tasks": {"T1": task}}
    cur = {"tasks": {"T1": {**task, "review": "claude/reviewer@low"}}}
    expected = "  T1 review: codex/reviewer@high -> claude/reviewer@low"
    assert plan_view.diff(prev, cur, 1) == ["changes vs p1:", expected]
    assert plan_view.diff(prev, cur, 1, run=CONVERGENCE) == [
        "changes vs p1:", f"{expected} [{LANE_NOTE}]"
    ]
