"""`worktree.setup` (#255): a repo-declared command run once in each new worktree.

Tests use a trivial shell command as the setup; no package manager runs."""
from __future__ import annotations

import json
from pathlib import Path

from conftest import GOOD_ADD, PLAN_ONE, approved_run
from office import briefs, worktree_setup

INSTALL = "mkdir -p node_modules && echo installed >> node_modules/marker"
PLAN_RC = PLAN_ONE.replace("blast_radius: repo\n", "blast_radius: repo\nchecks: test -f node_modules/marker\n")
EXECUTOR = [{"write": {"calc.py": GOOD_ADD}, "submit": True}]


import pytest as _pytest  # noqa: E402

pytestmark = _pytest.mark.integration


def _config(env, setup, **extra):
    """Commit a .gitignore (so installed deps never reach a revision) and write the repo config."""
    (env.repo / ".gitignore").write_text("node_modules/\n.office/\n")
    env.git("add", ".gitignore")
    env.git("commit", "-qm", "ignore deps")
    worktree = {"setup": setup, **extra}
    lines = ["worktree:"] + [f"  {k}: {json.dumps(v)}" for k, v in worktree.items()]
    (env.repo / ".auto-office").mkdir(exist_ok=True)
    (env.repo / ".auto-office" / "config.yaml").write_text("\n".join(lines) + "\n")


def _events(env, kind):
    con = env.con()
    try:
        return [dict(r) for r in con.execute("SELECT * FROM events WHERE kind=? ORDER BY seq", (kind,)).fetchall()]
    finally:
        con.close()


def _dispatch_dir(env):
    con = env.con()
    try:
        run_id = con.execute("SELECT id FROM runs").fetchone()[0]
        did = con.execute("SELECT id FROM dispatches WHERE kind='executor' LIMIT 1").fetchone()[0]
    finally:
        con.close()
    return next(env.state.glob(f"**/{run_id}/dispatches/{did}"))


def _run_dict(setup=None, **kw):
    return {"policy": {"worktree": ({"setup": setup, **kw} if setup is not None else kw)}}


# ------------------------------------------------------------------ settings and decisions


def test_settings_default_to_no_setup_all_three_kinds():
    cfg = worktree_setup.settings({"policy": {}})
    assert cfg == {"setup": "", "timeout": 600, "applies_to": ["task", "integration", "check"], "inputs": []}


def test_applies_to_limits_kinds_and_unset_runs_nothing(tmp_path):
    run = _run_dict("true", applies_to=["task"])
    assert worktree_setup.should_run(run, tmp_path, "task", created=True)
    assert not worktree_setup.should_run(run, tmp_path, "integration", created=True)
    assert not worktree_setup.should_run(_run_dict(), tmp_path, "task", created=True)


def test_reuse_reruns_only_when_the_lockfile_changed(tmp_path):
    run = _run_dict("true")
    (tmp_path / "pnpm-lock.yaml").write_text("a\n")
    res = worktree_setup.execute(run, tmp_path, tmp_path / "setup.log", marker=True)
    assert res["exit"] == 0
    assert not worktree_setup.should_run(run, tmp_path, "task", created=False)
    (tmp_path / "pnpm-lock.yaml").write_text("b\n")
    assert worktree_setup.should_run(run, tmp_path, "task", created=False)
    assert worktree_setup.should_run(run, tmp_path, "task", created=True)


def test_timeout_kills_the_command_and_reports_124(tmp_path):
    run = _run_dict("echo started; sleep 30", setup_timeout_s=1)
    res = worktree_setup.execute(run, tmp_path, tmp_path / "setup.log")
    assert res["exit"] == 124 and res["timed_out"] and res["seconds"] < 10
    assert "timed out" in worktree_setup.failure_text(res)


def test_executor_brief_forbids_sharing_node_modules_and_names_a_failed_log():
    packet = {"task_id": "T1", "title": "t", "scope": ["a.py"], "plan_version": 1, "requirements_version": 1}
    failed = {"command": "pnpm install", "exit": 1, "log": "/x/setup.log"}
    text = briefs.executor_brief(None, {"id": "r"}, packet, setup=failed)
    assert "never symlink or copy node_modules" in text
    assert "SETUP FAILED" in text and "/x/setup.log" in text


# ------------------------------------------------------------------ end to end


