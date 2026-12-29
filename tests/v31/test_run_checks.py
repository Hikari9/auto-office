"""Run-level `checks:` (landing.run_checks): parsing, sticky-plan replacement,
and integration re-check on amendment (Hikari9/auto-office#185, favorchurch/rock-security#290)."""
from __future__ import annotations

import json

import pytest

from conftest import GOOD_ADD, PLAN_ONE, PLAN_TWO, approved_run
from office import planfile

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}

PLAN_RC_A = PLAN_ONE.replace("blast_radius: repo\n", 'blast_radius: repo\nchecks: python3 -c "assert 1 == 1"\n')
PLAN_RC_B = PLAN_RC_A.replace('checks: python3 -c "assert 1 == 1"', 'checks: python3 -c "assert 2 == 2"')
PLAN_RC_NONE = PLAN_RC_A.replace('checks: python3 -c "assert 1 == 1"', "checks: none")

PLAN_BAD_CHECK = PLAN_ONE.replace("blast_radius: repo\n", "blast_radius: repo\nchecks: office-test-nonexistent-cmd\n")

PLAN_TWO_RC = PLAN_TWO.replace("blast_radius: repo\n", 'blast_radius: repo\nchecks: python3 -c "assert 1 == 1"\n')
PLAN_TWO_RC2 = PLAN_TWO_RC.replace('checks: python3 -c "assert 1 == 1"', 'checks: python3 -c "assert 2 == 2"')


def _landing(con, run_id):
    return json.loads(con.execute("SELECT landing_json FROM runs WHERE id=?", (run_id,)).fetchone()[0])


def _events(con, run_id):
    return [r["kind"] for r in con.execute("SELECT kind FROM events WHERE run_id=? ORDER BY created_at", (run_id,)).fetchall()]


# ------------------------------------------------------------------ planfile parsing


def test_run_level_checks_none_parses_to_empty():
    text = PLAN_RC_NONE
    parsed = planfile.parse(text)
    assert parsed.run_checks == [], parsed.run_checks
    assert parsed.tasks[0]["checks"] == ['python3 -c "import calc; assert calc.add(2, 3) == 5"']  # task-level unaffected


T1_CHECK = 'checks: python3 -c "import calc; assert calc.add(2, 3) == 5"'


@pytest.mark.parametrize("lines, kept", [
    ("checks: a\nchecks: b", ["a", "b"]),
    ("checks: a\nchecks: none", ["a"]),
    ("checks: none\nchecks: a", ["a"]),
    ("checks:\n- a\nchecks:\n- b", ["a", "b"]),
    ("checks: a\nchecks:\n- b\n- c", ["a", "b", "c"]),
    ("checks: none", []),
])
def test_1666_every_checks_line_of_a_task_is_kept(lines, kept):
    text = PLAN_ONE.replace(T1_CHECK, lines)
    assert text != PLAN_ONE
    assert planfile.parse(text).tasks[0]["checks"] == kept


def test_1666_an_amended_check_list_keeps_the_checks_of_every_line():
    text = planfile.edit_task(PLAN_ONE.replace(T1_CHECK, "checks: a\nchecks: b"), "T1", add_checks=["c"])
    assert planfile.parse(text).tasks[0]["checks"] == ["a", "b", "c"]


@pytest.mark.parametrize("command", ["ruff check ., pytest -q", 'python3 -c "print(1)", pytest -q', "a,  b, ./scripts/check.sh --fast", "npm run lint, npm test"])
@pytest.mark.parametrize("form", ["checks: {}", "checks:\n- {}"])
def test_1715_commands_joined_by_a_comma_are_refused(command, form):
    parsed = planfile.parse(PLAN_ONE.replace(T1_CHECK, form.format(command)))
    assert len(parsed.errors) == 1 and command in parsed.errors[0].replace("\\'", "'"), parsed.errors
    assert parsed.errors[0].startswith("T1 (line ") and "one command per" in parsed.errors[0], parsed.errors


