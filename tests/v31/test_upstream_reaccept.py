"""An upstream task accepted again reopens the accepted tasks built on its old revision (#294).

A dependent is accepted only on a revision that contains its dependency's accepted revision. When the
dependency is accepted on a newer one, every accepted dependent that lacks it is reopened to
changes_required (its accepted evidence stays recorded) and `office rerun <T> --resume` restacks it.
Integration refuses a composition whose accepted revisions do not contain their dependencies, and
convergence never reviews a lane holding such a task. Both review contracts.
"""
from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest

from conftest import GOOD_ADD, GOOD_MUL, PLAN_TWO, approved_run, task_row, write_clean_ledger

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}
PASS = {"reply": "VERDICT: PASS"}
PLAN_STACK = PLAN_TWO.replace("scope: mul.py\ndepends: none", "scope: mul.py\ndepends: T1")
PLAN_CHAIN = PLAN_STACK + """
### T3: Implement sub
scope: sub.py
depends: T2
checks: python3 -c "import sub; assert sub.sub(3, 2) == 1"
accept:
- sub.sub(3, 2) == 1
visual: none
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
"""
GOOD_SUB = "def sub(a, b):\n    return a - b\n"
CONTRACTS = [pytest.param("convergence", id="convergence")]


def _run_id(env) -> str:
    return env.con().execute("SELECT id FROM runs").fetchone()[0]


def _base(env) -> str:
    return env.con().execute("SELECT base_sha FROM runs").fetchone()[0]


def _commit_on(env, base: str, files: dict, msg: str = "work") -> str:
    """A commit of `files` on top of `base`, made in a scratch worktree so no checkout moves."""
    scratch = env.tmp / f"scratch-{uuid.uuid4().hex[:6]}"
    env.git("worktree", "add", "-q", "--detach", str(scratch), base)
    try:
        for name, text in files.items():
            (scratch / name).write_text(text)
        env.git("add", "-A", cwd=scratch)
        env.git("commit", "-qm", msg, cwd=scratch)
        return env.git("rev-parse", "HEAD", cwd=scratch).strip()
    finally:
        env.git("worktree", "remove", "--force", str(scratch))


def _accepted_commit(env, tid: str) -> str:
    return env.con().execute("SELECT r.commit_sha FROM revisions r JOIN tasks t ON t.accepted_revision_id=r.id "
                             "WHERE t.id=?", (tid,)).fetchone()[0]


def _is_ancestor(env, ancestor: str, descendant: str, cwd=None) -> bool:
    return subprocess.run(["git", "-C", str(cwd or env.repo), "merge-base", "--is-ancestor", ancestor, descendant],
                          capture_output=True).returncode == 0


def _insert_revision(con, run: dict, task: dict, commit: str, tree: str, *, accepted: bool) -> str:
    rev_id = f"Rfab-{task['id']}-{commit[:7]}"
    seq = con.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] + 1
    con.execute("UPDATE revisions SET status='superseded' WHERE run_id=? AND task_id=? AND status='current'",
                (run["id"], task["id"]))
    con.execute("INSERT INTO revisions(id, run_id, task_id, seq, commit_sha, tree_sha, base_commit, dispatch_id, "
                "requirements_version, plan_version, applied_version, env_fingerprint, operation_id, status, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rev_id, run["id"], task["id"], seq, commit, tree, run["base_sha"], task.get("current_dispatch_id"),
                 run["requirements_version"], run["plan_version"], task["contract_version"], "fab", uuid.uuid4().hex,
                 "current", "2026-01-01T00:00:00+00:00"))
    con.execute("UPDATE tasks SET status=?, current_revision_id=?, accepted_revision_id=? WHERE run_id=? AND id=?",
                ("accepted" if accepted else "submitted", rev_id, rev_id if accepted else task.get("accepted_revision_id"),
                 run["id"], task["id"]))
    return rev_id