def test_new_task_worktree_is_installed_before_the_agent_and_recorded(env):
    _config(env, INSTALL)
    approved_run(env, executor=EXECUTOR, convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    code, out = env.office("dispatch", "T1", check=0)
    con = env.con()
    wt = Path(con.execute("SELECT worktree FROM dispatches WHERE kind='executor'").fetchone()[0])
    assert (wt / "node_modules" / "marker").read_text() == "installed\n"  # ran once, not per resume
    ddir = _dispatch_dir(env)
    assert (ddir / "setup.log").exists()
    rec = json.loads((ddir / "setup.json").read_text())
    assert rec["exit"] == 0 and rec["seconds"] >= 0 and rec["command"] == INSTALL
    assert "SETUP Office ran" in (ddir / "brief.md").read_text()
    assert "never symlink or copy node_modules" in (ddir / "brief.md").read_text()
    done = _events(env, "setup.done")
    assert done and json.loads(done[0]["payload_json"])["exit"] == 0


def test_failing_setup_notifies_emits_setup_failed_and_still_launches(env):
    _config(env, "echo boom-line; exit 3")
    approved_run(env, executor=EXECUTOR, convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    code, shown = env.office("dispatch", "T1", env={"OFFICE_WORKER_LAUNCHER": "external"}, check=0)
    ddir = _dispatch_dir(env)
    assert "boom-line" in (ddir / "setup.log").read_text()
    assert json.loads((ddir / "setup.json").read_text())["exit"] == 3
    failed = _events(env, "setup.failed")
    assert failed and failed[0]["audience"] == "orchestrator" and "exit 3" in failed[0]["summary"]
    notices = [e for e in _events(env, "launch") if "worktree setup failed" in e["summary"]]
    assert notices and "boom-line" in notices[0]["summary"] and "setup.log" in notices[0]["summary"]
    brief = (ddir / "brief.md").read_text()
    assert "SETUP FAILED" in brief and str(ddir / "setup.log") in brief
    # The orchestrator-audience event is what office dispatch / wait / status print as news.
    assert "worktree setup failed" in shown, shown


def test_setup_command_not_found_stops_the_dispatch_with_the_doctor_hint(env):
    """#364: exit 127 (command not found) fails the same way in every worktree, so no agent starts."""
    _config(env, "office-no-such-setup-tool-364 install")
    approved_run(env, executor=EXECUTOR, convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", env={"OFFICE_WORKER_LAUNCHER": "external"}, check=None)
    ddir = _dispatch_dir(env)
    assert json.loads((ddir / "setup.json").read_text())["exit"] == 127
    assert not (ddir / "brief.md").exists()  # stopped before the brief and the agent
    con = env.con()
    task = dict(con.execute("SELECT status, pause_reason FROM tasks WHERE id='T1'").fetchone())
    assert task["status"] == "blocked", task
    assert "command not found (exit 127)" in task["pause_reason"] and "office doctor" in task["pause_reason"], task
    # Other nonzero exits stay a notice: test_failing_setup_notifies_emits_setup_failed_and_still_launches.


def test_no_setup_configured_changes_nothing(env):
    approved_run(env, executor=EXECUTOR, convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)
    ddir = _dispatch_dir(env)
    assert not (ddir / "setup.log").exists()
    assert not _events(env, "setup.done") and not _events(env, "setup.failed")


def test_integration_runs_setup_so_run_level_checks_need_no_install_prefix(env):
    _config(env, INSTALL)
    approved_run(env, plan=PLAN_RC, executor=EXECUTOR, convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    landing = json.loads(con.execute("SELECT landing_json FROM runs WHERE id=?", (run_id,)).fetchone()[0])
    assert landing["run_checks"] == ["test -f node_modules/marker"]
    assert landing["integration"]["status"] == "accepted", landing
    kinds = [json.loads(e["payload_json"])["kind"] for e in _events(env, "setup.done")]
    assert "integration" in kinds and "task" in kinds


def test_doctor_suggests_setup_when_pnpm_lock_exists_and_none_is_set(env):
    (env.repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    code, out = env.office("doctor")
    assert "worktree.setup is not set" in out and "pnpm install --offline --frozen-lockfile" in out, out
    _config(env, "true")
    code, out = env.office("doctor")
    assert "worktree.setup is not set" not in out, out


def test_doctor_names_a_setup_tool_that_is_not_on_path(env):
    """#479: `pnpm install` with no pnpm exits 127 in every worktree; doctor says so up front."""
    _config(env, "office-no-such-tool install --frozen-lockfile")
    code, out = env.office("doctor")
    assert "office-no-such-tool is not on PATH" in out, out
    (env.repo / ".auto-office" / "config.yaml").write_text(  # a covered alternative is not a problem
        'worktree:\n  setup: "office-no-such-tool install || true"\n')
    code, out = env.office("doctor")
    assert "not on PATH" not in out, out


def test_missing_or_failed_marker_runs_setup_on_reuse_and_only_success_marks_done(tmp_path):
    run = _run_dict("test -f ok-flag")
    # Office stopped after creating the worktree and before setup finished: no marker.
    assert worktree_setup.should_run(run, tmp_path, "task", created=False)
    failed = worktree_setup.execute(run, tmp_path, tmp_path / "setup.log", marker=True)
    assert failed["exit"] != 0 and not (tmp_path / worktree_setup.MARKER).exists()
    assert worktree_setup.should_run(run, tmp_path, "task", created=False)  # a failure retries next launch
    (tmp_path / "ok-flag").write_text("")
    assert worktree_setup.execute(run, tmp_path, tmp_path / "setup.log", marker=True)["exit"] == 0
    assert not worktree_setup.should_run(run, tmp_path, "task", created=False)  # completed: no rerun


def _done(run, tmp_path):
    assert worktree_setup.execute(run, tmp_path, tmp_path / "setup.log", marker=True)["exit"] == 0
    return worktree_setup.should_run(run, tmp_path, "task", created=False)


def test_custom_setup_inputs_decide_staleness(tmp_path):
    run = _run_dict("true", setup_inputs=["config/deps.txt"])
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "deps.txt").write_text("a\n")
    (tmp_path / "pnpm-lock.yaml").write_text("x\n")
    assert not _done(run, tmp_path)
    (tmp_path / "pnpm-lock.yaml").write_text("y\n")  # not an input when setup_inputs is set
    assert not worktree_setup.should_run(run, tmp_path, "task", created=False)
    (tmp_path / "config" / "deps.txt").write_text("b\n")
    assert worktree_setup.should_run(run, tmp_path, "task", created=False)


def test_nested_and_extra_lockfiles_count_but_node_modules_does_not(tmp_path):
    run = _run_dict("true")
    (tmp_path / "web").mkdir()
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "web" / "pnpm-lock.yaml").write_text("a\n")
    (tmp_path / "composer.lock").write_text("a\n")
    (tmp_path / "node_modules" / "pkg" / "yarn.lock").write_text("a\n")
    assert not _done(run, tmp_path)
    (tmp_path / "node_modules" / "pkg" / "yarn.lock").write_text("b\n")
    assert not worktree_setup.should_run(run, tmp_path, "task", created=False)
    (tmp_path / "web" / "pnpm-lock.yaml").write_text("b\n")
    assert worktree_setup.should_run(run, tmp_path, "task", created=False)
    assert not _done(run, tmp_path)
    (tmp_path / "composer.lock").write_text("b\n")
    assert worktree_setup.should_run(run, tmp_path, "task", created=False)


def test_editing_the_setup_command_reruns_it(tmp_path):
    assert not _done(_run_dict("true"), tmp_path)
    assert worktree_setup.should_run(_run_dict("true && true"), tmp_path, "task", created=False)


# ------------------------------------------------------------------ a resume takes the repo's current setup (#1754)

APPROVE = {"reply": "VERDICT: APPROVED\nNEXT proceed"}
PLAN_BUILD = PLAN_ONE.replace("blast_radius: repo\n", "blast_radius: repo\nchecks: pnpm run build\n").replace(
    "scope: calc.py", "scope: calc.py, .auto-office/config.yaml")


def _nextjs(env):
    """A Next.js repo whose `pnpm run build` finds `next` only where worktree.setup installed the packages."""
    (env.repo / ".gitignore").write_text("node_modules/\n.office/\n")
    (env.repo / "package.json").write_text(
        '{"dependencies":{"next":"^15.0.0"},"scripts":{"build":"next build"},"packageManager":"pnpm@10"}\n')
    env.git("add", ".gitignore", "package.json")
    env.git("commit", "-qm", "Next.js package")
    tool = env.bin / "pnpm"
    tool.write_text("#!/bin/sh\nif [ -f node_modules/marker ]; then echo built; exit 0; fi\n"
                    "echo 'sh: next: command not found' >&2\nexit 1\n")
    tool.chmod(0o755)


def _write_setup(env, text):
    (env.repo / ".auto-office").mkdir(exist_ok=True)
    (env.repo / ".auto-office" / "config.yaml").write_text(text)


def _row(env, sql):
    con = env.con()
    try:
        return dict(con.execute(sql).fetchone())
    finally:
        con.close()


def _lane(env):
    return json.loads(_row(env, "SELECT landing_json FROM runs")["landing_json"])["convergence"]["L-T1"]


def _pinned_setup(env):
    return json.loads(_row(env, "SELECT policy_json FROM runs")["policy_json"])["worktree"]["setup"]


def test_resume_takes_the_current_setup_so_the_review_checkout_is_installed(env):
    _nextjs(env)
    # The executor commits its own worktree.setup on the task branch: a resume must never take that one.
    approved_run(env, plan=PLAN_BUILD, convergence_reviewer=[APPROVE], executor=[
        {"write": {"calc.py": GOOD_ADD, ".auto-office/config.yaml": "worktree:\n  setup: touch from-task-branch\n"},
         "submit": True}])
    env.office("dispatch", "T1", check=0)
    lane = _lane(env)
    assert lane["status"] == "blocked", lane
    # The missing program is explained by the empty setup, not by the check.
    assert "worktree.setup is empty" in lane["detail"] and ".auto-office/config.yaml" in lane["detail"], lane
    assert "check command not found" not in lane["detail"], lane
    accepted = _row(env, "SELECT status, accepted_revision_id FROM tasks WHERE id='T1'")
    assert accepted["status"] == "accepted"

    env.office("resume", check=0)  # nothing set in the repo yet
    assert _pinned_setup(env) == "" and not _events(env, "run.setup_applied")
    assert _lane(env)["status"] == "blocked"

    _write_setup(env, f"worktree:\n  setup: {json.dumps(INSTALL)}\n")
    code, out = env.office("resume", check=0)
    assert "worktree.setup" in out and INSTALL in out, out
    assert _lane(env)["status"] == "approved", _lane(env)
    checks = [json.loads(e["payload_json"]) for e in _events(env, "setup.done")]
    assert any(p["kind"] == "check" and p["command"] == INSTALL and "lane-build-" in p["log"] for p in checks), checks
    applied = _events(env, "run.setup_applied")
    assert len(applied) == 1 and json.loads(applied[0]["payload_json"]) == {"from": "", "to": INSTALL}, applied

    reviews = "SELECT COUNT(*) AS n FROM gates WHERE kind='convergence_review'"
    before = _row(env, reviews)
    _write_setup(env, "worktree:\n  setup: 'true'\n")
    env.office("resume", check=0)  # a new value after the review keeps the accepted task and the finished review
    env.office("resume", check=0)  # an unchanged value records nothing
    assert _pinned_setup(env) == "true" and len(_events(env, "run.setup_applied")) == 2
    assert _row(env, reviews) == before and _lane(env)["status"] == "approved"
    assert _row(env, "SELECT status, accepted_revision_id FROM tasks WHERE id='T1'") == accepted
    assert _row(env, "SELECT COUNT(*) AS n FROM dispatches WHERE kind='executor'") == {"n": 1}


@_pytest.mark.parametrize("text, setup, notice", [
    (None, "npm ci", False),                                   # no config file: the pinned value stays
    ("review: {}\n", "npm ci", False),                         # a file that does not state the key leaves it alone
    ("worktree:\n  setup: ''\n", "", True),                    # an explicit empty value clears it
    ("worktree:\n  setup: pnpm install\n", "pnpm install", True),
    ("worktree:\n  setup: [npm, ci]\n", "npm ci", True),       # not a command: kept, and said
    ("worktree: {setup: [\n", "npm ci", True),                  # unreadable: kept, and said
])
def test_adopt_current_reads_only_a_stated_command(env, text, setup, notice):
    from office import db, state
    _config(env, "npm ci")
    approved_run(env)
    config = env.repo / ".auto-office" / "config.yaml"
    config.unlink() if text is None else config.write_text(text)
    con = env.con()
    try:
        run = state.find_run(con, _row(env, "SELECT id FROM runs")["id"])
        with db.transaction(con, run["id"]):
            said = worktree_setup.adopt_current(con, run)
    finally:
        con.close()
    assert _pinned_setup(env) == setup and bool(said) is notice, said
    assert len(_events(env, "run.setup_applied")) == (setup != "npm ci")


def test_a_worker_never_moves_the_setup(env, monkeypatch):
    from office import db, state
    approved_run(env)
    _write_setup(env, "worktree:\n  setup: npm ci\n")
    monkeypatch.setenv("OFFICE_ROLE", "executor")
    con = env.con()
    try:
        run = state.find_run(con, _row(env, "SELECT id FROM runs")["id"])
        with db.transaction(con, run["id"]):
            assert worktree_setup.adopt_current(con, run) is None
    finally:
        con.close()
    assert _pinned_setup(env) == "" and not _events(env, "run.setup_applied")


def test_config_names_resume_for_a_moved_setup(env):
    approved_run(env)
    _write_setup(env, "worktree:\n  setup: npm ci\n")
    code, out = env.office("config", "--run", _row(env, "SELECT id FROM runs")["id"][:8], "worktree.setup", check=0)
    assert "npm ci" in out and "until office resume" in out, out


def test_the_block_message_asks_for_an_own_check_item(env):
    _nextjs(env)
    chained = PLAN_BUILD.replace("checks: pnpm run build\n", "checks: pnpm install && pnpm run build\n")
    approved_run(env, plan=chained, executor=EXECUTOR, convergence_reviewer=[APPROVE])
    env.office("dispatch", "T1", check=0)
    lane = _lane(env)
    assert lane["status"] == "blocked" and "own check item" in lane["detail"] and "&&" in lane["detail"], lane


def test_submit_help_shows_the_build_as_its_own_check_item(env):
    code, out = env.office("submit", "--help")
    assert code == 0 and "own check item" in out and "\n    - pnpm run build\n" in out, out
