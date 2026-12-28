"""#1719: a patch that differs on the moved base gets one review of only the difference; a move that conflicts
reopens the first conflicting task for its executor."""
from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from office import convergence, integration, jobs, land, paths, routing, state
from conftest import GOOD_ADD, GOOD_MUL, PLAN_ONE, PLAN_TWO, start_inline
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


def _run(env, monkeypatch, plan: str = PLAN_STACKED, tasks=("T1", "T2"), together: bool = True,
         writes: list[dict] | None = None, batches: list[tuple] | None = None) -> Path:
    (env.repo / "calc.py").write_text(PADDING)
    _git(env.repo, "add", "calc.py")
    _git(env.repo, "commit", "-qm", "calc exists")
    bare = github(env, monkeypatch)
    env.trust()
    work = {"calc.py": PADDING + GOOD_ADD, "mul.py": GOOD_MUL, "sub.py": GOOD_SUB, "div.py": GOOD_DIV}
    env.script(executor=[{"write": w, "submit": True}
                         for w in writes or [{name: work[name]} for name in list(work)[:len(tasks)]]],
               convergence_reviewer=[APPROVE])
    start_inline(env, plan=plan, extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    # one dispatch stacks each task on the one before
    for batch in batches or ([tasks] if together else [(t,) for t in tasks]):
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


# ------------------------------------------------------------------ a removed task's work

def _plan(*tasks: tuple[str, str, str, str]) -> str:
    """A plan of (id, file, depends, function) tasks."""
    head = PLAN_TWO.split("### T1:")[0].replace("add and mul exist", "the functions exist")
    blocks = [f"### {tid}: Implement {fn}\nscope: {scope}\ndepends: {depends}\n"
              f"checks: python3 -c \"import {fn}\"\ntask_size: M\n"
              "task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal\n"
              f"accept:\n- {fn} exists\nvisual: none\n" for tid, scope, depends, fn in tasks]
    return head + "\n".join(blocks)


def _amend(env, plan: str) -> None:
    env.write_plan(plan)
    env.office("amend", "plan", "--contract", "--", "the plan changed", check=0)
    env.office("approve", "plan", "--quote", "approved", check=0)


def _reason(env, tid: str) -> str:
    return _sql(env, "SELECT pause_reason FROM tasks WHERE id=?", tid)[0][0] or ""


def _accepted(env, tid: str) -> str:
    return _sql(env, "SELECT r.commit_sha FROM tasks t JOIN revisions r ON r.id=t.accepted_revision_id "
                     "WHERE t.id=?", tid)[0][0]


def _has(env, commit: str, ancestor: str) -> bool:
    return subprocess.run(["git", "-C", str(env.repo), "merge-base", "--is-ancestor", ancestor, commit]).returncode == 0


def _submit(env, did: str, worktree: Path) -> None:
    lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
    (worktree / "OFFICE_SELF_REVIEW.md").write_text(f"COMMIT {_git(worktree, 'rev-parse', 'HEAD')}\nROUND 1\n{lenses}")
    env.office("submit", cwd=worktree, env={"OFFICE_DISPATCH_ID": did}, check=0)


def _composed(env, *lanes: str) -> list[str]:
    """The integration and `lanes` compositions of what is accepted now."""
    env.office("wait", "--timeout", "2")
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        now = integration.status(con, run)
    finally:
        con.close()
    landing = _landing(env)
    assert now["status"] == "accepted", (now, env.office("status")[1])
    return [landing["integration"]["commit"],
            *(landing["convergence"][lane]["commit"] for lane in lanes)]


def _show(env, commit: str, path: str) -> str:
    done = subprocess.run(["git", "-C", str(env.repo), "show", f"{commit}:{path}"], capture_output=True, text=True)
    return done.stdout


STACK_TWO = (("T1", "calc.py", "none", "calc"), ("T2", "mul.py", "T1", "mul"))


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "undeclared"])
def test_a_removed_task_is_taken_out_of_the_task_stacked_on_it(env, monkeypatch, declared):
    bare = _run(env, monkeypatch, _plan(*STACK_TWO))
    removed, old = _accepted(env, "T1"), _accepted(env, "T2")
    assert _has(env, old, removed)
    if not declared:  # T2 stays stacked, but no plan version says so any more
        _sql(env, "UPDATE tasks SET depends_json='[]' WHERE id='T2'")
    env.script(executor=[{"ack": "A1", "write": {"mul.py": GOOD_MUL}, "submit": True}], convergence_reviewer=[APPROVE])
    _amend(env, _plan(("T2", "mul.py", "none", "mul")))
    # A declared dependency makes the amendment relaunch T2 itself; without one only the commits tell that T2 holds it.
    if declared:
        did = _sql(env, "SELECT current_dispatch_id FROM tasks WHERE id='T2'")[0][0]
        brief = next(env.state.rglob(f"{did}/brief.md")).read_text()
        worktree = Path(_sql(env, "SELECT worktree FROM dispatches WHERE id=?", did)[0][0])
    else:
        assert _tasks(env) == {"T1": "cancelled", "T2": "changes_required"}, env.office("status")[1]
        assert "removed T1" in _reason(env, "T2") and _accepted(env, "T2") == old
        did, brief, worktree, _ = _rerun_brief(env, "T2")
    cleaned = _git(worktree, "log", "-1", "--format=%H", "--grep", "take the removed T1 work out of T2")
    assert "REMOVED WORK: the plan removed T1" in brief and "takes that work out" in brief, brief
    assert _git(worktree, "rev-list", "--parents", "-n", "1", cleaned).split()[1:] == [old]  # one ordinary commit
    assert (worktree / "calc.py").read_text() == PADDING and (worktree / "mul.py").read_text() == GOOD_MUL
    if not declared:
        _submit(env, did, worktree)

    assert _tasks(env) == {"T1": "cancelled", "T2": "accepted"}, env.office("status")[1]
    assert _has(env, _accepted(env, "T2"), cleaned)
    for commit in _composed(env, "L-T2"):
        assert _show(env, commit, "calc.py") == PADDING and _show(env, commit, "mul.py") == GOOD_MUL
        assert _has(env, commit, removed)  # in the history, its work is not, and T2 is not reopened again