def accept_fab(env, tid: str, commit: str) -> str:
    """`tid` accepted on a revision at `commit`, with no acceptance evaluation (the state a run was left in)."""
    from office import state
    con = env.con()
    run = state.get_run(con, _run_id(env))
    rev_id = _insert_revision(con, run, state.get_task(con, run["id"], tid), commit,
                              env.git("rev-parse", f"{commit}^{{tree}}").strip(), accepted=True)
    con.commit()
    return rev_id


def reaccept(env, tid: str, commit: str) -> str:
    """`tid` submits a revision at `commit`, its gates pass and acceptance is evaluated: the production path."""
    from office import contract, db, gates, state
    con = env.con()
    run = state.get_run(con, _run_id(env))
    convergence = contract.is_convergence(run)
    with db.transaction(con):
        rev_id = _insert_revision(con, run, state.get_task(con, run["id"], tid), commit,
                                  env.git("rev-parse", f"{commit}^{{tree}}").strip(), accepted=False)
        for kind in ("checks",) if convergence else ("checks", "code_review"):
            con.execute("INSERT INTO gates(id, run_id, subject, task_id, revision_id, plan_version, kind, input_key, "
                        "status, verdict, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        ("G" + uuid.uuid4().hex[:8], run["id"], "task", tid, rev_id, run["plan_version"], kind,
                         f"fab:{rev_id}", "done", "APPROVED" if convergence and kind == "checks" else "PASS",
                         "2026-01-01T00:00:00+00:00"))
        assert gates.evaluate_acceptance(con, run, tid), "the fabricated revision is accepted"
    return rev_id


def _worker(env, tid):
    con = env.con()
    t = task_row(env, tid)
    d = dict(con.execute("SELECT * FROM dispatches WHERE id=?", (t["current_dispatch_id"],)).fetchone())
    return {"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"], "OFFICE_TASK_ID": tid,
            "OFFICE_ROLE": "executor", **EXTERNAL}, Path(d["worktree"])


def _restack_events(env, tid: str) -> list[str]:
    return [r[0] for r in env.con().execute("SELECT summary FROM events WHERE kind='task.restack_needed' AND task_id=? "
                                            "ORDER BY seq", (tid,))]


def _chain(env, **script):
    """T1 <- T2 <- T3, each accepted on a commit built on the one before (no worker ran)."""
    approved_run(env, plan=PLAN_CHAIN, executor=[{}], code_reviewer=[PASS], integration_reviewer=[PASS], **script)
    c1 = _commit_on(env, _base(env), {"calc.py": GOOD_ADD}, "t1")
    c2 = _commit_on(env, c1, {"mul.py": GOOD_MUL}, "t2")
    c3 = _commit_on(env, c2, {"sub.py": GOOD_SUB}, "t3")
    for tid, c in (("T1", c1), ("T2", c2), ("T3", c3)):
        accept_fab(env, tid, c)
    return c1, c2, c3


def test_1497_next_names_the_submitted_task_to_restack_while_its_dependent_waits(env, monkeypatch):
    from office import clean_restack, db, guide, state
    c1, c2, _ = _chain(env)
    monkeypatch.setattr(clean_restack, "queue", lambda *args: False)
    reaccept(env, "T1", _commit_on(env, c1, {"calc.py": GOOD_ADD + "# reviewed\n"}, "t1 again"))
    con = env.con()
    run = state.get_run(con, _run_id(env))
    again = _commit_on(env, c2, {"mul.py": GOOD_MUL + "# again\n"}, "t2 again, still on the old T1")
    with db.transaction(con):
        _insert_revision(con, run, state.get_task(con, run["id"], "T2"), again,
                         env.git("rev-parse", f"{again}^{{tree}}").strip(), accepted=False)
        con.execute("UPDATE tasks SET status='changes_required' WHERE id='T3'")
    assert [task_row(env, t)["status"] for t in ("T1", "T2", "T3")] == ["accepted", "submitted", "changes_required"]
    said = guide.next_action(con, run)
    assert said.startswith("T2 ") and "office rerun T2" in said, said
    assert guide._action_signature(con, run), "the orchestrator is woken for it"