@pytest.mark.parametrize("line, where", [("blast_radius: repo\nchecks: ruff check ., pytest -q\n", "run-level Requirements: check "),
                                         ("blast_radius: repo\nchecks: ruff, pytest\n", "run-level Requirements: check ")])
def test_1715_a_joined_run_level_check_is_a_warning(line, where):
    parsed = planfile.parse(PLAN_ONE.replace("blast_radius: repo\n", line))
    assert not parsed.errors and [w for w in parsed.warnings if w.startswith(where)], parsed


@pytest.mark.parametrize("command", ["foo a, bar b", "echo hello, world", "printf foo, bar baz", "echo run, pytest -q"])
def test_1715_words_after_a_comma_that_may_be_text_are_a_warning(command):
    parsed = planfile.parse(PLAN_ONE.replace(T1_CHECK, f"checks: {command}"))
    assert not parsed.errors and any(command in w and "one command per" in w for w in parsed.warnings), parsed


@pytest.mark.parametrize("command", [
    T1_CHECK.removeprefix("checks: "), "pytest -k 'a, b'", "ruff --select E,F .", r"echo a,\ b", "awk 'NR==1, NR==2' f"])
def test_1715_a_comma_inside_a_command_is_accepted(command):
    parsed = planfile.parse(PLAN_ONE.replace(T1_CHECK, f"checks: {command}"))
    assert not parsed.errors and parsed.tasks[0]["checks"] == [command], parsed.errors


def test_1715_a_check_the_accepted_plan_already_had_does_not_stop_its_amendments():
    parsed = planfile.parse(PLAN_ONE.replace(T1_CHECK, "checks:\n- a, npm test\n- c, make"))
    planfile.grandfather_entries(parsed, [{"id": "T1", "scope": [], "checks": ["a, npm test"]}])
    assert len(parsed.errors) == 1 and "'c, make'" in parsed.errors[0], parsed.errors
    assert any("'a, npm test'" in w for w in parsed.warnings), parsed.warnings


def test_run_level_checks_list_form_filters_none_and_na():
    text = """# Plan

## Requirements
done:
- x
blast_radius: repo
checks:
- pytest -q
- none
- N/A

## Tasks
### T1: Do it
scope: a.py
depends: none
checks: pytest -q
accept:
- ok
visual: none
"""
    parsed = planfile.parse(text)
    assert parsed.run_checks == ["pytest -q"], parsed.run_checks


# ------------------------------------------------------------------ submit: new plan wins


def test_submit_replaces_run_checks_instead_of_merging(env):
    env.trust()
    code, out = env.office("start", "fixture goal", "--gear", "XS", "--planner", "inline")
    assert code == 0, out
    env.write_plan(PLAN_RC_A)
    code, out = env.office("submit", check=0)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    assert _landing(con, run_id)["run_checks"] == ['python3 -c "assert 1 == 1"']

    env.write_plan(PLAN_RC_B)
    code, out = env.office("submit", check=0)
    assert _landing(con, run_id)["run_checks"] == ['python3 -c "assert 2 == 2"']  # replaced, not appended

    env.write_plan(PLAN_RC_NONE)
    code, out = env.office("submit", check=0)
    assert _landing(con, run_id)["run_checks"] == []  # removed entirely


def test_amend_contract_rederives_run_checks(env):
    env.trust()
    code, out = env.office("start", "fixture goal", "--gear", "XS", "--planner", "inline")
    assert code == 0, out
    env.write_plan(PLAN_RC_A)
    code, out = env.office("submit", check=0)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    assert _landing(con, run_id)["run_checks"] == ['python3 -c "assert 1 == 1"']

    env.write_plan(PLAN_RC_B)
    code, out = env.office("amend", "plan", "--contract", "--", "swap the run-level check", check=0)
    assert _landing(con, run_id)["run_checks"] == ['python3 -c "assert 2 == 2"']


# ------------------------------------------------------------------ integration re-check


