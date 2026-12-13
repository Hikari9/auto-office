"""#711: a read-only deploy_verify / deploy_prod command passes the push detector, start and submit agree on it,
a refusal for a dynamic construct names that construct, and the user can change or clear a run's structured
deploy command with `office amend requirements --deploy-verify none`."""
from __future__ import annotations

import pytest
from conftest import PLAN_ONE

from office import amend, land, planfile, state

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}
QUOTE = "drop the post-deploy verify step"

# The commands from the issue comments, with the placeholders filled in.
FEED_CHECK = ("curl -fsS https://app.example.test/api/health >/dev/null && "
              "B=$(curl -fsS https://app.example.test/api/version | sed -E 's/.*\"build\":\"([0-9a-f]+)\".*/\\1/') && "
              "[ \"$(gh api repos/o/r/commits/$B -q .commit.tree.sha)\" = "
              "\"$(gh api repos/o/r/commits/main -q .commit.tree.sha)\" ]")
LS_REMOTE = ("sh -c 'sha=$(git ls-remote https://github.com/o/r refs/heads/main | cut -f1); "
             "gh api repos/o/r/commits/$sha/status --jq .state; curl -fsS -o /dev/null https://site.example.test/'")
GH_API = ("sh -c 'sha=$(gh api repos/o/r/commits/main --jq .sha); "
          "gh api repos/o/r/commits/$sha/status --jq .state; curl -fsS -o /dev/null https://site.example.test/'")
PYTHON_HASHES = ("python3 -c \"import hashlib, json, urllib.request; "
                 "assert hashlib.sha256(urllib.request.urlopen('https://site.example.test/a.js').read()).hexdigest()\"")
READ_ONLY = [FEED_CHECK, LS_REMOTE, GH_API, PYTHON_HASHES, "git ls-remote origin refs/heads/main",
             "git -C . ls-remote origin"]
KEYS = ["deploy_preview", "deploy_prod", "deploy_verify"]

# A real publish stays refused wherever it hides.
PUSHES = [
    "git push origin main",
    "sh -c 'sha=$(gh api repos/o/r/commits/main --jq .sha); git push origin $sha:main'",
    "echo $(git push)",
    "echo `git push`",
    "timeout 30 git push origin HEAD:main",
    "git ls-remote origin; git push origin HEAD:main",
    "sh -c \"sh -c 'git push origin main'\"",
    "xargs git push",
]
# A refusal for these names the construct and does not claim a push.
DYNAMIC = [
    ("sh -c '$CMD'", "a command name computed at runtime"),
    ("X=1 $(echo foo) arg", "a command name computed at runtime"),
    ("git frobnicate", "a git subcommand ('frobnicate') that could be an alias for push"),
    ("sh -c 'eval \"$X\"'", "`eval` of text the guard cannot read"),
    ("alias g=git; g push origin main", "`alias`"),
]


def _plan(key: str, command: str) -> str:
    return PLAN_ONE.replace("blast_radius: repo", f"blast_radius: repo\n{key}: {command}")


def _push_errors(plan: str) -> list[str]:
    return [e for e in planfile.parse(plan).errors if "Requirements" in e]


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("command", READ_ONLY)
def test_read_only_deploy_command_passes_plan_validation(key, command):
    parsed = planfile.parse(_plan(key, command))
    assert parsed.errors == [], parsed.errors
    assert parsed.requirements["deploy"] == {key.removeprefix("deploy_"): command}


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("command", PUSHES)
def test_a_real_publish_in_a_deploy_command_is_still_refused(key, command):
    errors = _push_errors(_plan(key, command))
    assert len(errors) == 1 and "unsafe manual git push" in errors[0] and key in errors[0], errors


@pytest.mark.parametrize("command,construct", DYNAMIC)
def test_a_dynamic_construct_refusal_names_the_construct_not_a_push(command, construct):
    [error] = _push_errors(_plan("deploy_verify", command))
    assert construct in error and "deploy_verify" in error, error
    assert "git push" not in error and "remote ownership" not in error, error


def test_task_checks_and_prose_stay_on_the_strict_scan():
    task_check = PLAN_ONE.replace('checks: python3 -c "import calc; assert calc.add(2, 3) == 5"', f"checks: {GH_API}")
    assert any("unsafe manual git push" in e for e in planfile.parse(task_check).errors)
    run_check = PLAN_ONE.replace("blast_radius: repo", f"blast_radius: repo\nchecks: {GH_API}")
    assert any("unsafe manual git push" in e for e in planfile.parse(run_check).errors)


@pytest.mark.parametrize("command", READ_ONLY)
def test_start_and_submit_accept_the_same_read_only_command(env, command):
    code, out = env.office("start", "deploy verify", "--planner", "inline", "--end-state", "e2e",
                           "--deploy-prod", "echo deploy", "--deploy-verify", command)
    assert code == 0, out
    env.write_plan(_plan("deploy_verify", command).replace("blast_radius: repo",
                                                          "blast_radius: repo\nend_state: e2e\ndeploy_prod: echo deploy"))
    code, out = env.office("submit")
    assert code == 0 and "plan-invalid" not in out, out