@pytest.mark.parametrize("contract", CONTRACTS)
def test_a_reaccepted_upstream_reopens_the_accepted_dependent_and_the_rerun_restacks_it(env, contract, monkeypatch):
    approved_run(env, plan=PLAN_STACK, integration_reviewer=[PASS], code_reviewer=[PASS],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}],
                 executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}}, "submit": True}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)  # T2 is resumed later: the fake harness resumes claude only
    env.office("dispatch", "T2", "--as", "claude/claude-opus-5-5@medium", check=0)
    assert [task_row(env, t)["status"] for t in ("T1", "T2")] == ["accepted", "accepted"]
    t2_rev, t2_commit = task_row(env, "T2")["accepted_revision_id"], _accepted_commit(env, "T2")
    gates_before = env.con().execute("SELECT COUNT(*) FROM gates WHERE revision_id=?", (t2_rev,)).fetchone()[0]
    assert gates_before

    c1b = _commit_on(env, _accepted_commit(env, "T1"), {"calc.py": GOOD_ADD + "# reviewed\n"}, "t1 again")
    # Exercise the existing manual path after an unavailable auto-restack.
    from office import clean_restack
    with monkeypatch.context() as patched:
        patched.setattr(clean_restack, "queue", lambda *args: False)
        t1_new = reaccept(env, "T1", c1b)

    t2 = task_row(env, "T2")
    assert t2["status"] == "changes_required", t2
    assert t2["pause_reason"] == f"restack: T1 re-accepted on {t1_new}", t2
    assert t2["accepted_revision_id"] == t2_rev, "the accepted evidence stays recorded"
    assert env.con().execute("SELECT COUNT(*) FROM gates WHERE revision_id=?", (t2_rev,)).fetchone()[0] == gates_before
    assert task_row(env, "T1")["accepted_revision_id"] == t1_new
    assert len(_restack_events(env, "T2")) == 1 and f"T1 re-accepted on {t1_new}" in _restack_events(env, "T2")[0]
    code, out = env.office("status")
    assert "office rerun T2 --resume" in out.splitlines()[-1] and f"restack: T1 re-accepted on {t1_new}" in out.splitlines()[-1], out

    code, out = env.office("rerun", "T2", "--fresh", env=EXTERNAL)
    assert code == 0 and f"T2 restacked onto T1 {t1_new}" in out, out
    w2, wt2 = _worker(env, "T2")
    assert _is_ancestor(env, c1b, "HEAD", cwd=wt2), "T1's new revision is merged into the T2 worktree"
    assert _is_ancestor(env, t2_commit, "HEAD", cwd=wt2), "T2's own work stays"
    write_clean_ledger(wt2)
    code, out = env.office("submit", cwd=wt2, env=w2)
    assert code == 0, out
    t2 = task_row(env, "T2")
    assert t2["status"] == "accepted" and t2["accepted_revision_id"] != t2_rev, t2
    assert _is_ancestor(env, c1b, _accepted_commit(env, "T2"))
    from office import integration, state
    con = env.con()
    assert integration.status(con, state.get_run(con, _run_id(env)))["status"] == "accepted"


@pytest.mark.parametrize("contract", CONTRACTS)
def test_every_transitive_dependent_that_lacks_the_new_revision_is_reopened(env, contract):
    c1, c2, c3 = _chain(env)
    c1b = _commit_on(env, c1, {"calc.py": GOOD_ADD + "# reviewed\n"}, "t1 again")
    t1_new = reaccept(env, "T1", c1b)
    for tid in ("T2", "T3"):
        row = task_row(env, tid)
        assert row["status"] == "changes_required" and row["pause_reason"] == f"restack: T1 re-accepted on {t1_new}", row
        assert row["accepted_revision_id"], "its accepted revision stays recorded"
        assert len(_restack_events(env, tid)) == 1, tid
    assert task_row(env, "T1")["status"] == "accepted"