def test_amend_removing_bad_run_check_retriggers_integration(env):
    approved_run(env, plan=PLAN_BAD_CHECK, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
        convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    code, out = env.office("dispatch", "T1", check=0)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    landing = _landing(con, run_id)
    assert landing["integration"]["status"] == "blocked", landing
    assert "UNAVAILABLE" in landing["integration"]["detail"], landing
    assert "integration.recheck" not in _events(con, run_id)

    env.write_plan(PLAN_ONE)  # drops the broken run-level check entirely
    code, out = env.office("amend", "plan", "--", "remove the broken run-level check", check=0)

    landing = _landing(con, run_id)
    assert landing["run_checks"] == []
    assert "integration.recheck" in _events(con, run_id)
    assert landing["integration"]["status"] == "accepted", landing


def test_no_recheck_while_a_task_is_not_accepted(env):
    approved_run(env, plan=PLAN_TWO_RC,
        executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}}, "submit": True}],
        convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    code, out = env.office("dispatch", "T1", check=0)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    assert con.execute("SELECT status FROM tasks WHERE id='T2'").fetchone()[0] != "accepted"

    env.write_plan(PLAN_TWO_RC2)
    code, out = env.office("amend", "plan", "--", "tighten the run-level check", check=0)

    landing = _landing(con, run_id)
    assert landing["run_checks"] == ['python3 -c "assert 2 == 2"']  # still re-derived
    assert "integration.recheck" not in _events(con, run_id)  # but no recheck: T2 isn't accepted
    assert landing.get("integration", {}).get("status") != "accepted"


def test_planner_brief_says_how_to_cap_vitest_workers(env):
    # rock-mcp run 2fc0f696 C7: `vitest run --maxWorkers=2` fails on vitest 1.6.
    from office import briefs
    run = {"id": "r" * 32, "office_version": "3.1.0", "goal": "g"}
    text = briefs.planner_brief(env.con(), run, {"requirements": {}, "requirements_version": 1})
    assert "--maxWorkers=N --minWorkers=1" in text


@pytest.mark.approved
def test_stray_worktree_holding_the_integration_branch_is_named_and_resume_retries(env, tmp_path):
    # rock-mcp run C10: a manual worktree on office/<run>/integration made
    # `git worktree add -B` fail with no hint of which worktree held it.
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}], convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    stray = tmp_path / "stray"
    env.git("worktree", "add", "-q", "-b", f"office/{run_id[:8]}/integration", str(stray))
    env.office("dispatch", "T1", check=0)
    integ = _landing(con, run_id)["integration"]
    # git names the worktree in its own spelling (C:/... on Windows)
    assert integ["status"] == "blocked" and stray.as_posix() in integ["detail"].replace("\\", "/") and "office resume" in integ["detail"], integ
    code, data = env.ojson("status")
    assert "office resume" in data["next"], data
    env.git("worktree", "remove", "--force", str(stray))
    env.office("resume", check=0)
    assert _landing(con, run_id)["integration"]["status"] == "accepted", _landing(con, run_id)
    assert "integration.retry" in _events(con, run_id)


def test_blocked_detail_keeps_the_trailing_next_step():
    from office.integration import blocked_detail

    command = "uv run --extra visual --extra test pytest -q " + " ".join(f"tests/v31/test_{i}.py" for i in range(40))
    summary = (f"`{command}` timed out after 1800s; host load 55 exceeds 16 (8 CPUs); "
               "rerun when the host is quieter: office resume")
    detail = blocked_detail({"verdict": "UNAVAILABLE", "summary": summary})
    assert detail.startswith("run checks UNAVAILABLE: `uv run")
    assert detail.endswith("rerun when the host is quieter: office resume")
    assert len(detail) <= 400 + len("run checks UNAVAILABLE: ")
    short = "`pytest` failed; fix it"
    assert blocked_detail({"verdict": "FAIL", "summary": short}) == f"run checks FAIL: {short}"