def test_removing_the_middle_of_a_stack_leaves_the_tasks_that_do_not_hold_it_alone(env, monkeypatch):
    stack = (("T1", "calc.py", "none", "calc"), ("T2", "mul.py", "T1", "mul"), ("T3", "sub.py", "T2", "sub"),
             ("T4", "div.py", "none", "div"))
    _run(env, monkeypatch, _plan(*stack), ("T1", "T2", "T3", "T4"), together=False)
    removed, apart = _accepted(env, "T2"), {tid: _accepted(env, tid) for tid in ("T1", "T4")}
    assert _has(env, _accepted(env, "T3"), removed) and not _has(env, apart["T4"], removed)
    env.script(executor=[{"ack": "A1", "write": {"sub.py": GOOD_SUB}, "submit": True}], convergence_reviewer=[APPROVE])
    _amend(env, _plan(stack[0], ("T3", "sub.py", "T1", "sub"), stack[3]))
    assert _tasks(env) == {"T1": "accepted", "T2": "cancelled", "T3": "accepted", "T4": "accepted"}, env.office("status")[1]
    assert {tid: _accepted(env, tid) for tid in apart} == apart
    assert not _sql(env, "SELECT 1 FROM events WHERE kind='task.restack_needed' AND task_id IN ('T1', 'T4')")
    for commit in _composed(env):
        assert _show(env, commit, "mul.py") == "" and _show(env, commit, "sub.py") == GOOD_SUB
        assert _show(env, commit, "calc.py") == PADDING + GOOD_ADD and _show(env, commit, "div.py") == GOOD_DIV


SAME_FILE = (("T1", "calc.py", "none", "calc"), ("T2", "calc.py", "T1", "calc"))
OWN = "# the second task's own line\n"


def _stacked_on_one_file(env, monkeypatch, second: str) -> tuple[str, str]:
    """T1 and T2 both change calc.py, T2 on top of T1, then the plan removes T1 and no dependency says they stacked."""
    _run(env, monkeypatch, _plan(*SAME_FILE), writes=[{"calc.py": PADDING + GOOD_ADD}, {"calc.py": second}])
    removed, old = _accepted(env, "T1"), _accepted(env, "T2")
    _sql(env, "UPDATE tasks SET depends_json='[]' WHERE id='T2'")
    _amend(env, _plan(("T2", "calc.py", "none", "calc")))
    assert _tasks(env) == {"T1": "cancelled", "T2": "changes_required"}, env.office("status")[1]
    return removed, old


def test_taking_removed_work_out_keeps_the_tasks_own_lines_in_the_same_file(env, monkeypatch):
    _stacked_on_one_file(env, monkeypatch, OWN + PADDING + GOOD_ADD)
    did, _, worktree, _ = _rerun_brief(env, "T2")
    assert (worktree / "calc.py").read_text() == OWN + PADDING
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "accepted", env.office("status")[1]
    assert {_show(env, c, "calc.py") for c in _composed(env, "L-T2")} == {OWN + PADDING}


def test_removed_work_office_cannot_take_out_goes_to_the_executor(env, monkeypatch):
    changed = PADDING + GOOD_ADD.replace("a + b", "b + a")
    removed, old = _stacked_on_one_file(env, monkeypatch, changed)
    did, brief, worktree, _ = _rerun_brief(env, "T2")
    assert f"the plan removed T1 (commit {removed})" in brief and "still holds that work in calc.py" in brief, brief
    assert "Take it out yourself" in brief, brief
    assert _git(worktree, "rev-parse", "HEAD") == old and (worktree / "calc.py").read_text() == changed

    # A new commit that leaves the file as it was still holds the work, so it is not accepted.
    _git(worktree, "commit", "-qm", "nothing", "--allow-empty")
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "changes_required" and _accepted(env, "T2") == old, env.office("status")[1]

    (worktree / "calc.py").write_text(PADDING + OWN)
    _git(worktree, "commit", "-qam", "take it out")
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "accepted", env.office("status")[1]
    assert {_show(env, c, "calc.py") for c in _composed(env, "L-T2")} == {PADDING + OWN}
    integrated = _composed(env)[0]
    assert "def add" not in _show(env, integrated, "calc.py")

    def cleanups() -> int:
        return _sql(env, "SELECT COUNT(*) FROM events WHERE kind='convergence.cleanup' AND summary LIKE ?", "L-T2:%")[0][0]

    # A later fix round does not report what the executor already took out.
    _sql(env, "UPDATE tasks SET status='changes_required', pause_reason='a fix' WHERE id='T2'")
    env.office("revoke", "T2", check=0)
    did, brief, worktree, _ = _rerun_brief(env, "T2")
    assert "still holds that work" not in brief and (worktree / "calc.py").read_text() == PADDING + OWN, brief

    # The lane is approved, so from here it keeps its commit (APPROVED cleanup) and only the integration is rebuilt.
    seen = cleanups()
    (worktree / "calc.py").write_text(PADDING + OWN + "# repaired\n")
    _git(worktree, "commit", "-qam", "repair")
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "accepted", env.office("status")[1]
    assert cleanups() > seen
    repaired = _composed(env)[0]
    assert repaired != integrated
    assert _show(env, repaired, "calc.py") == PADDING + OWN + "# repaired\n"
    assert "def add" not in _show(env, repaired, "calc.py")

    # The executor took the work out itself, so lines it writes after that are its own, the original ones too.
    _sql(env, "UPDATE tasks SET status='changes_required', pause_reason='another fix' WHERE id='T2'")
    env.office("revoke", "T2", check=0)
    did, brief, worktree, _ = _rerun_brief(env, "T2")
    assert "still holds that work" not in brief, brief
    seen = cleanups()
    (worktree / "calc.py").write_text(OWN + PADDING + GOOD_ADD)
    _git(worktree, "commit", "-qam", "add is needed after all")
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "accepted", env.office("status")[1]
    assert cleanups() > seen
    assert _show(env, _composed(env)[0], "calc.py") == OWN + PADDING + GOOD_ADD


