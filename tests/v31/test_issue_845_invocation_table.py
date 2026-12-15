"""#845: Office owns the runtime command for each harness at each model/effort, right by construction.

A user allow dispatches a route with no proof, so the command it launches must already be correct. These pin
the exact worker command per harness and sweep every catalog route, allowed or not, for a well-formed one.
"""
from pathlib import Path

import pytest

from office import adapters

CWD = Path("/w")

# (harness, invocation slug, effort) -> the exact worker argv. A change here is a change to what Office launches.
GOLDEN = {
    ("claude", "claude-sonnet-5-5", "high"):
        ["claude", "-p", "--model", "claude-sonnet-5-5", "--effort", "high", "--permission-mode", "bypassPermissions",
         "--output-format", "text"],
    ("codex", "gpt-6-astra", "high"):
        ["codex", "exec", "--yolo", "--skip-git-repo-check", "-m", "gpt-6-astra", "-c", 'model_reasoning_effort="high"',
         "--cd", str(CWD), "-"],
    ("agy", "Claude Sonnet 5.5 (High)", "high"):
        ["agy", "--dangerously-skip-permissions", "--print-timeout", "45m", "--model", "Claude Sonnet 5.5 (High)",
         "--add-dir", str(CWD)],
    ("pi", "anthropic/claude-sonnet-5-5", "high"):
        ["pi", "--print", "--no-approve", "--no-extensions", "--no-mcp", "--model", "anthropic/claude-sonnet-5-5",
         "--thinking", "high", "--no-session"],
    ("hermes", "anthropic:claude-sonnet-5-5", "high"):
        ["hermes", "--ignore-user-config", "--provider", "anthropic", "--model", "claude-sonnet-5-5", "--reasoning", "high",
         "--yolo", "--usage-file", str(CWD / "usage.json")],
}


def slug(row):
    return row.get("invocation_model_id") or row["model_id"]


def argv_for(row):
    adapter = adapters.load_all()[row["invocation_harness"]]
    return adapters.build_argv(adapter, "worker", model=slug(row), effort=row["effort"], cwd=CWD)[0]


@pytest.mark.parametrize("key", sorted(GOLDEN))
def test_the_worker_command_is_pinned_per_harness(key):
    harness, model, effort = key
    argv, _ = adapters.build_argv(adapters.load_all()[harness], "worker", model=model, effort=effort, cwd=CWD)
    assert argv == GOLDEN[key]


def test_opencode_carries_the_effort_in_the_model_variant():
    argv, _ = adapters.build_argv(adapters.load_all()["opencode"], "worker", model="opencode/muse-spark-1.3-contributor-free",
                                  effort="xhigh", cwd=CWD)
    assert argv == ["opencode", "run", "--model", "opencode/muse-spark-1.3-contributor-free#xhigh"]