@pytest.mark.parametrize("contract", CONTRACTS)
def test_a_dependent_whose_accepted_revision_already_contains_the_new_one_stays_accepted(env, contract):
    approved_run(env, plan=PLAN_CHAIN, executor=[{}], code_reviewer=[PASS], integration_reviewer=[PASS])
    c1 = _commit_on(env, _base(env), {"calc.py": GOOD_ADD}, "t1")
    c1b = _commit_on(env, c1, {"calc.py": GOOD_ADD + "# reviewed\n"}, "t1 again")
    c2 = _commit_on(env, c1b, {"mul.py": GOOD_MUL}, "t2 built on t1's second revision")
    c3 = _commit_on(env, _base(env), {"sub.py": GOOD_SUB}, "t3 off the base")
    accept_fab(env, "T1", c1)
    accept_fab(env, "T2", c2)
    accept_fab(env, "T3", c3)
    reaccept(env, "T1", c1b)
    assert task_row(env, "T2")["status"] == "accepted", "T2 already contains c1b"
    assert task_row(env, "T3")["status"] == "changes_required", "T3 does not"
    assert _restack_events(env, "T2") == []


def _compose(env) -> dict:
    """Queue integration on the current accepted set and run it."""
    from office import db, integration, jobs, state
    con = env.con()
    run = state.get_run(con, _run_id(env))
    with db.transaction(con):
        integration.maybe_queue(con, run)
    jobs.kick(con, run["id"])
    return state.get_run(con, run["id"])["landing"]["integration"]


@pytest.mark.parametrize("contract", CONTRACTS)
def test_integration_refuses_a_stale_composition_naming_the_task_and_dependency(env, contract):
    approved_run(env, plan=PLAN_STACK, executor=[{}], code_reviewer=[PASS], integration_reviewer=[PASS])
    c1 = _commit_on(env, _base(env), {"calc.py": GOOD_ADD}, "t1")
    c2 = _commit_on(env, c1, {"mul.py": GOOD_MUL}, "t2")
    t1_old = accept_fab(env, "T1", c1)
    t2_rev = accept_fab(env, "T2", c2)
    # T1 is accepted again on a revision that edits the same file T2's base holds: a merge would conflict.
    c1b = _commit_on(env, _base(env), {"calc.py": GOOD_ADD + "# other\n"}, "t1 elsewhere")
    t1_new = accept_fab(env, "T1", c1b)
    assert t1_new != t1_old
    status = _compose(env)
    assert status["status"] == "stale", status
    assert f"T2 accepted on {t2_rev} does not contain T1 accepted on {t1_new}" in status["detail"], status
    assert "conflict" not in status["detail"]
    con = env.con()
    assert con.execute("SELECT COUNT(*) FROM events WHERE kind='integration.stale'").fetchone()[0] == 1
    assert not con.execute("SELECT 1 FROM events WHERE kind='integration.conflict'").fetchone()
    code, out = env.office("status")
    assert "INTEGRATION stale: T2 accepted on" in out, out


@pytest.mark.parametrize("contract", CONTRACTS)
def test_a_run_that_is_not_stale_composes_as_before(env, contract):
    approved_run(env, plan=PLAN_STACK, executor=[{}], code_reviewer=[PASS], integration_reviewer=[PASS])
    c1 = _commit_on(env, _base(env), {"calc.py": GOOD_ADD}, "t1")
    c2 = _commit_on(env, c1, {"mul.py": GOOD_MUL}, "t2")
    accept_fab(env, "T1", c1)
    accept_fab(env, "T2", c2)
    status = _compose(env)
    assert status["status"] == "accepted", status
    assert _is_ancestor(env, c2, status["commit"]) and _is_ancestor(env, c1, status["commit"])