def _commit_on(env, parent: str, files: dict[str, str]) -> str:
    """A commit of `files` on `parent`, for the history a test of the git rules needs."""
    _git(env.repo, "checkout", "-q", "--detach", parent)
    for name, text in files.items():
        (env.repo / name).write_text(text)
        _git(env.repo, "add", name)
    _git(env.repo, "commit", "-qm", "change")
    return _git(env.repo, "rev-parse", "HEAD")


def _plain_run(env, start: str) -> dict:
    return {"id": "0" * 32, "repo_root": str(env.repo), "base_sha": start}


def _commit_raw(env, parent: str, files: dict[bytes, bytes]) -> str:
    """`_commit_on` from git objects alone, for names that not every filesystem can hold."""
    index = {**os.environ, "GIT_INDEX_FILE": str(env.tmp / f"raw-index-{uuid.uuid4().hex[:6]}")}

    def raw(*args: str, data: bytes = b"") -> bytes:
        return subprocess.run(["git", "-C", str(env.repo), *args], input=data, env=index, capture_output=True,
                              check=True).stdout.strip()

    raw("read-tree", parent)
    for name, text in files.items():
        blob = raw("hash-object", "-w", "--stdin", data=text)
        raw("update-index", "--add", "--index-info", data=b"100644 " + blob + b"\t" + name + b"\n")
    return raw("commit-tree", raw("write-tree").decode(), "-p", parent, "-m", "raw names").decode()


def test_removed_lines_left_while_editing_elsewhere_are_not_accepted(env, monkeypatch):
    _, old = _stacked_on_one_file(env, monkeypatch, PADDING + GOOD_ADD.replace("a + b", "b + a"))
    did, brief, worktree, _ = _rerun_brief(env, "T2")
    assert "Take it out yourself" in brief, brief
    # The removed lines exactly as T1 wrote them, and an edit of the executor's own in another place.
    (worktree / "calc.py").write_text(OWN + PADDING + GOOD_ADD)
    _git(worktree, "commit", "-qam", "edit another place")
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "changes_required" and _accepted(env, "T2") == old, env.office("status")[1]

    env.office("revoke", "T2", check=0)
    did, brief, worktree, _ = _rerun_brief(env, "T2")
    assert "takes that work out" in brief and (worktree / "calc.py").read_text() == OWN + PADDING, brief
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "accepted", env.office("status")[1]
    assert {_show(env, c, "calc.py") for c in _composed(env, "L-T2")} == {OWN + PADDING}


def test_the_same_change_made_beside_the_removed_work_is_not_taken_out(env):
    start = _commit_on(env, _git(env.repo, "rev-parse", "HEAD"), {"calc.py": PADDING})
    removed = _commit_on(env, start, {"calc.py": PADDING + GOOD_ADD})
    own = _commit_on(env, start, {"calc.py": PADDING + GOOD_ADD + "\n"})
    own = _commit_on(env, own, {"calc.py": PADDING + GOOD_ADD})  # the live task wrote the same lines itself
    _git(env.repo, "merge", "-q", "--no-edit", removed)
    head = _git(env.repo, "rev-parse", "HEAD")
    run = _plain_run(env, start)
    work = rebase_carry._removed_work(run, head, {removed: "T1"}, [], {})
    commit, why = rebase_carry._take_out(run, "T2", head, work, {removed: "T1"}, [], {})
    assert commit is None and why == "other commits also changed calc.py", (commit, why)


def test_a_newer_removed_commit_is_still_found_after_a_clean_up(env):
    start = _commit_on(env, _git(env.repo, "rev-parse", "HEAD"), {"calc.py": PADDING})
    first = _commit_on(env, start, {"calc.py": PADDING + GOOD_ADD})
    live = _commit_on(env, first, {"mul.py": GOOD_MUL})
    cleaned = _commit_on(env, live, {"calc.py": PADDING})  # takes the first commit's work out
    newer = _commit_on(env, first, {"div.py": GOOD_DIV})  # the removed task's later commit, on an uncleaned branch
    run, gone = _plain_run(env, start), {first: "T1", newer: "T1"}
    assert rebase_carry._removed_work(run, cleaned, gone, [], {})["paths"] == {}

    _git(env.repo, "checkout", "-q", "--detach", cleaned)
    _git(env.repo, "merge", "-q", "--no-edit", newer)
    merged = _git(env.repo, "rev-parse", "HEAD")
    assert _show(env, merged, "calc.py") == PADDING  # the merge does not bring the cleaned work back
    found = rebase_carry._removed_work(run, merged, gone, [], {})
    assert found["paths"] == {"div.py": "present"} and found["tips"] == [newer], found


def test_lines_the_executor_writes_again_after_a_clean_up_are_its_own(env, monkeypatch):
    _stacked_on_one_file(env, monkeypatch, OWN + PADDING + GOOD_ADD)
    did, _, worktree, _ = _rerun_brief(env, "T2")
    assert (worktree / "calc.py").read_text() == OWN + PADDING
    (worktree / "calc.py").write_text(OWN + PADDING + GOOD_ADD)  # the task needs the same lines
    _git(worktree, "commit", "-qam", "add is needed here")
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "accepted", env.office("status")[1]
    assert {_show(env, c, "calc.py") for c in _composed(env, "L-T2")} == {OWN + PADDING + GOOD_ADD}

    _sql(env, "UPDATE tasks SET status='changes_required', pause_reason='a fix' WHERE id='T2'")
    env.office("revoke", "T2", check=0)
    _, brief, worktree, _ = _rerun_brief(env, "T2")
    assert (worktree / "calc.py").read_text() == OWN + PADDING + GOOD_ADD and "REMOVED WORK" not in brief, brief


