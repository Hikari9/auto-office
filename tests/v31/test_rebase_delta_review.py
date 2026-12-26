"""#1719: a patch that differs on the moved base gets one review of only the difference; a move that conflicts
reopens the first conflicting task for its executor."""
from __future__ import annotations

import json
import re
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
GOOD_DIV = "def div(a, b):\n    return a / b\n"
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


def _run(env, monkeypatch, plan: str = PLAN_STACKED, tasks=("T1", "T2"), together: bool = True) -> Path:
    (env.repo / "calc.py").write_text(PADDING)
    _git(env.repo, "add", "calc.py")
    _git(env.repo, "commit", "-qm", "calc exists")
    bare = github(env, monkeypatch)
    env.trust()
    work = {"calc.py": PADDING + GOOD_ADD, "mul.py": GOOD_MUL, "sub.py": GOOD_SUB, "div.py": GOOD_DIV}
    env.script(executor=[{"write": {name: work[name]}, "submit": True}
                         for name in list(work)[:len(tasks)]],
               convergence_reviewer=[APPROVE])
    start_inline(env, plan=plan, extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    for batch in [tasks] if together else [(t,) for t in tasks]:  # one dispatch stacks each task on the one before
        env.office("dispatch", *batch, check=0)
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


def _difference(env) -> dict:
    return _landing(env)["convergence"]["S-rebase"]["difference"]


def _stopped(env) -> str:
    return " ".join(r[0] for r in _sql(env, "SELECT summary FROM events WHERE kind='convergence.carry_stopped'"))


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


def _repair(env, tid: str, resolved: str, name: str, also: dict[str, str] | None = None) -> str:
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
    for path, text in {name: resolved, **(also or {})}.items():
        (wt / path).write_text(text)
        _git(wt, "add", path)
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
    # main's two added lines, and the two blank lines the resolution put between them and the run's own.
    assert _difference(env)["lines"] == 4, _difference(env)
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
    repaired = _sql(env, "SELECT r.commit_sha FROM tasks t JOIN revisions r ON r.id=t.accepted_revision_id "
                         "WHERE t.id='T1'")[0][0]
    _git(env.repo, "merge-base", "--is-ancestor", repaired, repair["merge"])
    assert "S-rebase" not in _gates(env)
    _repair(env, "T2", GOOD_MUL + "\n\n" + CONFLICT, "mul.py")
    assert _tasks(env) == {"T1": "accepted", "T2": "accepted"}, env.office("status")[1]
    assert _gates(env) == {"L-T1": 1, "L-T2": 1, "S-rebase": 1}


def _rerun_brief(env, tid: str) -> tuple[str, str, Path, str]:
    """(dispatch id, brief, worktree, recorded base) of a fresh rerun of `tid` that no worker is launched for."""
    code, out = env.office("rerun", tid, "--fresh", env={"OFFICE_WORKER_LAUNCHER": "external"})
    assert code == 0, out
    did, worktree, base = _sql(env, "SELECT d.id, d.worktree, d.base_commit FROM dispatches d JOIN tasks t "
                                    "ON t.current_dispatch_id=d.id WHERE t.id=?", tid)[0]
    return did, next(env.state.rglob(f"{did}/brief.md")).read_text(), Path(worktree), base


def test_an_accepted_conflict_repair_is_not_applied_to_a_later_rerun(env, monkeypatch):
    bare = _run(env, monkeypatch, PLAN_TWO)  # T2 is stacked after T1, so its conflict commit holds T1's repair
    _move_main(env, bare, {"calc.py": PADDING + CONFLICT, "mul.py": CONFLICT})
    _rebase(env)
    _repair(env, "T1", PADDING + GOOD_ADD + "# first\n\n" + CONFLICT, "calc.py")
    findings = "".join(f"FINDING F-{n} | medium | blocking | {name}:1 | wrong on the new base | fix it | owner: T{n}\n"
                       for n, name in ((1, "calc.py"), (2, "mul.py")))
    env.script(convergence_reviewer=[{"reply": f"VERDICT: RECHECK\n{findings}NEXT fix it"}, APPROVE])
    merge = _landing(env)["rebase"]["repair"]["merge"]
    # A second rerun of the same unfinished repair still gets the conflict commit.
    did = _rerun_brief(env, "T2")[0]
    env.office("revoke", did, check=0)
    assert f"Run `git merge {merge}`" in _rerun_brief(env, "T2")[1]
    env.office("revoke", "T2", check=0)
    _repair(env, "T2", GOOD_MUL + "\n\n" + CONFLICT, "mul.py")
    assert _tasks(env) == {"T1": "changes_required", "T2": "changes_required"}, env.office("status")[1]
    # Accepted, with nothing else changed: the next rerun starts from the moved base, not the conflict commit.
    env.office("revoke", "T2", check=0)
    accepted_base = _rerun_brief(env, "T2")[3]
    env.office("revoke", "T2", check=0)

    # T2 now depends on T1 (as an amendment would record), and T1 gets a new accepted revision without "# first".
    _sql(env, "UPDATE tasks SET depends_json=? WHERE id='T2'", json.dumps(["T1"]))
    env.office("revoke", "T1", check=0)  # its external session from the repair is still counted as live
    did, _, worktree, _ = _rerun_brief(env, "T1")
    (worktree / "calc.py").write_text(PADDING + GOOD_ADD + "\n\n" + CONFLICT)
    _git(worktree, "commit", "-qam", "drop the first line")
    lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
    (worktree / "OFFICE_SELF_REVIEW.md").write_text(f"COMMIT {_git(worktree, 'rev-parse', 'HEAD')}\nROUND 1\n{lenses}")
    env.office("submit", cwd=worktree, env={"OFFICE_DISPATCH_ID": did}, check=0)
    assert _tasks(env)["T1"] == "accepted", env.office("status")[1]
    newer = _sql(env, "SELECT r.commit_sha FROM tasks t JOIN revisions r ON r.id=t.accepted_revision_id "
                      "WHERE t.id='T1'")[0][0]

    env.office("revoke", "T2", check=0)
    _, brief, worktree, base = _rerun_brief(env, "T2")
    assert base == newer, (base, newer, merge)  # not the old composition with the new dependency merged onto it
    assert "# first" not in _git(env.repo, "show", f"{base}:calc.py")
    assert "# first" not in (worktree / "calc.py").read_text() and f"git merge {merge}" not in brief, brief
    assert accepted_base == _landing(env)["rebase"]["onto"] != merge, (accepted_base, merge)


def test_a_conflict_repair_composed_from_a_replaced_revision_is_composed_again(env, monkeypatch):
    plan = PLAN_THREE.replace("depends: T1", "depends: none").replace("depends: T2", "depends: none")
    bare = _run(env, monkeypatch, plan, ("T1", "T2", "T3"))
    _move_main(env, bare, {"calc.py": PADDING + CONFLICT, "mul.py": CONFLICT})
    _rebase(env)
    _repair(env, "T1", PADDING + GOOD_ADD + "\n\n" + CONFLICT, "calc.py")
    merge = _landing(env)["rebase"]["repair"]["merge"]
    # T3 is accepted and stacked after T2: it is not part of the conflict commit, so that commit still stands.
    assert f"Run `git merge {merge}`" in _rerun_brief(env, "T2")[1]
    env.office("revoke", "T2", check=0)

    # T1 gets another accepted revision while T2's conflict is still open.
    rid, worktree = _sql(env, "SELECT t.accepted_revision_id, d.worktree FROM tasks t JOIN dispatches d "
                              "ON d.id=t.current_dispatch_id WHERE t.id='T1'")[0]
    wt = Path(worktree)
    (wt / "calc.py").write_text(PADDING + GOOD_ADD + "# newer\n\n" + CONFLICT)
    _git(wt, "commit", "-qam", "newer")
    newer = _git(wt, "rev-parse", "HEAD")
    row = dict(_sql(env, "SELECT * FROM revisions WHERE id=?", rid)[0])
    row.update(id="R-newer", commit_sha=newer, operation_id="newer")
    _sql(env, f"INSERT INTO revisions({', '.join(row)}) VALUES({', '.join('?' * len(row))})", *row.values())
    _sql(env, "UPDATE tasks SET accepted_revision_id='R-newer', current_revision_id='R-newer' WHERE id='T1'")

    _, brief, worktree, _ = _rerun_brief(env, "T2")
    assert f"git merge {merge}" not in brief and f"Run `git merge {newer}`" in brief, brief
    # T2 still resolves only its own file: T1's arrives at the new revision.
    subprocess.run(["git", "-C", str(worktree), "merge", "--no-edit", newer], capture_output=True)
    assert _git(worktree, "diff", "--name-only", "--diff-filter=U") == "mul.py"
    assert "# newer" in (worktree / "calc.py").read_text()


def test_a_conflict_repair_never_holds_the_work_of_a_cancelled_task(env, monkeypatch):
    fourth = """
### T4: Implement div
scope: div.py
depends: none
checks: python3 -c "import div; assert div.div(6, 3) == 2"
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
accept:
- div.div(6, 3) == 2
visual: none
"""
    plan = (PLAN_THREE + fourth).replace("depends: T1", "depends: none").replace("depends: T2", "depends: none")
    plan = plan.replace("scope: calc.py", "scope: calc.py, mul.py, sub.py")
    bare = _run(env, monkeypatch, plan, ("T1", "T2", "T3", "T4"), together=False)  # no branch holds another's work
    base = _move_main(env, bare, {"calc.py": PADDING + CONFLICT})
    _rebase(env)
    # T1's repair collides with T3 (sub.py) and shares mul.py with T2, so T3's conflict commit holds T1 and T2.
    _repair(env, "T1", PADDING + GOOD_ADD + "\n\n" + CONFLICT, "calc.py", also={"sub.py": CONFLICT, "mul.py": GOOD_MUL})
    merge = _landing(env)["rebase"]["repair"]["merge"]
    assert _landing(env)["rebase"]["repair"]["task"] == "T3"
    removed, kept = [r[0] for r in _sql(env, "SELECT r.commit_sha FROM tasks t JOIN revisions r ON "
                                             "r.id=t.accepted_revision_id WHERE t.id IN ('T1', 'T2') ORDER BY t.id")]

    # As plans.sync_tasks removes a task: only the status changes. T4 is not part of the conflict commit.
    _sql(env, "UPDATE tasks SET status='cancelled' WHERE id='T4'")
    assert f"Run `git merge {merge}`" in _rerun_brief(env, "T3")[1]
    env.office("revoke", "T3", check=0)

    _sql(env, "UPDATE tasks SET status='cancelled' WHERE id='T1'")  # T1 is, while T3's conflict is open
    _, brief, worktree, recorded = _rerun_brief(env, "T3")
    for named in re.findall(r"Run `git merge (\w+)`", brief):  # do what the brief says
        subprocess.run(["git", "-C", str(worktree), "merge", "--no-edit", named], capture_output=True)
    assert "return a + b" not in (worktree / "calc.py").read_text()
    assert "return a + b" not in _git(env.repo, "show", f"{recorded}:calc.py")
    assert subprocess.run(["git", "-C", str(env.repo), "merge-base", "--is-ancestor", removed, recorded]).returncode == 1
    for held in (base, kept):  # the move and the task that was not cancelled stay
        _git(env.repo, "merge-base", "--is-ancestor", held, recorded)
        _git(env.repo, "merge-base", "--is-ancestor", held, _git(worktree, "rev-parse", "HEAD"))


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


def test_a_rejected_difference_is_repaired_and_the_next_move_builds_on_it(env, monkeypatch):
    bare = _run(env, monkeypatch)
    first = _move_main(env, bare, {"calc.py": "# from main\n" + PADDING})
    fixed = "# from main\n" + PADDING + GOOD_ADD + "# fixed\n"
    finding = "FINDING F-1 | medium | blocking | calc.py:1 | breaks on the new base | fix it | owner: T1"
    env.script(convergence_reviewer=[{"reply": f"VERDICT: RECHECK\n{finding}\nNEXT fix it"}, APPROVE])
    _rebase(env)
    assert _tasks(env) == {"T1": "changes_required", "T2": "accepted"}, env.office("status")[1]
    code, data = env.ojson("status")
    assert "office rerun T1" in data["next"], data

    env.script(executor=[{"write": {"calc.py": fixed}, "submit": True}], convergence_reviewer=[APPROVE])
    code, out = env.office("rerun", "T1", "--fresh")
    assert code == 0, out
    assert _tasks(env) == {"T1": "accepted", "T2": "accepted"}, env.office("status")[1]
    assert _gates(env) == {"L-T1": 1, "S-rebase": 2}
    brief = _review_brief(env)
    assert "DIFFERENCE REVIEW" in brief and "+# fixed" in brief, brief
    assert _landing(env)["integration"]["status"] == "accepted", _landing(env)["integration"]

    # The next move builds on that approval, not on the lane's.
    approved = _landing(env)["convergence"]["S-rebase"]["approved"]["commit"]
    gate = _sql(env, "SELECT id FROM gates WHERE scope='S-rebase' ORDER BY created_at DESC")[0][0]
    _move_main(env, bare, {"calc.py": "# from main\n# again\n" + PADDING})
    _rebase(env)
    brief = _review_brief(env)
    assert _gates(env)["S-rebase"] == 3 and "DIFFERENCE REVIEW" in brief, brief
    assert f"approved commit {approved} (gate {gate})" in brief, brief
    assert f"DEFAULT BRANCH CHANGE (git diff {first[:12]} " in brief, brief


def test_only_a_later_independent_task_merges_the_bare_base(env, monkeypatch):
    bare = _run(env, monkeypatch, PLAN_TWO)
    base = _move_main(env, bare, {"mul.py": CONFLICT})
    _rebase(env)
    assert _tasks(env) == {"T1": "accepted", "T2": "changes_required"}
    assert _landing(env)["rebase"]["repair"] == {"task": "T2", "merge": base, "files": ["mul.py"]}


def test_a_waived_lane_with_two_conflicting_tasks_reopens_each(env, monkeypatch):
    plan = PLAN_TWO.replace("depends: none", "depends: none\nlane: core")
    bare = _run(env, monkeypatch, plan)
    landing = _landing(env)
    landing["convergence"]["L-core"]["status"] = "waived"  # no APPROVED cleanup: the lane is composed again
    _sql(env, "UPDATE runs SET landing_json=?", json.dumps(landing))
    _move_main(env, bare, {"calc.py": PADDING + CONFLICT, "mul.py": CONFLICT})
    _rebase(env)
    assert _tasks(env) == {"T1": "changes_required", "T2": "accepted"}
    _repair(env, "T1", PADDING + GOOD_ADD + "\n\n" + CONFLICT, "calc.py")
    assert _tasks(env) == {"T1": "accepted", "T2": "changes_required"}, env.office("status")[1]
    assert _landing(env)["rebase"]["repair"]["task"] == "T2"


def test_a_difference_too_large_to_show_whole_gets_the_full_review(env, monkeypatch):
    from office import gates
    bare = _run(env, monkeypatch)
    _move_main(env, bare, {"calc.py": "# from main\n" + PADDING})
    monkeypatch.setattr(gates, "MAX_DIFF_CHARS", 400)  # one changed line, but its patches do not fit
    _rebase(env)
    assert "DIFFERENCE REVIEW" not in _review_brief(env)
    assert "too large to show whole" in _stopped(env), _stopped(env)


def test_a_binary_path_in_the_difference_gets_the_full_review(env, monkeypatch):
    bare = _run(env, monkeypatch)
    monkeypatch.setattr(rebase_carry, "PATH_CLASSES", ANY_PATH)
    _move_main(env, bare, {"blob.bin": "\0\1\2"})
    _rebase(env)
    assert "DIFFERENCE REVIEW" not in _review_brief(env)
    assert "a file git cannot show as text" in _stopped(env), _stopped(env)


def test_a_running_executor_is_told_of_the_conflict_and_a_large_resolution_gets_the_full_review(env, monkeypatch):
    (env.repo / "calc.py").write_text(PADDING)
    _git(env.repo, "add", "calc.py")
    _git(env.repo, "commit", "-qm", "calc exists")
    bare = github(env, monkeypatch)
    env.trust()
    env.script(convergence_reviewer=[APPROVE])
    start_inline(env, extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    env.office("dispatch", "T1", env={"OFFICE_WORKER_LAUNCHER": "external"}, check=0)
    did, worktree, lease = _sql(env, "SELECT id, worktree, lease_id FROM dispatches WHERE task_id='T1'")[0]
    wt = Path(worktree)

    def submit(text: str) -> None:
        (wt / "calc.py").write_text(text)
        _git(wt, "commit", "-qam", "work")
        lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
        (wt / "OFFICE_SELF_REVIEW.md").write_text(f"COMMIT {_git(wt, 'rev-parse', 'HEAD')}\nROUND 1\n{lenses}")
        env.office("submit", cwd=wt, env={"OFFICE_DISPATCH_ID": did}, check=0)

    submit(PADDING + GOOD_ADD)
    assert _tasks(env) == {"T1": "accepted"}, env.office("status")[1]
    base = _move_main(env, bare, {"calc.py": PADDING + CONFLICT})
    _rebase(env)
    assert _tasks(env) == {"T1": "changes_required"}
    new_lease, dispatch_base = _sql(env, "SELECT lease_id, base_commit FROM dispatches WHERE id=?", did)[0]
    assert new_lease != lease and dispatch_base == base
    told = _sql(env, "SELECT payload_json FROM outbox WHERE kind='notify_worker' AND payload_json LIKE '%git merge%'")
    assert len(told) == 1 and f"git merge {base}" in told[0][0], told
    code, data = env.ojson("status")
    assert data["next"].startswith('office prompt T1 -- "merge the new base, resolve the conflict'), data

    subprocess.run(["git", "-C", str(wt), "merge", "--no-edit", base], capture_output=True)
    submit(PADDING + GOOD_ADD + CONFLICT + "".join(f"# resolved {i}\n" for i in range(200)))
    assert _tasks(env) == {"T1": "accepted"}, env.office("status")[1]
    assert _gates(env) == {"L-T1": 1, "S-rebase": 1}
    assert "DIFFERENCE REVIEW" not in _review_brief(env)
    assert "changed lines, past the 150" in _stopped(env), _stopped(env)