def test_convergence_queues_no_lane_review_while_a_task_is_stale(env):
    from office import convergence, db, state
    approved_run(env, plan=PLAN_STACK, executor=[{}], code_reviewer=[PASS], integration_reviewer=[PASS])
    c1 = _commit_on(env, _base(env), {"calc.py": GOOD_ADD}, "t1")
    c2 = _commit_on(env, c1, {"mul.py": GOOD_MUL}, "t2")
    accept_fab(env, "T1", c1)
    accept_fab(env, "T2", c2)
    c1b = _commit_on(env, _base(env), {"calc.py": GOOD_ADD + "# other\n"}, "t1 elsewhere")
    accept_fab(env, "T1", c1b)  # T2 is accepted but built on c1: stale
    con = env.con()
    run = state.get_run(con, _run_id(env))
    with db.transaction(con):
        convergence.on_task_accepted(con, run, "T1")
    assert not con.execute("SELECT 1 FROM outbox WHERE kind='converge'").fetchone()
    # The restacked T2 is no longer stale: the lane is reviewed.
    c2b = _commit_on(env, c1b, {"mul.py": GOOD_MUL}, "t2 restacked")
    accept_fab(env, "T2", c2b)
    run = state.get_run(con, _run_id(env))
    with db.transaction(con):
        convergence.on_task_accepted(con, run, "T2")
    assert con.execute("SELECT 1 FROM outbox WHERE kind='converge'").fetchone()


@pytest.mark.parametrize("contract", CONTRACTS)
def test_status_surfaces_a_stale_dependency_of_an_accepted_task(env, contract):
    approved_run(env, plan=PLAN_STACK, executor=[{}], code_reviewer=[PASS], integration_reviewer=[PASS])
    c1 = _commit_on(env, _base(env), {"calc.py": GOOD_ADD}, "t1")
    c2 = _commit_on(env, c1, {"mul.py": GOOD_MUL}, "t2")
    accept_fab(env, "T1", c1)
    t2_rev = accept_fab(env, "T2", c2)
    c1b = _commit_on(env, _base(env), {"calc.py": GOOD_ADD + "# other\n"}, "t1 elsewhere")
    t1_new = accept_fab(env, "T1", c1b)
    code, data = env.ojson("status")
    assert "T2 built on T1" in data["next"] and f"T1 was accepted on {t1_new}" in data["next"], data["next"]
    assert task_row(env, "T2")["status"] == "accepted" and task_row(env, "T2")["accepted_revision_id"] == t2_rev, \
        "reading status never reopens it"