@pytest.mark.parametrize("reader", ["_gone", "_removed_work"])
def test_a_git_failure_keeps_the_checks_result_and_says_how_to_go_on(env, monkeypatch, reader):
    _run(env, monkeypatch, _plan(*STACK_TWO))
    _sql(env, "UPDATE tasks SET depends_json='[]' WHERE id='T2'")
    _amend(env, _plan(("T2", "mul.py", "none", "mul")))
    did, _, worktree, _ = _rerun_brief(env, "T2")

    def fails(*args, **kwargs):
        raise paths.GitError(("rev-list",), 128, "bad object")

    with monkeypatch.context() as patched:
        patched.setattr(rebase_carry, reader, fails)
        _submit(env, did, worktree)
        _sql(env, "UPDATE outbox SET not_before=NULL WHERE kind='converge' AND status='queued'")
        con = env.con()
        jobs.run_pending(con)  # the removal check's last attempt
        now = integration.status(con, state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0]))
        con.close()
        rev = _sql(env, "SELECT current_revision_id FROM tasks WHERE id='T2'")[0][0]
        checks = _sql(env, "SELECT status, verdict FROM gates WHERE kind='checks' AND revision_id=?", rev)
        assert [tuple(g) for g in checks] == [("done", "APPROVED")], checks
        assert _tasks(env)["T2"] == "submitted", _tasks(env)
        assert now["status"] == "blocked" and "removed-work check failed for T2" in now["detail"], now
        said = _sql(env, "SELECT summary FROM events WHERE kind='task.removal_unchecked'")[0][0]
        assert said.startswith("T2:") and "office resume" in said, said

        # The old failure says nothing about a revision that still waits for its checks.
        _sql(env, "UPDATE gates SET status='queued' WHERE kind='checks' AND revision_id=?", rev)
        con = env.con()
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        assert integration.status(con, run)["status"] == "waiting"
        con.close()
        _sql(env, "UPDATE gates SET status='done' WHERE kind='checks' AND revision_id=?", rev)

    env.office("resume", check=0)
    env.office("wait", "--timeout", "2")
    assert _tasks(env)["T2"] == "accepted", env.office("status")[1]


def _own_lines_after_the_executor_was_told(env, monkeypatch):
    start = _commit_on(env, _git(env.repo, "rev-parse", "HEAD"), {"calc.py": PADDING})
    removed = _commit_on(env, start, {"calc.py": PADDING + GOOD_ADD})
    own = _commit_on(env, start, {"calc.py": PADDING + GOOD_ADD + "\n"})
    own = _commit_on(env, own, {"calc.py": PADDING + GOOD_ADD})
    _git(env.repo, "merge", "-q", "--no-edit", removed)
    head = _git(env.repo, "rev-parse", "HEAD")
    run = _plain_run(env, start)
    work = rebase_carry._removed_work(run, head, {removed: "T1"}, [], {})
    assert work["paths"] == {"calc.py": "present"}, work
    # A commit beside the removed work wrote the same lines, and the file changed since the executor was told.
    assert not rebase_carry._still_held(run, head, work, {"head": start, "told": [removed]}, [])
    # The file is as the executor got it: held, unless a live commit has it in that form.
    untouched = {"head": removed, "told": [removed]}
    assert rebase_carry._still_held(run, head, work, untouched, [])
    assert not rebase_carry._still_held(run, head, work, untouched, [own])


def _a_note_covers_only_what_it_told(env, monkeypatch):
    start = _commit_on(env, _git(env.repo, "rev-parse", "HEAD"), {"calc.py": PADDING})
    first = _commit_on(env, start, {"calc.py": PADDING + GOOD_ADD})
    second = _commit_on(env, first, {"div.py": GOOD_DIV})  # another removed task, its first line already told about
    head = _commit_on(env, second, {"div.py": GOOD_DIV.replace("a / b", "a // b")})
    run = _plain_run(env, start)
    work = rebase_carry._removed_work(run, head, {second: "T3"}, [first], {})
    assert work["paths"] == {"div.py": "unknown"}, work
    assert rebase_carry._still_held(run, head, work, {"head": start, "told": [first]}, [first])
    assert not rebase_carry._still_held(run, head, work, {"head": start, "told": [second]}, [first])


def _tips_git_cannot_combine(env, monkeypatch):
    start = _commit_on(env, _git(env.repo, "rev-parse", "HEAD"), {"calc.py": PADDING})
    one = _commit_on(env, start, {"calc.py": PADDING + "x = 1\n"})
    two = _commit_on(env, start, {"calc.py": PADDING + "x = 2\n"})
    _git(env.repo, "checkout", "-q", "--detach", one)
    assert subprocess.run(["git", "-C", str(env.repo), "merge", "-q", two], capture_output=True).returncode != 0
    (env.repo / "calc.py").write_text(PADDING + "x = 1\nx = 2\n")
    _git(env.repo, "commit", "-qam", "resolve")
    head = _git(env.repo, "rev-parse", "HEAD")
    run, gone = _plain_run(env, start), {one: "T1", two: "T3"}
    assert rebase_carry._removed_work(run, head, gone, [], {})["paths"]
    cleaned = _commit_on(env, head, {"calc.py": PADDING})
    assert rebase_carry._removed_work(run, cleaned, gone, [], {})["paths"] == {}


def test_a_removed_file_whose_name_is_not_utf8_is_still_found(env):
    start = _commit_on(env, _git(env.repo, "rev-parse", "HEAD"), {"calc.py": PADDING})
    removed = _commit_raw(env, start, {b"\xff.txt": b"x = 1\n"})
    work = rebase_carry._removed_work(_plain_run(env, start), removed, {removed: "T1"}, [], {})
    assert work["paths"] == {"//\\xff.txt": "present"}, work


