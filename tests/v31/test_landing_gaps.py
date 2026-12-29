"""Landing gaps from run 10944d06: PR body notes survive pushes, `office land
--rebase` onto a moved main, and a check timeout under host load is the
environment, not a code failure."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from conftest import GOOD_ADD, PLAN_ONE, approved_run
from office import gates, prs, state
from test_land import _integration_tree, _main_tree, _run
from test_task_prs import PLAN_STACKED, gh

MARK = "<!-- office:pr run=r task=T1 -->"
NEEDS_LOADAVG = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no load average, so "
                                   "gates.host_overloaded() never reports host load there")


# ------------------------------------------------------------------ PR body

def test_merge_body_keeps_text_outside_the_office_block():
    managed = f"{prs.BEGIN}\nnew office text\n\n{MARK}\n"
    current = f"intro by user\n{prs.BEGIN}\nold office text\n\n{MARK}\n\n## Timings\nT1 223s\n"
    assert prs.merge_body(current, managed) == f"intro by user\n{managed}\n## Timings\nT1 223s\n"


def test_merge_body_replaces_a_legacy_body_and_an_unmarked_one():
    managed = f"{prs.BEGIN}\nnew\n{MARK}\n"
    assert prs.merge_body(f"old office text\n{MARK}\nnotes\n", managed) == managed + "notes\n"
    assert prs.merge_body("someone replaced it all", managed) == managed


def test_executor_notes_in_the_pr_body_survive_the_next_sync(env, monkeypatch):
    _run(env, monkeypatch, PLAN_STACKED)
    s = gh(env)
    s["prs"][0]["body"] += "\n## Coverage\nall paths hit\n"
    (env.tmp / "gh.json").write_text(json.dumps(s))
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        task = state.get_task(con, run["id"], "T1")
        prs.ensure_pr(con, run, task, state.get_dispatch(con, task["current_dispatch_id"]))
    finally:
        con.close()
    body = gh(env)["prs"][0]["body"]
    assert body.count(prs.BEGIN) == 1 and body.endswith("## Coverage\nall paths hit\n"), body


# ------------------------------------------------------------------ rebase

def _advance_main(env, bare, path: str, text: str) -> None:
    clone = env.tmp / f"advance-{path}"
    subprocess.run(["git", "clone", "-q", "--branch", "main", str(bare), str(clone)], check=True)
    (clone / path).write_text(text)
    for args in (("add", path), ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "main moved"),
                 ("push", "-q", "origin", "main")):
        subprocess.run(["git", "-C", str(clone), *args], check=True)


def test_rebase_recomposes_onto_moved_main_then_merge_matches(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _advance_main(env, bare, "NOTES.md", "unrelated\n")
    # #337: the rebase is a shared composition boundary (S-rebase) reviewed once by the lane reviewer.
    env.script(convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    code, out = env.office("land", "--rebase")
    assert code == 0 and "merges cleanly onto origin/main" in out, out
    code, data = env.ojson("status")
    con = env.con()
    try:
        landing = json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])
    finally:
        con.close()
    assert landing["integration"]["status"] == "accepted", landing
    assert landing["convergence"]["S-rebase"]["status"] == "approved", landing["convergence"]
    assert landing["integration"]["detail"] == "composed result verified"
    assert env.git("--git-dir", str(bare), "rev-parse", "main").strip() == landing["rebase"]["onto"]
    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code == 0 and "matches the reviewed integration tree" in out, out
    assert _main_tree(env, bare) == _integration_tree(env)


def test_rebase_conflict_refuses_with_the_by_hand_steps(env, monkeypatch):
    # #1719: with the carry on (the default) a conflict reopens the conflicting task instead of refusing.
    (env.repo / ".auto-office").mkdir(exist_ok=True)
    (env.repo / ".auto-office" / "config.yaml").write_text("review:\n  rebase_carry: false\n")
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _advance_main(env, bare, "calc.py", "def add(a, b):\n    return b + a  # main\n")
    code, out = env.office("land", "--rebase")
    assert code == 4 and "rebase-conflict" in out and "calc.py" in out and "compose by hand" in out, out
    code, out = env.office("land", "--rebase")
    assert "rebase-conflict" in out, out  # nothing was recorded


def test_rebase_when_main_has_not_moved_is_a_no_op(env, monkeypatch):
    _run(env, monkeypatch, PLAN_STACKED)
    code, out = env.office("land", "--rebase")
    assert code == 0 and "nothing to rebase" in out, out


# ------------------------------------------------------------------ check timeout under load

def test_host_overloaded_compares_load_with_cpus(monkeypatch):
    monkeypatch.setattr(gates.portable, "loadavg", lambda: (100.0, 0, 0))
    monkeypatch.setattr(gates.os, "cpu_count", lambda: 10)
    assert gates.host_overloaded() == "host load 100 exceeds 20 (10 CPUs)"
    monkeypatch.setattr(gates.portable, "loadavg", lambda: (5.0, 0, 0))
    assert gates.host_overloaded() is None


@NEEDS_LOADAVG
def test_run_check_timeout_under_load_is_unavailable_not_a_finding(env, monkeypatch):
    plan = PLAN_ONE.replace("blast_radius: repo\n", "blast_radius: repo\nchecks: sleep 5\n")
    (env.repo / ".auto-office").mkdir(exist_ok=True)
    (env.repo / ".auto-office" / "config.yaml").write_text("verification:\n  check_timeout_seconds: 2\n")
    monkeypatch.setenv("OFFICE_CHECK_LOAD_FACTOR", "0")  # any load counts as overloaded
    approved_run(env, plan=plan, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)
    con = env.con()
    try:
        landing = json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])
    finally:
        con.close()
    detail = landing["integration"]["detail"]
    assert landing["integration"]["status"] == "blocked" and "UNAVAILABLE" in detail and "host load" in detail, landing


@NEEDS_LOADAVG
def test_task_check_timeout_under_load_blocks_then_resume_reruns_it(env, monkeypatch):
    marker = env.tmp / "slow-once"
    plan = PLAN_ONE.replace('checks: python3 -c "import calc; assert calc.add(2, 3) == 5"',
                            f"checks: test -f {marker.as_posix()} || (touch {marker.as_posix()}; sleep 5)")
    assert plan != PLAN_ONE
    (env.repo / ".auto-office").mkdir(exist_ok=True)
    (env.repo / ".auto-office" / "config.yaml").write_text("verification:\n  check_timeout_seconds: 2\n")
    monkeypatch.setenv("OFFICE_CHECK_LOAD_FACTOR", "0")
    approved_run(env, plan=plan, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("dispatch", "T1", check=0)
    code, data = env.ojson("status")
    assert data["data"]["tasks"]["T1"] == "blocked", data
    env.office("resume", check=0)
    code, data = env.ojson("status")
    assert data["data"]["tasks"]["T1"] == "accepted", data


# ------------------------------------------------------------------ automatic rebase

def test_run_checks_failing_on_a_moved_base_rebase_and_continue(env, monkeypatch):
    """Run checks that fail only because the base is stale do not discard the
    accepted work: integration rebases onto the moved main and re-checks there."""
    # Passes on the base (calc.py still raises) and fails once T1's change is composed without main's fix (#629).
    needle = GOOD_ADD.splitlines()[1].strip()  # the task's change: "return a + b"
    plan = PLAN_STACKED.replace("blast_radius: repo\n",
                                f"blast_radius: repo\nchecks: ! grep -qF '{needle}' calc.py || test -f MAIN_FIX\n", 1)
    bare, _, _ = _run(env, monkeypatch, plan)
    con = env.con()
    try:
        landing = json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])
    finally:
        con.close()
    assert landing["integration"]["status"] == "blocked", landing  # main has not moved: the failure stands
    _advance_main(env, bare, "MAIN_FIX", "fixed on main\n")
    # #337: the rebase is a shared composition boundary (S-rebase) reviewed once by the lane reviewer.
    env.script(convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}])
    env.office("resume", check=0)
    con = env.con()
    try:
        landing = json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])
        kinds = [r[0] for r in con.execute("SELECT kind FROM events ORDER BY seq")]
    finally:
        con.close()
    assert "integration.auto_rebase" in kinds, kinds
    assert landing["rebase"]["onto"] == env.git("--git-dir", str(bare), "rev-parse", "main").strip(), landing
    assert landing["integration"]["status"] == "accepted", landing


def test_1659_land_goes_on_from_the_merges_after_a_main_check_timed_out(env, monkeypatch):
    busy = env.tmp / "busy"
    slow = f"python3 -c \"import os, time; time.sleep(60 if os.path.exists('{busy.as_posix()}') else 0)\""
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED.replace(
        "blast_radius: repo\n", f"blast_radius: repo\nend_state: merge\nchecks: {slow}\n"))
    _advance_main(env, bare, "NOTES.md", "unrelated\n")
    pinned = state.pinned_config

    def one_second(run):
        config = pinned(run)
        return {**config, "verification": {**(config.get("verification") or {}), "check_timeout_seconds": 1}}

    busy.write_text("")
    with monkeypatch.context() as patch:
        patch.setattr(state, "pinned_config", one_second)
        code, out = env.office("land")
    assert code == 4 and "main-checks-unavailable" in out and "Traceback" not in out, out
    assert [p["state"] for p in gh(env)["prs"]] == ["merged", "merged"]
    merges = sum(c[:2] == ["pr", "merge"] for c in gh(env)["calls"])
    con = env.con()
    try:
        landing = json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])
        assert not landing.get("merged"), "a check that did not finish is no pass: nothing is recorded as landed"
        busy.unlink()
        code, out = env.office("land")
        assert code == 0, out
        assert json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])["merged"]["commit"]
    finally:
        con.close()
    assert sum(c[:2] == ["pr", "merge"] for c in gh(env)["calls"]) == merges, "nothing is merged twice"


# ------------------------------------------------------------------ run checks on merged main (#1517)

def _py(code: str) -> str:
    return f'python3 -c "{code}"'


GREEN = _py("print('ok')")
OLD_LINT = _py("print('FAILED lint: old.py:1 unused name'); raise SystemExit(1)")
RUNNER_TIMEOUT = _py("import os; print('Test timed out in 5000ms') if os.path.exists('NOTES.md') else print('ok'); "
                     "raise SystemExit(1 if os.path.exists('NOTES.md') else 0)")
BOTH = "import os; both = os.path.exists('NOTES.md') and os.path.exists('calc.py') and 'return' in open('calc.py').read(); "


def _landing(env) -> dict:
    con = env.con()
    try:
        return json.loads(con.execute("SELECT landing_json FROM runs").fetchone()[0])
    finally:
        con.close()


def _land_on_a_moved_main(env, monkeypatch, *checks):
    """Integration accepted the run; main then gained NOTES.md, so its merged tree gets the run checks again."""
    listed = "checks:\n" + "".join(f"- {c}\n" for c in checks)
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED.replace(
        "blast_radius: repo\n", f"blast_radius: repo\nend_state: merge\n{listed}"))
    assert _landing(env)["integration"]["status"] == "accepted", _landing(env)
    _advance_main(env, bare, "NOTES.md", "unrelated\n")
    before = env.git("--git-dir", str(bare), "rev-parse", "main").strip()
    return before, *env.office("land")


def test_1517_a_failure_proven_on_main_before_the_first_merge_lands_and_is_shown_as_not_green(env, monkeypatch):
    before, code, out = _land_on_a_moved_main(env, monkeypatch, GREEN, OLD_LINT)
    assert code == 0, out
    landing = _landing(env)
    record = landing["main_preexisting"]
    assert record["base"] == before == landing["premerge"]["commit"] and record["commit"] == landing["merged"]["commit"]
    assert [c["command"] for c in record["checks"]] == [OLD_LINT], record
    said = f"pre-existing, not green: `{OLD_LINT}`"
    assert said in out, out
    assert said in env.office("status", check=0)[1]
    comments = [c for c in gh(env)["calls"] if c[:2] == ["pr", "comment"] and said in " ".join(c)]
    assert len(comments) == 1 and comments[0][2] == "2", "one comment, on the run's last merged PR"
    assert said in env.office("close", check=0)[1]


@pytest.mark.parametrize("name, check", [
    ("new", _py(BOTH + "print('FAILED new') if both else None; raise SystemExit(1 if both else 0)")),
    ("changed", _py(BOTH + "print('FAILED old'); print('FAILED new') if both else None; raise SystemExit(1)")),
    ("other exit", _py(BOTH + "print('FAILED old'); raise SystemExit(3 if both else 1)")),
    ("no output", _py("raise SystemExit(1)")),
    ("runner timeout", RUNNER_TIMEOUT),
    ("names a changed file", _py("import os; print('FAILED calc.py:1') if os.path.exists('NOTES.md') else print('ok'); "
                                 "raise SystemExit(1 if os.path.exists('NOTES.md') else 0)")),
], ids=["new", "changed", "exit", "silent", "runner-timeout", "changed-file"])
def test_1517_a_failure_without_that_proof_still_blocks(env, monkeypatch, name, check):
    # OLD_LINT is proven each time: one unproven failure next to it is enough to block.
    monkeypatch.setattr(gates.portable, "loadavg", lambda: (0.0, 0, 0))  # a loaded host answers "unavailable" instead
    _, code, out = _land_on_a_moved_main(env, monkeypatch, GREEN, OLD_LINT, check)
    assert code == 4 and "main-checks-failed" in out and "not green" not in out, out
    assert "not proven to fail the same way" in out, out
    landing = _landing(env)
    assert not landing.get("merged") and not landing.get("main_preexisting"), landing


def test_1517_a_runner_timeout_under_load_blocks_as_unavailable(env, monkeypatch):
    monkeypatch.setattr(gates.portable, "loadavg", lambda: (1_000_000.0, 0, 0))
    _, code, out = _land_on_a_moved_main(env, monkeypatch, GREEN, OLD_LINT, RUNNER_TIMEOUT)
    assert code == 4 and "main-checks-unavailable" in out and "host load" in out and "not green" not in out, out
    landing = _landing(env)
    assert not landing.get("merged") and not landing.get("main_preexisting"), landing


def test_1517_a_tip_that_could_not_be_fetched_before_the_first_merge_is_no_base(env, monkeypatch):
    from office import land
    real, fetches = land._git, []

    def git(repo, *args, **kw):
        if args == ("fetch", "-q", "origin", "main"):
            fetches.append(args)
            if len(fetches) > 1 and not any(c[:2] == ["pr", "merge"] for c in gh(env)["calls"]):  # only the conflict check could read it
                return subprocess.CompletedProcess(args, 128, "", "no route to host")
        return real(repo, *args, **kw)

    monkeypatch.setattr(land, "_git", git)
    _, code, out = _land_on_a_moved_main(env, monkeypatch, GREEN, OLD_LINT)
    assert code == 4 and "before the first merge is not proven" in out, out
    assert not _landing(env).get("premerge") and not _landing(env).get("merged")


def test_1517_the_base_is_read_again_when_the_first_merge_is_tried_again(env, monkeypatch):
    """The default branch moved between the two tries: the proof is about the tip the merge that worked landed on."""
    from office import land
    real, tips = land._merge_pinned, []

    def behind_once(con, run, *args):
        if not tips:
            bare = env.git("remote", "get-url", "origin").strip()
            _advance_main(env, bare, "MORE.md", "moved again\n")
            tips.append(env.git("--git-dir", bare, "rev-parse", "main").strip())
            return subprocess.CompletedProcess(args, 1, "", "head branch is not up to date with the base branch")
        return real(con, run, *args)

    monkeypatch.setattr(land, "_merge_pinned", behind_once)
    monkeypatch.setattr(land, "_update_branch", lambda con, run, task, pr: pr)
    before, code, out = _land_on_a_moved_main(env, monkeypatch, GREEN, OLD_LINT)
    assert code == 0 and tips[0] != before, out
    assert _landing(env)["premerge"]["commit"] == _landing(env)["main_preexisting"]["base"] == tips[0]


def test_1517_a_missing_program_is_no_failure_to_compare(env, monkeypatch):
    missing = _py("import os; raise SystemExit(127 if os.path.exists('NOTES.md') else 0)")
    _, code, out = _land_on_a_moved_main(env, monkeypatch, GREEN, missing)
    assert code == 4 and "main-checks-unavailable" in out and "is missing" in out, out
    assert not _landing(env).get("merged")


def test_1517_nothing_green_or_no_recorded_base_blocks(env, monkeypatch):
    """With no passing run check nothing verifies main, and a land that did not record the tip has no base."""
    from office import land
    only_with_notes = _py("import os; bad = os.path.exists('NOTES.md'); print('FAILED notes' if bad else 'ok'); raise SystemExit(bad)")
    _, code, out = _land_on_a_moved_main(env, monkeypatch, only_with_notes)
    assert code == 4 and "every run check fails" in out, out
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        land._record(con, run, premerge=None, run_checks=[GREEN, only_with_notes])
    finally:
        con.close()
    code, out = env.office("land")
    assert code == 4 and "before the first merge is not proven" in out, out


@pytest.mark.parametrize("field, first_merge_in_it", [("rollback", False), ("rollback", True), ("premerge", True)],
                         ids=["older-exact", "older-read-after-the-first-merge", "read-after-a-merge-by-hand"])
def test_1517_the_base_counts_only_when_github_proves_the_first_merge_landed_on_it(
        env, monkeypatch, field, first_merge_in_it):
    from office import land
    from office.state import Refused

    def older(con, run, main, *args):
        raise Refused("main-checks-failed", "an older Office stops here")

    with pytest.MonkeyPatch.context() as patch:  # it recorded no premerge and blocked on any failure
        patch.setattr(land, "_record_premerge", lambda *a: None)
        patch.setattr(land, "_settle_main_failures", older)
        before, code, out = _land_on_a_moved_main(env, monkeypatch, GREEN, OLD_LINT)
    assert code == 4 and "an older Office stops here" in out, out
    assert "premerge" not in _landing(env) and _landing(env)["rollback"] == before
    if first_merge_in_it:  # the second merge did land on this commit, but it holds the run's first one
        con = env.con()
        try:
            run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
            first = gh(env)["prs"][0]["merge_commit"]
            land._record(con, run, **{field: first if field == "rollback" else {"commit": first}})
        finally:
            con.close()
    code, out = env.office("land")
    if first_merge_in_it:
        assert code == 4 and "before the first merge is not proven" in out, out
        assert not _landing(env).get("merged")
    else:
        assert code == 0 and _landing(env)["main_preexisting"]["base"] == before, out


@pytest.mark.parametrize("retry", ["land", "close"])
def test_1517_a_comment_that_could_not_be_posted_is_tried_again(env, monkeypatch, retry):
    from office import land
    real = land._gh

    def gh_down(run, *args, **kw):
        if args[:2] == ("pr", "comment") and "not green" in args[-1]:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
        return real(run, *args, **kw)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(land, "_gh", gh_down)
        _, code, out = _land_on_a_moved_main(env, monkeypatch, GREEN, OLD_LINT)
    assert code == 0 and "could not be posted" in out, out

    def comments():
        return [c for c in gh(env)["calls"] if c[:2] == ["pr", "comment"] and "not green" in " ".join(c)]

    assert not comments()
    env.office(retry, check=0)
    assert len(comments()) == 1
    if retry == "land":
        env.office("close", check=0)
        assert len(comments()) == 1, "posted once"
