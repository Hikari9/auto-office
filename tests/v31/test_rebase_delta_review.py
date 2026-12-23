"""#1719: a patch that differs on the moved base gets one review of only the difference; a move that conflicts
reopens the first conflicting task for its executor."""
from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest

from office import land, state
from conftest import GOOD_ADD, GOOD_MUL, PLAN_TWO, start_inline
from test_task_prs import PLAN_STACKED, gh, github, remote_head

try:
    from office import rebase_carry
except ImportError:  # without the module each test that needs it fails, rather than the file failing to collect
    rebase_carry = None

APPROVE = {"reply": "VERDICT: APPROVED\nNEXT proceed"}
# Committed before the run starts, so the run and the default branch can change different parts of one file.
PADDING = "".join(f"# line {i}\n" for i in range(30))
GOOD_SUB = "def sub(a, b):\n    return a - b\n"
PLAN_THREE = PLAN_STACKED + """
### T3: Implement sub
scope: sub.py
depends: T2
checks: python3 -c "import sub; assert sub.sub(5, 3) == 2"
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
accept:
- sub.sub(5, 3) == 2
visual: none
"""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


def _run(env, monkeypatch, plan: str = PLAN_STACKED, tasks=("T1", "T2")) -> Path:
    (env.repo / "calc.py").write_text(PADDING)
    _git(env.repo, "add", "calc.py")
    _git(env.repo, "commit", "-qm", "calc exists")
    bare = github(env, monkeypatch)
    env.trust()
    work = {"calc.py": PADDING + GOOD_ADD, "mul.py": GOOD_MUL, "sub.py": GOOD_SUB}
    env.script(executor=[{"write": {name: work[name]}, "submit": True}
                         for name in ("calc.py", "mul.py", "sub.py")[:len(tasks)]],
               convergence_reviewer=[APPROVE])
    start_inline(env, plan=plan, extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    env.office("dispatch", *tasks, check=0)
    assert _tasks(env) == dict.fromkeys(tasks, "accepted")
    env.script(convergence_reviewer=[APPROVE])
    return bare


def _move_main(env, bare: Path, files: dict[str, str]) -> str:
    clone = env.tmp / f"move-{uuid.uuid4().hex[:6]}"
    subprocess.run(["git", "clone", "-q", "--branch", "main", str(bare), str(clone)], check=True)
    _git(clone, "config", "user.email", "t@t")
    _git(clone, "config", "user.name", "t")
    for name, text in files.items():
        (clone / name).write_text(text)
        _git(clone, "add", name)
    _git(clone, "commit", "-qm", "main moved")
    _git(clone, "push", "-q", "origin", "main")
    return remote_head(bare, "main")


def _sql(env, query: str, *args) -> list:
    con = env.con()
    try:
        rows = con.execute(query, args).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def _tasks(env) -> dict:
    return {r[0]: r[1] for r in _sql(env, "SELECT id, status FROM tasks ORDER BY id") if r[0].startswith("T")}


def _landing(env) -> dict:
    return json.loads(_sql(env, "SELECT landing_json FROM runs")[0][0])


def _gates(env) -> dict:
    """Lane review gates per scope."""
    return {r[0]: r[1] for r in _sql(env, "SELECT scope, COUNT(*) FROM gates WHERE subject='lane' GROUP BY scope")}


def _rebase(env) -> str:
    code, out = env.office("land", "--rebase")
    assert code == 0, out
    return out


def _review_brief(env) -> str:
    """The brief the S-rebase reviewer was given."""
    did = _sql(env, "SELECT reviewer_dispatch_id FROM gates WHERE scope='S-rebase' ORDER BY created_at DESC")[0][0]
    return next(env.state.rglob(f"{did}/brief.md")).read_text()


def _lane_commit(env) -> str:
    return _landing(env)["convergence"]["L-T1"]["approved"]["commit"]


# ------------------------------------------------------------------ the difference review

def test_a_small_difference_is_reviewed_alone_and_says_what_it_builds_on(env, monkeypatch):
    bare = _run(env, monkeypatch)
    approved = _lane_commit(env)
    gate = _sql(env, "SELECT id FROM gates WHERE scope='L-T1'")[0][0]
    _move_main(env, bare, {"calc.py": "# from main\n" + PADDING})
    seen = {}
    from office import gates
    real = gates.run_reviewer

    def watched(con, run, *args, **kwargs):
        from office import integration
        seen["status"] = integration.status(con, run)["detail"]
        seen["resume_from"] = kwargs.get("resume_from")
        return real(con, run, *args, **kwargs)

    monkeypatch.setattr(gates, "run_reviewer", watched)
    _rebase(env)

    named = f"approved commit {approved} (gate {gate})"
    assert "difference review: round 1 review queued of 1 path(s), 1 line(s)" in seen["status"], seen
    assert seen["resume_from"] == _sql(env, "SELECT reviewer_dispatch_id FROM gates WHERE id=?", gate)[0][0], seen
    assert _gates(env) == {"L-T1": 1, "S-rebase": 1}
    brief = _review_brief(env)
    for part in ("DIFFERENCE REVIEW", named, "PATH calc.py", "APPROVED PATCH", "NEW PATCH", "DEFAULT BRANCH CHANGE",
                 "+# from main", "+def add(a, b):", "approved earlier and is unchanged: mul.py"):
        assert part in brief, (part, brief)
    assert "+def mul(a, b):" not in brief and "DIFF (base -> composed revision)" not in brief, brief
    summary = _sql(env, "SELECT summary FROM gates WHERE scope='S-rebase'")[0][0]
    assert summary.startswith("difference review building on " + named), summary
    verdicts = [r[0] for r in _sql(env, "SELECT summary FROM events WHERE kind='convergence.verdict'")]
    assert any(f"difference review building on {named}" in v for v in verdicts), verdicts
    assert f"difference review of calc.py (1 line(s)), building on {named}" in env.office("inspect", "convergence")[1]

    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code == 0, out
    for pr in gh(env)["prs"]:
        approval = [c for c in pr["comments"] if c.startswith("REVIEW: APPROVED head ")]
        assert len(approval) == 1, pr["comments"]
        assert "of only the difference" in approval[0] and f"building on {named}" in approval[0], approval[0]


@pytest.mark.parametrize("lines,difference", [(150, True), (151, False)])
def test_the_line_limit(env, monkeypatch, lines, difference):
    assert rebase_carry.MAX_DIFFERENCE_LINES == 150
    bare = _run(env, monkeypatch)
    _move_main(env, bare, {"calc.py": "".join(f"# main {i}\n" for i in range(lines)) + PADDING})
    _rebase(env)
    brief = _review_brief(env)
    assert ("DIFFERENCE REVIEW" in brief) is difference, brief[:2000]
    assert ("DIFF (base -> composed revision)" in brief) is not difference
    if not difference:
        stopped = [r[0] for r in _sql(env, "SELECT summary FROM events WHERE kind='convergence.carry_stopped'")]
        assert "the difference is 151 changed lines" in stopped[0], stopped


ANY_PATH = (("anything", lambda parts: "", "AMDT"),)  # a path class every changed file belongs to


@pytest.mark.parametrize("moved,difference", [(6, True), (7, False)])
def test_the_path_limit_and_a_path_class_in_the_difference(env, monkeypatch, moved, difference):
    assert rebase_carry.MAX_DIFFERENCE_PATHS == 8
    bare = _run(env, monkeypatch)
    monkeypatch.setattr(rebase_carry, "PATH_CLASSES", ANY_PATH)
    _move_main(env, bare, {f"m{i}.txt": "x\n" for i in range(moved)})  # plus the run's calc.py and mul.py
    _rebase(env)
    brief = _review_brief(env)
    assert ("DIFFERENCE REVIEW" in brief) is difference, brief[:2000]
    if difference:  # the run's own blobs are equal: the class is why, and both sides' paths are in the difference
        assert "both the run and the default branch changed a anything" in brief
        assert "PATH mul.py" in brief and "PATH m0.txt" in brief, brief


@pytest.mark.parametrize("change", [
    "UPDATE tasks SET contract_version=contract_version+1 WHERE id='T1'",
    "UPDATE tasks SET acceptance_version=acceptance_version+1 WHERE id='T2'",
    "UPDATE runs SET requirements_version=requirements_version+1",
])
def test_a_changed_contract_gets_the_full_review(env, monkeypatch, change):
    bare = _run(env, monkeypatch)
    _move_main(env, bare, {"calc.py": "# from main\n" + PADDING})
    _sql(env, change)
    _rebase(env)
    brief = _review_brief(env)
    assert "DIFFERENCE REVIEW" not in brief and "DIFF (base -> composed revision)" in brief, brief[:2000]


# ------------------------------------------------------------------ a conflicting move

CONFLICT = "def neg(a):\n    return -a\n"


def _repair(env, tid: str, resolved: str, name: str) -> str:
    """Rerun `tid`, then do what its brief says: merge the named commit, resolve, commit and submit."""
    code, out = env.office("rerun", tid, "--fresh", env={"OFFICE_WORKER_LAUNCHER": "external"})
    assert code == 0, out
    did, worktree = _sql(env, "SELECT d.id, d.worktree FROM dispatches d JOIN tasks t ON t.current_dispatch_id=d.id "
                              "WHERE t.id=?", tid)[0]
    brief = next(env.state.rglob(f"{did}/brief.md")).read_text()
    repair = _landing(env)["rebase"]["repair"]
    assert repair["task"] == tid
    moved_to = _landing(env)["rebase"]["onto"]
    assert f"The default branch moved to {moved_to}, and your task conflicts with it on {name}." in brief, brief
    assert f"Run `git merge {repair['merge']}`" in brief, brief
    wt = Path(worktree)
    merge = subprocess.run(["git", "-C", str(wt), "merge", "--no-edit", repair["merge"]], capture_output=True)
    assert merge.returncode != 0, "there is a conflict to resolve"
    (wt / name).write_text(resolved)
    _git(wt, "add", name)
    _git(wt, "commit", "-qm", "resolve")
    lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
    (wt / "OFFICE_SELF_REVIEW.md").write_text(f"COMMIT {_git(wt, 'rev-parse', 'HEAD')}\nROUND 1\n{lenses}")
    code, out = env.office("submit", cwd=wt, env={"OFFICE_DISPATCH_ID": did})
    assert code == 0, out
    return out


def test_a_conflict_reopens_the_first_task_and_its_repair_is_reviewed_once(env, monkeypatch):
    bare = _run(env, monkeypatch, PLAN_THREE, ("T1", "T2", "T3"))
    assert _gates(env) == {"L-T1": 1}
    base = _move_main(env, bare, {"calc.py": PADDING + CONFLICT})
    out = _rebase(env)
    assert f"T1 conflicts with origin/main {base[:12]} on calc.py" in out and "office rerun T1" in out, out
    assert _tasks(env) == {"T1": "changes_required", "T2": "accepted", "T3": "accepted"}
    assert _landing(env)["rebase"]["onto"] == base
    code, data = env.ojson("status")
    assert data["next"].startswith(f"T1 rebase conflict: T1 conflicts with base {base[:12]} on calc.py: office rerun T1"), data

    _repair(env, "T1", PADDING + GOOD_ADD + "\n\n" + CONFLICT, "calc.py")

    assert _tasks(env) == dict.fromkeys(("T1", "T2", "T3"), "accepted"), env.office("status")[1]
    assert _gates(env) == {"L-T1": 1, "S-rebase": 1}  # the restacked dependents got no lane review
    assert _landing(env)["convergence"]["S-rebase"]["status"] == "approved"
    brief = _review_brief(env)
    assert "DIFFERENCE REVIEW" in brief and "PATH calc.py" in brief and "mul.py, sub.py" in brief, brief
    assert _landing(env)["integration"]["status"] == "accepted", _landing(env)["integration"]


def test_each_conflicting_task_is_reopened_in_turn(env, monkeypatch):
    bare = _run(env, monkeypatch, PLAN_TWO)
    base = _move_main(env, bare, {"calc.py": PADDING + CONFLICT, "mul.py": CONFLICT})
    _rebase(env)
    assert _tasks(env) == {"T1": "changes_required", "T2": "accepted"}
    _repair(env, "T1", PADDING + GOOD_ADD + "\n\n" + CONFLICT, "calc.py")
    assert _tasks(env) == {"T1": "accepted", "T2": "changes_required"}, env.office("status")[1]
    repair = _landing(env)["rebase"]["repair"]
    # T2 was stacked after T1, so it merges the base with T1's repaired work, not the bare base it cannot resolve.
    assert (repair["task"], repair["files"]) == ("T2", ["mul.py"]) and repair["merge"] != base, repair
    assert "S-rebase" not in _gates(env)
    _repair(env, "T2", GOOD_MUL + "\n\n" + CONFLICT, "mul.py")
    assert _tasks(env) == {"T1": "accepted", "T2": "accepted"}, env.office("status")[1]
    assert _gates(env) == {"L-T1": 1, "L-T2": 1, "S-rebase": 1}


def test_a_failure_while_recording_the_new_base_keeps_the_old_one(env, monkeypatch):
    bare = _run(env, monkeypatch)
    _move_main(env, bare, {"calc.py": PADDING + CONFLICT})
    real = rebase_carry.reopen_conflict

    def dies(con, run, found):
        real(con, run, found)
        raise state.Refused("stopped", "the process stopped here")

    with monkeypatch.context() as patched:
        patched.setattr(rebase_carry, "reopen_conflict", dies)
        code, out = env.office("land", "--rebase")
    assert code != 0 and "the process stopped here" in out, out
    assert "rebase" not in _landing(env) and _tasks(env) == {"T1": "accepted", "T2": "accepted"}
    _rebase(env)
    assert _tasks(env)["T1"] == "changes_required"


def test_the_automatic_rebase_reopens_the_conflicting_task_too(env, monkeypatch):
    bare = _run(env, monkeypatch)
    base = _move_main(env, bare, {"calc.py": PADDING + CONFLICT})
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    monkeypatch.chdir(env.repo)
    assert land.job_auto_rebase(con, run, {})["rebased"] is True
    con.close()
    assert _tasks(env)["T1"] == "changes_required" and _landing(env)["rebase"]["onto"] == base
    assert _landing(env)["integration"]["status"] != "blocked"


def test_an_unpinned_run_still_refuses_a_conflicting_rebase(env, monkeypatch):
    bare = _run(env, monkeypatch)
    gates_ = json.loads(_sql(env, "SELECT gates_json FROM runs")[0][0])
    del gates_["rebase_carry"]
    _sql(env, "UPDATE runs SET gates_json=?", json.dumps(gates_))
    base = _move_main(env, bare, {"calc.py": PADDING + CONFLICT})
    code, out = env.office("land", "--rebase")
    assert code == 4 and "rebase-conflict" in out, out
    assert f"T1 conflicts with origin/main {base[:12]} on calc.py" in out and "compose by hand" in out, out
    assert "rebase" not in _landing(env) and _tasks(env) == {"T1": "accepted", "T2": "accepted"}