@pytest.mark.parametrize("side", ["both", "approved", "resolution", "default-branch"])
@pytest.mark.parametrize("name", [b"\\xff.txt", b"\xff.txt"], ids=["backslash", "not-utf8"])
def test_a_differing_name_that_is_not_utf8_gets_the_full_review(env, monkeypatch, name, side):
    one, two = {name: b"x = 1\n"}, {name: b"x = 2\n"}
    moved, own = {b"calc.py": b"# from main\n" + PADDING.encode()}, {b"mul.py": GOOD_MUL.encode()}
    # What holds the name: the approved commit, the default branch's move, and the resolution on the new base.
    run_side, main, resolved = {"both": (one, moved, two), "approved": (one, moved, {}),
                                "resolution": ({}, moved, two), "default-branch": (own, one, own)}[side]
    if side == "default-branch":  # only a path class puts the default branch's own path in the difference
        monkeypatch.setattr(rebase_carry, "PATH_CLASSES", ANY_PATH)
    start = _commit_on(env, _git(env.repo, "rev-parse", "HEAD"), {"calc.py": PADDING})
    approved = _commit_raw(env, start, run_side)
    base = _commit_raw(env, start, main)
    commit = _commit_raw(env, base, resolved)
    reference = {"commit": approved, "base": start, "approved": [{"commit": approved, "gate": "G1"}]}
    monkeypatch.setattr(rebase_carry, "_approved_composition", lambda *a: (reference, None))
    monkeypatch.setattr(state, "get_run", lambda *a: {"requirements_version": 1})
    run = {**_plain_run(env, start), "landing": {"rebase": {"onto": base}}}

    record, why = rebase_carry.difference(None, run, {"id": "S-rebase", "tasks": []},
                                          {"commit": commit, "tree": _git(env.repo, "rev-parse", f"{commit}^{{tree}}")})

    if name == b"\xff.txt":
        assert (record, why) == (None, "the difference includes a file whose name is not valid UTF-8")
    else:
        assert why is None and "\\xff.txt" in record["paths"], (record, why)
        assert "+x = " in rebase_carry.difference_text(run, record)


def _prove_head(env, monkeypatch, start: str, approved: str, base: str, commit: str) -> str:
    """The landing proof of one task whose PR head is `commit` on the moved `base`: the approved commit it names, else
    why it refused. The fetch and the git comparison are real; the database, the composition and the checks are
    stubbed."""
    bare = env.tmp / "proof-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(env.repo, "remote", "add", "origin", str(bare))
    _git(env.repo, "push", "-q", "origin", f"{base}:refs/heads/main", f"{commit}:refs/heads/office/t1")
    scope = {"id": "S-rebase", "tasks": ["T1"]}
    reference = {"approved": [{"commit": approved, "gate": "G1", "tasks": ["T1"]}]}
    for owner, name, answer in (
            (state, "get_dispatch", {"branch": "office/t1"}), (state, "get_task", {}), (state, "tasks", []),
            (integration, "accepted_set", [{"id": "T1", "accepted_revision_id": "R1"}]),
            (integration, "final_commit", approved),
            (convergence, "_compose", {"status": "composed", "commit": commit}),
            (convergence, "_check_production_build", {"status": "composed"}), (convergence, "find_scope", scope),
            (convergence, "lanes", []),
            (state, "get_run", {}),
            (rebase_carry, "_declared_checks", []), (rebase_carry, "_commands", ["true"]),
            (rebase_carry, "check_failure", None), (rebase_carry, "_reviewed", None),
            (rebase_carry, "_reference", (reference, None))):
        monkeypatch.setattr(owner, name, lambda *a, answer=answer, **k: answer)
    con = SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchone=lambda: (commit,)))
    try:
        return rebase_carry.prove_head(con, _plain_run(env, start), {"id": "T1", "current_dispatch_id": "D1"},
                                       commit, "main")["commit"]
    except state.Refused as exc:
        return str(exc)


@pytest.mark.parametrize("other", [b"\xff.txt", b"plain.txt"], ids=["same-escape", "valid-names"])
@pytest.mark.parametrize("place", ["decide", "difference", "landing"])
def test_a_name_that_is_not_utf8_never_hides_a_changed_file(env, monkeypatch, place, other):
    valid = b"\\xff.txt"  # how `patch` shows the raw name, so the two were one entry
    carries = other == b"plain.txt"
    start = _commit_on(env, _git(env.repo, "rev-parse", "HEAD"), {"calc.py": PADDING})
    approved = _commit_raw(env, start, {other: b"x = 1\n", valid: b"v = 1\n"})
    base = _commit_raw(env, start, {b"calc.py": b"# from main\n" + PADDING.encode()})
    # Beside the raw name only the valid one differs from what was approved; the control changes nothing.
    commit = _commit_raw(env, base, {other: b"x = 1\n", valid: b"v = 1\n" if carries else b"v = 2\n"})
    reason = "a compared change holds a file whose name is not valid UTF-8"
    reference = {"commit": approved, "base": start, "approved": [{"commit": approved, "gate": "G1", "tasks": ["T1"]}]}
    moved = {**_plain_run(env, start), "landing": {"rebase": {"onto": base}}}
    scope = {"id": "S-rebase", "tasks": []}
    composed = {"commit": commit, "tree": _git(env.repo, "rev-parse", f"{commit}^{{tree}}")}

    if place == "decide":
        monkeypatch.setattr(rebase_carry, "_reference", lambda *a: (reference, None))
        decision = rebase_carry.decide(None, moved, scope, composed)
        assert decision.why == (None if carries else reason), decision
    elif place == "difference":
        monkeypatch.setattr(rebase_carry, "_approved_composition", lambda *a: (reference, None))
        monkeypatch.setattr(state, "get_run", lambda *a: {"requirements_version": 1})
        found = rebase_carry.difference(None, moved, scope, composed)
        assert found == (None, None if carries else reason), found
    else:
        outcome = _prove_head(env, monkeypatch, start, approved, base, commit)
        assert (outcome == approved if carries else reason in outcome), outcome