@pytest.mark.parametrize("command", PUSHES[:3])
def test_start_and_submit_refuse_the_same_push(env, command):
    code, out = env.office("start", "deploy verify", "--planner", "inline", "--deploy-verify", command)
    assert code == 4 and "unsafe-deploy-command" in out and "unsafe manual git push" in out, out
    assert env.con().execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    code, out = env.office("start", "deploy verify", "--planner", "inline")
    assert code == 0, out
    env.write_plan(_plan("deploy_verify", command))
    code, out = env.office("submit")
    assert code == 4 and "unsafe manual git push" in out, out


def _stored_deploy(env) -> dict:
    con = env.con()
    try:
        run = dict(con.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT 1").fetchone())
        return land.end_state(con, state.get_run(con, run["id"]))["deploy"]
    finally:
        con.close()


def _requirements_version(env) -> int:
    con = env.con()
    try:
        return con.execute("SELECT requirements_version FROM runs").fetchone()[0]
    finally:
        con.close()


def _add_criterion(plan: str) -> str:
    return plan.replace("calc.add(2, 3) == 5\nvisual", "calc.add(2, 3) == 5\n- calc.add(0, 0) == 0\nvisual")


def test_deploy_edits_reads_none_as_a_clear():
    assert amend.deploy_edits("deploy_verify: none\ndeploy_prod: echo a") == {"verify": None, "prod": "echo a"}
    assert amend.deploy_edits("deploy_verify: NONE") == {"verify": None}


@pytest.mark.approved
def test_amend_requirements_clears_a_deploy_command_and_a_later_contract_amend_is_not_refused(env):
    code, out = env.office("amend", "requirements", "--quote", QUOTE, "--", f"deploy_verify: {GH_API}", env=EXTERNAL)
    assert code == 0, out
    assert _stored_deploy(env) == {"verify": GH_API}
    # the plan carries the stored command, so a contract amendment passes
    env.write_plan(_add_criterion(_plan("deploy_verify", GH_API)))
    code, out = env.office("amend", "T1", "--contract", "--", "add acceptance", env=EXTERNAL)
    assert code == 0 and "requirements-change" not in out, out
    # the wedge: clearing used to be impossible, so every later contract amendment was refused
    code, out = env.office("amend", "requirements", "--quote", QUOTE, "--deploy-verify", "none", env=EXTERNAL)
    assert code == 0 and "recorded" in out, out
    assert _stored_deploy(env) == {}
    env.write_plan(_add_criterion(PLAN_ONE).replace("calc.add(0, 0) == 0", "calc.add(1, 1) == 2"))
    code, out = env.office("amend", "T1", "--contract", "--", "add acceptance", env=EXTERNAL)
    assert code == 0 and "requirements-change" not in out, out
    # a plan that restores the cleared line is not what the user authorized
    env.write_plan(_add_criterion(_plan("deploy_verify", GH_API)).replace("calc.add(0, 0) == 0", "calc.add(3, 3) == 6"))
    code, out = env.office("amend", "T1", "--contract", "--", "add acceptance", env=EXTERNAL)
    assert code != 0 and "requirements-change" in out, out


@pytest.mark.approved
def test_amend_requirements_changes_one_deploy_label_and_keeps_the_others(env):
    env.office("amend", "requirements", "--quote", QUOTE, "--",
               "deploy_prod: echo ship\ndeploy_verify: curl -fsS https://site.example.test/", env=EXTERNAL, check=0)
    code, out = env.office("amend", "requirements", "--quote", QUOTE, "--deploy-verify", FEED_CHECK,
                           "--deploy-preview", "echo preview", env=EXTERNAL)
    assert code == 0, out
    assert _stored_deploy(env) == {"prod": "echo ship", "verify": FEED_CHECK, "preview": "echo preview"}
    code, out = env.office("amend", "requirements", "--quote", QUOTE, "--deploy-prod", "none", env=EXTERNAL)
    assert code == 0, out
    assert _stored_deploy(env) == {"verify": FEED_CHECK, "preview": "echo preview"}


@pytest.mark.approved
def test_amend_deploy_flag_needs_a_requirements_amendment_and_a_quote(env):
    before = _requirements_version(env)
    code, out = env.office("amend", "T1", "--deploy-verify", "none", "--quote", QUOTE, env=EXTERNAL)
    assert code == 2 and "deploy-is-requirements" in out, out
    code, out = env.office("amend", "requirements", "--deploy-verify", "none", env=EXTERNAL)
    assert code != 0 and "user-quote-required" in out, out
    code, out = env.office("amend", "route", "T1", "--deploy-verify", "none", "--quote", QUOTE, env=EXTERNAL)
    assert code != 0 and "--deploy-verify" in out, out
    assert _requirements_version(env) == before


@pytest.mark.approved
@pytest.mark.parametrize("command", PUSHES[:3])
def test_amend_requirements_refuses_a_push_as_a_deploy_command(env, command):
    before = _requirements_version(env)
    code, out = env.office("amend", "requirements", "--quote", QUOTE, "--deploy-prod", command, env=EXTERNAL)
    assert code == 4 and "unsafe-deploy-command" in out and "unsafe manual git push" in out, out
    assert _requirements_version(env) == before and _stored_deploy(env) == {}