@pytest.mark.parametrize("case", ["clean", "same-tree", "conflict", "check-failure", "setup-failure", "inline-busy", "inline-stale"])
def test_clean_restack_uses_new_revision_checks_and_no_executor(env, case):
    import json

    from office import clean_restack, convergence, gates, jobs, paths, rerun, state

    if case == "setup-failure":
        cfg = env.repo / ".auto-office" / "config.yaml"
        cfg.parent.mkdir(exist_ok=True)
        cfg.write_text("worktree:\n  setup: 'test ! -f setup-fails'\n  applies_to: [check]\n")
    approved_run(env, plan=PLAN_STACK, integration_reviewer=[PASS], code_reviewer=[PASS],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}],
                 executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL}},
                            "submit": True}])
    for tid in ("T1", "T2"):
        env.office("dispatch", tid, "--as", "claude/claude-opus-5-5@medium", check=0)
        assert task_row(env, tid)["status"] == "accepted"
    con = env.con()
    run = state.get_run(con, _run_id(env))
    prior = task_row(env, "T2")
    old = prior["accepted_revision_id"]
    old_dispatch_count = con.execute("SELECT COUNT(*) FROM dispatches WHERE role='executor'").fetchone()[0]
    _, worker_checkout = _worker(env, "T2")
    checkout_head = env.git("rev-parse", "HEAD", cwd=worker_checkout).strip()
    lane = "L-T1"
    old_scope = convergence.scope_state(run, lane)
    assert old_scope["status"] == "approved"
    changes = {"calc.py": GOOD_ADD + "# reaccepted\n"}
    if case == "conflict":
        changes["mul.py"] = "# upstream added the same file\n"
    if case == "setup-failure":
        changes["setup-fails"] = "simulate configured setup failure after repair\n"
    if case == "check-failure":
        changes["sitecustomize.py"] = "# harmless upstream file\n"
        # Fail only against the changed dependency's contents.
        con.execute("UPDATE tasks SET checks_json=? WHERE run_id=? AND id='T2'",
                    (json.dumps(["test ! -f sitecustomize.py"]), run["id"]))
        con.commit()
    old_upstream = _accepted_commit(env, "T1")
    if case == "same-tree":
        newest = env.git("commit-tree", f"{old_upstream}^{{tree}}", "-p", old_upstream,
                         "-m", "tree-identical upstream repair").strip()
    else:
        newest = _commit_on(env, old_upstream, changes, "upstream repair")
    reaccept(env, "T1", newest)

    job = con.execute("SELECT payload_json FROM outbox WHERE kind='clean_restack'").fetchone()
    assert job
    if case == "inline-stale":
        env.office("rerun", "T2", "--fresh", check=0)
        result = con.execute("SELECT status,result_json FROM outbox WHERE kind='clean_restack'").fetchone()
        assert result["status"] == "done"
        assert json.loads(result["result_json"]) == {"skipped": "task, approvals, or dependency revision changed"}
        assert task_row(env, "T2")["status"] == "accepted"
        assert not con.execute("SELECT 1 FROM revisions WHERE refs_json IS NOT NULL").fetchone()
        return
    if case == "inline-busy":
        # Model inline jobs.kick from the path of an explicit manual rerun.
        # The per-task lock is already owned by this thread.
        with rerun._rerun_task_guard(run, "T2"):
            assert jobs.kick(con, run["id"]) > 0
        result = con.execute("SELECT status,result_json FROM outbox WHERE kind='clean_restack'").fetchone()
        assert result["status"] == "done"
        assert json.loads(result["result_json"]) == {"skipped": "manual rerun holds the task lock"}
        assert task_row(env, "T2")["status"] == "changes_required"
        assert task_row(env, "T2")["accepted_revision_id"] == old
        assert task_row(env, "T2")["current_revision_id"] == old
        assert env.git("rev-parse", "HEAD", cwd=worker_checkout).strip() == checkout_head
        assert con.execute("SELECT COUNT(*) FROM dispatches WHERE role='executor'").fetchone()[0] == old_dispatch_count
        env.office("rerun", "T2", "--fresh", check=0)  # manual recovery remains usable
        assert task_row(env, "T2")["status"] == "accepted"
        return
    result = clean_restack.job_restack(con, run, {"payload": json.loads(job[0])})
    assert env.git("rev-parse", "HEAD", cwd=worker_checkout).strip() == checkout_head
    if case == "conflict":
        assert result == {"skipped": "not a clean, exact-patch restack"}
        assert task_row(env, "T2")["status"] == "changes_required"
        assert task_row(env, "T2")["current_revision_id"] == old
    else:
        rid = result["revision"]
        assert _is_ancestor(env, newest, result["commit"])
        assert task_row(env, "T2")["accepted_revision_id"] == old
        assert task_row(env, "T2")["status"] == "submitted"
        gate_id = con.execute("SELECT id FROM gates WHERE revision_id=? AND kind='checks'", (rid,)).fetchone()[0]
        gate = gates.job_run_checks(con, run, {"payload": {"gate_id": gate_id}})
        if case in ("clean", "same-tree"):
            assert gate["verdict"] == "PASS"
            assert task_row(env, "T2")["accepted_revision_id"] == rid
            assert task_row(env, "T2")["status"] == "accepted"
            current = state.get_run(con, run["id"])
            assert convergence.scope_state(current, lane)["status"] == "pending", (
                "a previously APPROVED lane must recompose after a mechanical restack")
            compose = con.execute("SELECT id, payload_json FROM outbox WHERE kind='converge' AND status='queued' "
                                  "ORDER BY rowid DESC LIMIT 1").fetchone()
            outcome = convergence.job_converge(con, current, {"id": compose["id"],
                                                               "payload": json.loads(compose["payload_json"])})
            current = state.get_run(con, run["id"])
            if case == "same-tree":
                assert outcome["status"] == "carried"
                assert convergence.scope_state(current, lane)["tree"] == old_scope["tree"]
            else:
                assert outcome["status"] == "reviewing"
                assert convergence.scope_state(current, lane)["tree"] != old_scope["tree"]
                assert len(outcome["gates"]) == 1, "changed dependency bytes need fresh lane review"
        elif case == "setup-failure":
            assert gate["verdict"] == "UNAVAILABLE"
            assert task_row(env, "T2")["accepted_revision_id"] == old
            assert task_row(env, "T2")["status"] == "blocked"
            assert "worktree setup failed (exit 1)" in task_row(env, "T2")["pause_reason"]
            run_dir = paths.run_dir(run["id"])
            assert not (run_dir / "checkouts" / f"restack-check-{gate_id}").exists()
            assert not (run_dir / "evidence" / "T2" / rid / "check-1.log").exists()
            assert (run_dir / "setup" / f"restack-check-{gate_id}.log").is_file()
        else:
            assert gate["verdict"] == "CHANGES_REQUIRED"
            assert task_row(env, "T2")["accepted_revision_id"] == old
            assert task_row(env, "T2")["status"] == "changes_required"
    assert con.execute("SELECT COUNT(*) FROM dispatches WHERE role='executor'").fetchone()[0] == old_dispatch_count