@pytest.mark.parametrize("raw,valid,both", [
    (b"\xff.txt", b"\\xff.txt", False), (b"\xff.txt", b"\\xff.txt", True), (b"plain.txt", b"\\xff.txt", False),
    (b"\xfe\xff.txt", b"\\xfe\xff.txt", False),
], ids=["same-escape", "both-changed", "valid-names", "two-invalid"])
def test_removed_work_beside_a_name_spelled_like_an_escape_is_found(env, monkeypatch, raw, valid, both):
    # `valid` is spelled like how `raw` was shown, so the two read as one file; with "two-invalid" it is not UTF-8 either
    _run(env, monkeypatch, _plan(*STACK_TWO))
    # The accepted commits are rebuilt from git objects with the two names, ahead of T2's head so its branch can move.
    base = _commit_raw(env, _accepted(env, "T2"), {raw: b"r = 1\n", valid: b"v = 1\n"})
    removed = _commit_raw(env, base, {valid: b"v = 2\n", **({raw: b"r = 2\n"} if both else {})})
    live = _commit_raw(env, removed, {b"mul.py": GOOD_MUL.encode() + b"# own\n"})
    _sql(env, "UPDATE runs SET base_sha=?", base)
    for tid, parent, commit in (("T1", base, removed), ("T2", removed, live)):
        _sql(env, "UPDATE revisions SET base_commit=?, commit_sha=? WHERE task_id=?", parent, commit, tid)
    _sql(env, "UPDATE tasks SET depends_json='[]' WHERE id='T2'")
    env.script(convergence_reviewer=[APPROVE])
    _amend(env, _plan(("T2", "mul.py", "none", "mul")))

    assert "removed T1" in _reason(env, "T2"), env.office("status")[1]
    assert _tasks(env) == {"T1": "cancelled", "T2": "changes_required"}
    if not both:
        return
    # T2's worktree takes the rebuilt commit without writing the raw name, which macOS refuses.
    worktree = _sql(env, "SELECT d.worktree FROM dispatches d JOIN tasks t ON t.current_dispatch_id=d.id "
                         "WHERE t.id='T2'")[0][0]
    subprocess.run(["git", "-C", worktree, "sparse-checkout", "set", "--no-cone", "--stdin"],
                   input=b"/*\n!/" + raw + b"\n", capture_output=True, check=True)
    _git(Path(worktree), "reset", "-q", "--hard", live)
    _, _, worktree, _ = _rerun_brief(env, "T2")
    assert _git(worktree, "rev-parse", "HEAD^") == live
    assert _git(worktree, "diff-tree", "-r", "--name-only", base, "HEAD") == "mul.py"  # both names are as in the base


def _no_path_list_on_a_command_line(env, monkeypatch):
    head = _git(env.repo, "rev-parse", "HEAD")
    sizes, real = [], subprocess.run

    def spy(args, *rest, **kwargs):
        sizes.append(sum(len(str(a)) + 1 for a in args))
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(rebase_carry.subprocess, "run", spy)
    rebase_carry._entries(env.repo, head, [f"src/{n:05d}-{'x' * 40}.py" for n in range(2000)])
    assert sizes and max(sizes) < 32767, max(sizes)  # the Windows limit


def _a_failing_ancestry_check(env, monkeypatch):
    head = _git(env.repo, "rev-parse", "HEAD")
    with pytest.raises(paths.GitError):
        rebase_carry._removed_work(_plain_run(env, head), "1" * 40, {head: "T1"}, [], {})


@pytest.mark.parametrize("case", [_own_lines_after_the_executor_was_told, _a_note_covers_only_what_it_told,
                                  _tips_git_cannot_combine, _no_path_list_on_a_command_line, _a_failing_ancestry_check],
                         ids=["own-lines", "note", "uncombinable-tips", "long-path-list", "failing-ancestry"])
def test_the_rules_for_removed_work_hold_on_a_plain_history(env, monkeypatch, case):
    case(env, monkeypatch)


def _a_retried_rerun_keeps_the_base(env, monkeypatch):
    _run(env, monkeypatch, _plan(*STACK_TWO))
    removed = _accepted(env, "T1")
    _sql(env, "UPDATE tasks SET depends_json='[]' WHERE id='T2'")
    _amend(env, _plan(("T2", "mul.py", "none", "mul")))
    with monkeypatch.context() as patched:  # fails after the take-out commit, before there is a dispatch
        patched.setattr(routing, "filled_since", lambda *a, **k: "the route is full")
        code, out = env.office("rerun", "T2", "--fresh", env={"OFFICE_WORKER_LAUNCHER": "external"})
        assert code != 0 and "the route is full" in out, out
    _, brief, _, base = _rerun_brief(env, "T2")
    assert not _has(env, base, removed) and "REMOVED WORK" in brief, (base, brief)


def _a_running_executor_is_told(env, monkeypatch):
    _run(env, monkeypatch, _plan(*STACK_TWO))
    old = _accepted(env, "T2")
    _sql(env, "UPDATE tasks SET status='changes_required', pause_reason='a fix', depends_json='[]' WHERE id='T2'")
    did, _, worktree, _ = _rerun_brief(env, "T2")  # a live external session on T2
    assert _tasks(env)["T2"] == "running", _tasks(env)
    _amend(env, _plan(("T2", "mul.py", "none", "mul")))
    assert _tasks(env)["T2"] == "running", env.office("status")[1]  # its session keeps the task
    assert _sql(env, "SELECT 1 FROM outbox WHERE kind='notify_worker' AND dedup_key LIKE ?", "notify:removed:T2:%")
    said = " ".join(r[0] for r in _sql(env, "SELECT summary FROM events WHERE kind='task.restack_needed'"))
    assert "removed T1" in said, said

    (worktree / "mul.py").write_text(GOOD_MUL + "# more\n")
    _git(worktree, "commit", "-qam", "more, with the removed work still there")
    lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
    (worktree / "OFFICE_SELF_REVIEW.md").write_text(f"COMMIT {_git(worktree, 'rev-parse', 'HEAD')}\nROUND 1\n{lenses}")
    env.office("submit", cwd=worktree, env={"OFFICE_DISPATCH_ID": did})
    assert _tasks(env)["T2"] != "accepted" and _accepted(env, "T2") == old, env.office("status")[1]


@pytest.mark.parametrize("case", [_a_running_executor_is_told, _a_retried_rerun_keeps_the_base],
                         ids=["running-executor", "retried-rerun"])
def test_a_take_out_reaches_a_running_executor_and_a_retried_rerun(env, monkeypatch, case):
    case(env, monkeypatch)


def test_an_unpinned_run_keeps_a_removed_tasks_work_as_before(env, monkeypatch):
    _run(env, monkeypatch, _plan(*STACK_TWO))
    gates_ = json.loads(_sql(env, "SELECT gates_json FROM runs")[0][0])
    del gates_["rebase_carry"]
    _sql(env, "UPDATE runs SET gates_json=?", json.dumps(gates_))
    old = _accepted(env, "T2")
    _sql(env, "UPDATE tasks SET depends_json='[]' WHERE id='T2'")
    _amend(env, _plan(("T2", "mul.py", "none", "mul")))
    assert _tasks(env) == {"T1": "cancelled", "T2": "accepted"} and _accepted(env, "T2") == old
    assert "removed_work" not in _landing(env)
    assert _sql(env, "SELECT accepted_revision_id FROM tasks WHERE id='T1'")[0][0]


@pytest.mark.parametrize("conflicts", [False, True], ids=["put-back", "made-again"])
def test_a_removed_task_that_returns_does_not_lose_its_work(env, monkeypatch, conflicts):
    _run(env, monkeypatch, _plan(*STACK_TWO))
    removed = _accepted(env, "T1")
    _sql(env, "UPDATE tasks SET depends_json='[]' WHERE id='T2'")
    _amend(env, _plan(("T2", "mul.py", "none", "mul")))
    did, _, worktree, _ = _rerun_brief(env, "T2")
    cleaned = _git(worktree, "rev-parse", "HEAD")
    _submit(env, did, worktree)
    assert _tasks(env)["T2"] == "accepted", env.office("status")[1]
    if conflicts:  # T1's branch moved on in the same lines, so its old work cannot be applied by itself
        wt = Path(_sql(env, "SELECT d.worktree FROM dispatches d WHERE task_id='T1'")[0][0])
        (wt / "calc.py").write_text(PADDING + GOOD_ADD.replace("a + b", "b + a"))
        _git(wt, "commit", "-qam", "more")

    _amend(env, _plan(("T1", "calc.py", "none", "calc"), ("T2", "mul.py", "none", "mul")))
    did, brief, worktree, _ = _rerun_brief(env, "T1")
    if conflicts:
        assert f"make it again: first git merge {cleaned}" in brief, brief
        return
    assert "puts it back in your branch" in brief, brief
    assert (worktree / "calc.py").read_text() == PADDING + GOOD_ADD and _has(env, _git(worktree, "rev-parse", "HEAD"), cleaned)
    _submit(env, did, worktree)
    assert _tasks(env) == {"T1": "accepted", "T2": "accepted"}, env.office("status")[1]
    for commit in _composed(env):
        assert _show(env, commit, "calc.py") == PADDING + GOOD_ADD and _show(env, commit, "mul.py") == GOOD_MUL


def test_a_returned_task_never_takes_in_a_live_tasks_unaccepted_commit(env, monkeypatch):
    _run(env, monkeypatch, _plan(*STACK_TWO))
    _sql(env, "UPDATE tasks SET depends_json='[]' WHERE id='T2'")
    _amend(env, _plan(("T2", "mul.py", "none", "mul")))
    _, _, second, _ = _rerun_brief(env, "T2")
    unaccepted = _git(second, "rev-parse", "HEAD")  # takes T1's work out, and T2 has not submitted it
    assert _accepted(env, "T2") != unaccepted

    _amend(env, _plan(("T1", "calc.py", "none", "calc"), ("T2", "mul.py", "none", "mul")))
    code, out = env.office("rerun", "T1", "--fresh", env={"OFFICE_WORKER_LAUNCHER": "external"})
    first = Path(_sql(env, "SELECT worktree FROM dispatches WHERE task_id='T1'")[0][0])
    assert not _has(env, _git(first, "rev-parse", "HEAD"), unaccepted), out
    assert not any(_has(env, base, unaccepted)
                   for (base,) in _sql(env, "SELECT base_commit FROM dispatches WHERE task_id='T1'")), out
    assert code != 0 and "T2" in out and "not accepted" in out, out
    assert (first / "calc.py").read_text() == PADDING + GOOD_ADD


def test_a_conflict_commit_leaves_out_a_task_that_still_holds_removed_work(env, monkeypatch):
    plan = _plan(("T1", "calc.py, sub.py", "none", "calc"), ("T2", "calc.py, mul.py", "none", "mul"),
                 ("T3", "calc.py, div.py", "none", "div"), ("T4", "sub.py", "none", "sub"))
    main = "# main\n" + PADDING
    # T2 is built on T1 by one dispatch and already has main's new first line, so it combines cleanly with the moved
    # base while it still holds T1's function.
    # T3 does not build on T1. It changes a line of calc.py nobody else touches, which puts it in the same shared scope.
    writes = [{"calc.py": "# t1\n" + PADDING + GOOD_ADD}, {"calc.py": main + GOOD_ADD, "mul.py": GOOD_MUL},
              {"calc.py": PADDING.replace("# line 15\n", "# line 15, T3\n"), "div.py": GOOD_DIV}, {"sub.py": GOOD_SUB}]
    bare = _run(env, monkeypatch, plan, ("T1", "T2", "T3", "T4"), writes=writes,
                batches=[("T1", "T2"), ("T3",), ("T4",)])
    removed = _accepted(env, "T1")
    assert _has(env, _accepted(env, "T2"), removed) and not _has(env, _accepted(env, "T3"), removed)
    base = _move_main(env, bare, {"calc.py": main})
    _rebase(env)
    # T1's repair adds sub.py, so T4 conflicts with the earlier tasks and its conflict commit holds them.
    _repair(env, "T1", main + GOOD_ADD, "calc.py", also={"sub.py": CONFLICT})
    assert _landing(env)["rebase"]["repair"]["task"] == "T4", _landing(env)["rebase"]
    assert "S-T1+T2+T3+T4" in _landing(env)["convergence"], sorted(_landing(env)["convergence"])
    _sql(env, "UPDATE tasks SET status='cancelled' WHERE id='T1'")

    _, _, worktree, recorded = _rerun_brief(env, "T4")
    assert "def add" not in _show(env, recorded, "calc.py") and "def add" not in (worktree / "calc.py").read_text()
    assert not _has(env, recorded, removed) and _has(env, recorded, base)
    assert _show(env, recorded, "div.py") == GOOD_DIV  # a live task without removed work is still part of it