def test_clean_restack_waits_for_direct_dependencies_then_walks_the_chain(env):
    import json

    from office import clean_restack, gates, state

    approved_run(env, plan=PLAN_CHAIN, integration_reviewer=[PASS],
                 convergence_reviewer=[{"reply": "VERDICT: APPROVED\nNEXT proceed"}],
                 executor=[{"write_by_task": {"T1": {"calc.py": GOOD_ADD}, "T2": {"mul.py": GOOD_MUL},
                                             "T3": {"sub.py": GOOD_SUB}}, "submit": True}])
    for tid in ("T1", "T2", "T3"):
        env.office("dispatch", tid, "--as", "claude/claude-opus-5-5@medium", check=0)
        assert task_row(env, tid)["status"] == "accepted"
    con = env.con()
    run = state.get_run(con, _run_id(env))
    latest = _commit_on(env, _accepted_commit(env, "T1"),
                        {"calc.py": GOOD_ADD + "# repaired\n"}, "upstream repair")
    reaccept(env, "T1", latest)

    def queued():
        return [json.loads(r[0]) for r in con.execute("SELECT payload_json FROM outbox "
                                                      "WHERE kind='clean_restack' ORDER BY rowid")]

    assert [p["task_id"] for p in queued()] == ["T2"], "T3 must not restack onto a stale T2"
    for index, tid in enumerate(("T2", "T3")):
        result = clean_restack.job_restack(con, run, {"payload": queued()[index]})
        gate_id = con.execute("SELECT id FROM gates WHERE revision_id=? AND kind='checks'",
                              (result["revision"],)).fetchone()[0]
        gates.job_run_checks(con, run, {"payload": {"gate_id": gate_id}})
        assert task_row(env, tid)["status"] == "accepted"
        assert _is_ancestor(env, latest, _accepted_commit(env, tid))
    assert con.execute("SELECT COUNT(*) FROM dispatches WHERE role='executor'").fetchone()[0] == 3