# ------------------------------------------------------------------ a task that merged the default branch itself (#1751)

def _merging_task(env, monkeypatch, theirs: dict[str, str], resolved: str, *, fake_ref: bool = False) -> tuple[str, str]:
    """T1 merges a commit that changes `theirs` and submits `resolved` as calc.py. The commit is the default branch's on
    the remote, or (`fake_ref`) only a local origin/main says so. Returns (that commit, the lane review's brief)."""
    (env.repo / "calc.py").write_text(PADDING)
    _git(env.repo, "add", "calc.py")
    _git(env.repo, "commit", "-qm", "calc exists")
    bare = github(env, monkeypatch)
    env.trust()
    env.script(convergence_reviewer=[APPROVE])
    start_inline(env, plan=PLAN_ONE.replace("scope: calc.py", "scope: calc.py, other.py"), extra=("--issue", "7"))
    env.office("approve", "plan", "--quote", "go end to end", check=0)
    env.office("dispatch", "T1", env={"OFFICE_WORKER_LAUNCHER": "external"}, check=0)
    did, worktree = _sql(env, "SELECT id, worktree FROM dispatches WHERE task_id='T1'")[0]
    wt = Path(worktree)
    (wt / "calc.py").write_text(PADDING + GOOD_ADD)
    _git(wt, "commit", "-qam", "work")
    before = remote_head(bare, "main")
    moved = _move_main(env, bare, theirs)
    _git(env.repo, "fetch", "-q", "origin", "main")
    if fake_ref:
        _git(bare, "update-ref", "refs/heads/main", before)
        _git(env.repo, "update-ref", "refs/remotes/origin/main", moved)
    subprocess.run(["git", "-C", str(wt), "merge", "--no-edit", moved], capture_output=True)
    (wt / "calc.py").write_text(resolved)
    _git(wt, "add", "calc.py")
    subprocess.run(["git", "-C", str(wt), "commit", "-qm", "merge main"], capture_output=True)
    lenses = "".join(f"LENS {n} reviewed\n" for n in ("security", "edge-cases", "platform", "test-strength"))
    (wt / "OFFICE_SELF_REVIEW.md").write_text(f"COMMIT {_git(wt, 'rev-parse', 'HEAD')}\nROUND 1\n{lenses}")
    env.office("submit", cwd=wt, env={"OFFICE_DISPATCH_ID": did}, check=0)
    assert _tasks(env) == {"T1": "accepted"}, env.office("status")[1]
    reviewer = _sql(env, "SELECT reviewer_dispatch_id FROM gates WHERE scope='L-T1' AND kind='convergence_review'")[0][0]
    return moved, next(env.state.rglob(f"{reviewer}/brief.md")).read_text()


def test_1751_files_a_merge_brought_are_not_shown_as_the_tasks_work(env, monkeypatch):
    moved, brief = _merging_task(env, monkeypatch, {"other.py": "OTHER = 1\n"}, PADDING + GOOD_ADD)
    head, _, diff = brief.partition("DIFF (merged default branch -> composed revision):")
    assert "+def add" in diff and "other.py" not in diff, diff
    assert f"merged default-branch commit {moved}" in head and "no ownership finding: other.py." in head, head


def test_1751_a_conflict_resolution_stays_in_the_diff(env, monkeypatch):
    theirs = PADDING + CONFLICT
    _, brief = _merging_task(env, monkeypatch, {"calc.py": theirs}, PADDING + GOOD_ADD + "# dropped neg\n")
    head, _, diff = brief.partition("DIFF (merged default branch -> composed revision):")
    assert "-def neg(a):" in diff and "+# dropped neg" in diff, diff
    assert "judge how they were combined: calc.py." in head, head


def test_1751_a_commit_only_a_local_ref_calls_the_default_branch_is_no_base(env, monkeypatch):
    _, brief = _merging_task(env, monkeypatch, {"other.py": "OTHER = 1\n"}, PADDING + GOOD_ADD, fake_ref=True)
    head, sep, diff = brief.partition("DIFF (base -> composed revision):")
    assert sep and "+OTHER = 1" in diff and "MERGED DEFAULT BRANCH" not in brief, brief[-3000:]


def test_1751_work_of_the_run_that_already_landed_is_still_shown(env, monkeypatch):
    """A squash of the task's own change on the default branch must not take that change out of the review."""
    same = PADDING + GOOD_ADD
    _, brief = _merging_task(env, monkeypatch, {"calc.py": same, "other.py": "OTHER = 1\n"}, same)
    head, _, diff = brief.partition("DIFF (merged default branch -> composed revision):")
    assert "+def add" in diff and "other.py" not in diff, brief[-3000:]
    assert "from the run's base: calc.py." in head, head


def test_1751_a_long_file_list_names_the_command_that_shows_all_of_it():
    from office import briefs
    merged = {"base": "b" * 40, "onto": "c" * 40, "came": [f"f{i}.py" for i in range(61)], "both": [], "own": []}
    text = "\n".join(briefs.merged_default_lines(merged))
    assert "f59.py and 1 more" in text and f"git diff --name-only --no-renames {'b' * 40} {'c' * 40}" in text
    assert "git diff" not in "\n".join(briefs.merged_default_lines({**merged, "came": ["f0.py"]}))
