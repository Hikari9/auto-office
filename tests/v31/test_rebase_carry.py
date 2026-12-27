"""#1719: an approval carries over a moved default branch when the patch is identical and the checks pass."""
from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest

from office import config, contract, convergence, integration, state
from test_land import SQUASH_ONLY, _plan, _run
from test_task_prs import PLAN_STACKED, gh, remote_head

try:
    from office import rebase_carry
except ImportError:  # without the module each test that needs it fails, rather than the file failing to collect
    rebase_carry = None

APPROVE = {"reply": "VERDICT: APPROVED\nNEXT proceed"}


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


def _clone(env, bare: Path, branch: str = "main") -> Path:
    clone = env.tmp / f"move-{uuid.uuid4().hex[:6]}"
    subprocess.run(["git", "clone", "-q", "--branch", branch, str(bare), str(clone)], check=True)
    _git(clone, "config", "user.email", "t@t")
    _git(clone, "config", "user.name", "t")
    return clone


def _move_main(env, bare: Path, files: dict[str, str] | None = None, *, executable: str | None = None) -> str:
    clone = _clone(env, bare)
    for name, text in (files or {}).items():
        (clone / name).parent.mkdir(parents=True, exist_ok=True)
        (clone / name).write_text(text)
        _git(clone, "add", name)
    if executable:
        _git(clone, "update-index", "--chmod=+x", executable)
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


def _landing(env) -> dict:
    return json.loads(_sql(env, "SELECT landing_json FROM runs")[0][0])


def _s_rebase(env) -> dict:
    return _landing(env)["convergence"]["S-rebase"]


def _events(env, kind: str) -> list[str]:
    return [r[0] for r in _sql(env, "SELECT summary FROM events WHERE kind=? ORDER BY seq", kind)]


def _counts(env) -> tuple[int, int]:
    return _sql(env, "SELECT COUNT(*) FROM gates WHERE subject='lane'")[0][0], \
        _sql(env, "SELECT COUNT(*) FROM dispatches")[0][0]


def _rebase(env) -> str:
    code, out = env.office("land", "--rebase")
    assert code == 0 and "merges cleanly onto origin/main" in out, out
    return out


def _with_checks(plan: str, command: str) -> str:
    return plan.replace("blast_radius: repo\n", f"blast_radius: repo\nchecks: {command}\n")


# ------------------------------------------------------------------ the pin

def test_a_new_run_pins_the_carry_and_the_config_key_turns_it_off():
    risk = {"classification": "normal"}
    cfg = config.resolve(None)[0]
    assert config.resolve_gates("S", risk, cfg)["rebase_carry"] == contract.REBASE_CARRY
    off = {**cfg, "review": {**cfg["review"], "rebase_carry": False}}
    assert "rebase_carry" not in config.resolve_gates("S", risk, off)
    legacy = {**cfg, "review": {**cfg["review"], "contract": contract.LEGACY}}
    assert "rebase_carry" not in config.resolve_gates("S", risk, legacy)
    with pytest.raises(ValueError, match="review.rebase_carry"):
        config.resolve_gates("S", risk, {**cfg, "review": {**cfg["review"], "rebase_carry": "yes"}})


def test_an_unpinned_run_keeps_the_full_s_rebase_review_and_apply_routing_adds_no_pin(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    gates_ = json.loads(_sql(env, "SELECT gates_json FROM runs")[0][0])
    assert gates_.pop("rebase_carry") == contract.REBASE_CARRY
    _sql(env, "UPDATE runs SET gates_json=?", json.dumps(gates_))  # a run started before this release
    run_id = _sql(env, "SELECT id FROM runs")[0][0]
    env.office("config", "--apply-routing", "--run", run_id, "--quote", "use current routing", check=0)
    assert "rebase_carry" not in json.loads(_sql(env, "SELECT gates_json FROM runs")[0][0])
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    env.script(convergence_reviewer=[APPROVE])
    out = _rebase(env)
    assert "carries" not in out, out
    assert _sql(env, "SELECT COUNT(*) FROM gates WHERE scope='S-rebase' AND kind='convergence_review'")[0][0] == 1
    assert _s_rebase(env)["status"] == "approved" and not _s_rebase(env).get("carry")
    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code == 0, out
    assert not any("carries" in c for pr in gh(env)["prs"] for c in pr["comments"])


# ------------------------------------------------------------------ the carry

def test_an_identical_patch_carries_without_a_review_and_the_land_comment_says_so(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    lanes = _landing(env)["convergence"]
    old_base = _sql(env, "SELECT base_sha FROM runs")[0][0]
    before = _counts(env)
    new_base = _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    seen = {}
    real = rebase_carry.check_failure

    def watched(con, run, commit, commands):
        status = integration.status(con, run)
        seen["status"] = status["detail"]
        seen["inspect"] = "\n".join(convergence.inspect_lines(con, run))
        seen["record"] = (state.get_run(con, run["id"])["landing"]["convergence"]["S-rebase"]).get("carry")
        return real(con, run, commit, commands)

    monkeypatch.setattr(rebase_carry, "check_failure", watched)
    out = _rebase(env)
    assert "an identical patch carries the earlier approval" in out, out
    assert "S-rebase pending: carry waiting for checks" in seen["status"], seen
    assert "carry waiting for checks" in seen["inspect"] and seen["record"] is None, seen

    assert _counts(env) == before  # no review gate, reviewer dispatch or executor
    scope = _s_rebase(env)
    record = scope["carry"]
    assert scope["status"] == "approved" and scope["basis"] == "carried", scope
    assert (record["old_base"], record["new_base"]) == (old_base, new_base)
    assert record["commit"] == scope["commit"] and record["tree"] == scope["tree"]
    assert record["identity"] == rebase_carry.identity_of(rebase_carry.patch(env.repo, new_base, record["commit"]))
    # One lane: the approved commit and gate are its convergence review's.
    lane = next(iter(lanes.values()))
    assert [a["commit"] for a in record["approved"]] == [lane["commit"]]
    assert record["approved"][0]["gate"] == _sql(env, "SELECT id FROM gates WHERE kind='convergence_review'")[0][0]
    # No run-level checks in the plan: the member tasks' declared checks ran on the new tree.
    assert len(record["checks"]) == 2 and "calc.add(2, 3)" in record["checks"][0], record
    assert _landing(env)["integration"]["status"] == "accepted"
    assert "carried approval of" in env.office("inspect", "convergence")[1]

    code, out = env.office("land", "--merge", "--quote", "merge them")
    assert code == 0 and "matches the reviewed integration tree" in out, out
    for pr in gh(env)["prs"]:
        approval = [c for c in pr["comments"] if c.startswith("REVIEW: APPROVED head ")]
        assert len(approval) == 1 and approval[0].splitlines()[0] == "REVIEW: APPROVED head " + pr["merged_head"]
        for part in ("carries the earlier approval over an identical patch", f"approved commit {lane['commit']}",
                     f"new base {new_base}", f"patch identity {record['identity']}"):
            assert part in approval[0], approval[0]
        assert "independent review" not in approval[0], approval[0]


def test_a_second_move_compares_with_the_carried_composition(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _with_checks(PLAN_STACKED, "test -f calc.py"))
    first_base = _move_main(env, bare, {"NOTES.md": "one\n"})
    _rebase(env)
    first = _s_rebase(env)["carry"]
    assert first["checks"] == ["test -f calc.py"], first  # run-level checks win over task checks
    second_base = _move_main(env, bare, {"NOTES.md": "two\n"})
    _rebase(env)
    second = _s_rebase(env)["carry"]
    assert (second["old_base"], second["reference"]) == (first_base, first["commit"]), second
    assert second["new_base"] == second_base and second["approved"] == first["approved"], second
    _move_main(env, bare, executable="calc.py")  # a later move that changes the patch is reviewed, not passed over
    env.script(convergence_reviewer=[APPROVE])
    _rebase(env)
    assert not _s_rebase(env).get("carry")
    assert _sql(env, "SELECT COUNT(*) FROM gates WHERE scope='S-rebase'")[0][0] == 1


def test_a_changed_patch_gets_the_s_rebase_review(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _move_main(env, bare, executable="calc.py")  # merges cleanly, but the run's file now lands with another mode
    env.script(convergence_reviewer=[APPROVE])
    _rebase(env)
    assert not _s_rebase(env).get("carry") and _s_rebase(env)["status"] == "approved"
    assert any("the patch differs on calc.py" in s for s in _events(env, "convergence.carry_stopped"))
    assert _sql(env, "SELECT COUNT(*) FROM gates WHERE scope='S-rebase'")[0][0] == 1


def test_a_failing_check_stops_the_carry_even_when_the_new_base_fails_it_too(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _with_checks(PLAN_STACKED, "test ! -f BREAK"))
    _move_main(env, bare, {"BREAK": "main itself fails this check\n"})
    env.script(convergence_reviewer=[APPROVE])
    _rebase(env)
    assert not _s_rebase(env).get("carry")
    stopped = _events(env, "convergence.carry_stopped")
    assert stopped and "test ! -f BREAK` failed (exit 1" in stopped[0], stopped
    assert _sql(env, "SELECT COUNT(*) FROM gates WHERE scope='S-rebase'")[0][0] == 1  # today's review ran


def test_without_any_check_there_is_no_carry(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _sql(env, "UPDATE tasks SET checks_json='[]'")
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    env.script(convergence_reviewer=[APPROVE])
    _rebase(env)
    assert not _s_rebase(env).get("carry")
    assert any("no run-level or task checks" in s for s in _events(env, "convergence.carry_stopped"))


def test_a_default_branch_that_moves_while_checks_run_is_decided_again(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _move_main(env, bare, {"NOTES.md": "one\n"})
    real = rebase_carry.check_failure
    moves = []

    def moving(con, run, commit, commands):
        out = real(con, run, commit, commands)
        if not moves:
            moves.append(_move_main(env, bare, {"LATER.md": "two\n"}))
        return out

    monkeypatch.setattr(rebase_carry, "check_failure", moving)
    _rebase(env)
    discarded = _events(env, "convergence.carry_discarded")
    assert discarded and moves[0][:12] in discarded[0], discarded
    record = _s_rebase(env)["carry"]
    assert record["new_base"] == moves[0] == _landing(env)["rebase"]["onto"], record
    assert len(_events(env, "convergence.carry_approved")) == 1
    assert _sql(env, "SELECT COUNT(*) FROM gates WHERE scope='S-rebase'")[0][0] == 0


def test_an_accepted_revision_that_moves_while_checks_run_writes_no_record(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _move_main(env, bare, {"NOTES.md": "one\n"})

    def reopened(con, run, commit, commands):
        _sql(env, "UPDATE tasks SET status='changes_required' WHERE id='T2'")
        return None

    monkeypatch.setattr(rebase_carry, "check_failure", reopened)
    _rebase(env)
    assert not _s_rebase(env).get("carry") and _s_rebase(env)["status"] != "approved"
    assert not _events(env, "convergence.carry_approved")


def test_only_current_completed_independent_lane_approvals_can_carry(env, monkeypatch):
    _run(env, monkeypatch, PLAN_STACKED)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]

    def why() -> str | None:
        run = state.get_run(con, run_id)
        lanes = convergence.lanes(con, run)
        return rebase_carry._lane_approvals(con, run, {"lanes": [lane["id"] for lane in lanes]})[1]

    assert why() is None
    lane = next(iter(state.get_run(con, run_id)["landing"]["convergence"]))
    original = con.execute("SELECT landing_json FROM runs").fetchone()[0]
    for change in ({"status": "waived"}, {"status": "reviewing"}, {"status": "not_required"}, {"key": "stale"},
                   {"approved": {}}):
        landing = json.loads(original)
        landing["convergence"][lane].update(change)
        con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
        assert why() and lane in why(), change
    con.execute("UPDATE runs SET landing_json=?", (original,))
    for column, value in (("independence", contract.DEGRADED), ("verdict", "RECHECK"), ("status", "stale"),
                          ("review_status", contract.UNAVAILABLE)):
        old = con.execute(f"SELECT {column} FROM gates WHERE kind='convergence_review'").fetchone()[0]
        con.execute(f"UPDATE gates SET {column}=? WHERE kind='convergence_review'", (value,))
        assert why(), column
        con.execute(f"UPDATE gates SET {column}=? WHERE kind='convergence_review'", (old,))
    assert why() is None
    con.execute("UPDATE tasks SET contract_version=contract_version+1 WHERE id='T1'")
    assert why()
    con.execute("UPDATE tasks SET contract_version=contract_version-1 WHERE id='T1'")
    con.execute("UPDATE runs SET requirements_version=requirements_version+1")
    assert why()
    con.close()


# ------------------------------------------------------------------ the patch

def _entry(blob: str, status: str = "M", mode: str = "100644") -> tuple:
    return (status, "100644", "0" * 40, mode, blob)


def test_patch_is_compared_by_path_mode_and_blob(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "a b.txt").write_text("one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "a b.txt").write_text("two\n")
    _git(repo, "commit", "-qam", "content")
    content = rebase_carry.patch(repo, base, "HEAD")
    (repo / "a b.txt").write_text("three\n")
    _git(repo, "commit", "-qam", "another blob, same mode")
    other = rebase_carry.compare(content, rebase_carry.patch(repo, base, "HEAD"), content, {})
    assert other.identity is None and other.differing == ("a b.txt",), other
    _git(repo, "update-index", "--chmod=+x", "a b.txt")
    _git(repo, "commit", "-qm", "mode")
    both = rebase_carry.patch(repo, base, "HEAD")
    assert list(content) == list(both) == ["a b.txt"]
    assert (content["a b.txt"][3], both["a b.txt"][3]) == ("100644", "100755")
    found = rebase_carry.compare(content, both, both, {})
    assert found.identity is None and found.differing == ("a b.txt",)
    same = rebase_carry.compare(content, content, content, {})
    assert same.why is None and same.identity == rebase_carry.identity_of(content)


@pytest.mark.parametrize("run_path,move_path", [
    ("web/package.json", "pnpm-lock.yaml"),           # dependency manifest and lockfile
    ("requirements-dev.txt", "go.sum"),
    ("plugin-dist/a.py", "plugin-dist/deep/b.py"),    # one generated tree
    ("src/__generated__/a.ts", "src/__generated__/b.ts"),
    ("db/migrations/002_a.sql", "db/migrations/002_b.sql"),  # one migrations directory
    ("alembic/versions/a.py", "alembic/versions/b.py"),
    ("prisma/migrations/1_a/migration.sql", "prisma/migrations/2_b/migration.sql"),
])
def test_a_path_class_both_sides_touch_makes_the_patch_different(run_path, move_path):
    change = {run_path: _entry("a" * 40)}
    found = rebase_carry.compare(change, dict(change), change, {move_path: _entry("b" * 40)})
    assert found.identity is None and run_path in found.differing and move_path in found.differing, found
    assert "both the run and the default branch changed" in found.why


@pytest.mark.parametrize("run_path,move_entry", [
    ("src/a.py", ("package.json", "M")),                      # only one side has a manifest
    ("a/dist/x.js", ("b/dist/x.js", "M")),                    # two different generated trees
    ("one/migrations/a.py", ("two/migrations/b.py", "A")),    # two different migrations directories
    ("db/migrations/a.sql", ("db/migrations/b.sql", "D")),    # a deletion adds no migration
    ("build.py", ("tools/build.py", "M")),                    # a file called build is no tree
])
def test_unrelated_paths_keep_the_patch_identical(run_path, move_entry):
    change = {run_path: _entry("a" * 40)}
    path, status = move_entry
    found = rebase_carry.compare(change, dict(change), change, {path: _entry("b" * 40, status)})
    assert found.why is None and found.identity, found


def test_every_path_class_has_one_table_row():
    assert [name for name, _, _ in rebase_carry.PATH_CLASSES] == [
        "dependency manifest or lockfile", "generated tree", "migrations directory"]


# ------------------------------------------------------------------ update-branch

def _behind_once(env, bare: Path, monkeypatch, move, *, merge: int = 1, extra: str | None = None,
                 again=None) -> list:
    """GitHub refuses merge number `merge` as behind after `move`, and update-branch merges main into the PR branch.
    `extra` also commits that file to the PR branch; `again` moves main once more after the first update."""
    from office import land
    real, calls, merges = land._gh, [], []

    def fake(run, *args, timeout=120):
        if args[:2] == ("pr", "merge"):
            merges.append(args)
            if len(merges) == merge:
                move()
                calls.append("behind")
                return subprocess.CompletedProcess(args, 1, "", "Head branch is not up to date with the base branch")
        if args[:2] == ("pr", "update-branch"):
            pr = next(p for p in gh(env)["prs"] if str(p["number"]) == args[2])
            clone = _clone(env, bare, pr["head"])
            _git(clone, "merge", "-q", "--no-edit", "origin/main")
            if extra:
                (clone / extra).write_text("never reviewed\n")
                _git(clone, "add", extra)
                _git(clone, "commit", "-qm", "pushed after the review")
            _git(clone, "push", "-q", "origin", pr["head"])
            calls.append(remote_head(bare, pr["head"]))
            if again and len(calls) == 2:
                again()
            return subprocess.CompletedProcess(args, 0, "", "")
        return real(run, *args, timeout=timeout)

    monkeypatch.setattr(land, "_gh", fake)
    return calls


def _approvals(env, index: int = 0) -> list[str]:
    return [c for c in gh(env)["prs"][index]["comments"] if c.startswith("REVIEW: APPROVED head ")]


def test_update_branch_head_is_approved_only_after_the_same_patch_is_proven(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    moved = []
    calls = _behind_once(env, bare, monkeypatch,
                         lambda: moved.append(_move_main(env, bare, {"NOTES.md": "unrelated\n"})))
    code, out = env.office("land")
    assert code == 0 and "T1 #1 merged" in out and "T2 #2 merged" in out, out
    new_head = calls[1]
    approval = _approvals(env)[-1]
    assert approval.splitlines()[0] == f"REVIEW: APPROVED head {new_head}", approval
    assert "carries the earlier approval over an identical patch" in approval, approval
    assert f"new base {moved[0]}" in approval and "patch identity " in approval, approval


@pytest.mark.parametrize("plan,move,why", [
    (_plan("merge"), {"executable": "calc.py"}, "the patch differs on calc.py"),
    (_with_checks(_plan("merge"), "test ! -f BREAK"), {"files": {"BREAK": "x\n"}}, "test ! -f BREAK` failed"),
])
def test_an_unproven_update_branch_head_merges_nothing(env, monkeypatch, plan, move, why):
    bare, _, _ = _run(env, monkeypatch, plan)
    calls = _behind_once(env, bare, monkeypatch, lambda: _move_main(env, bare, **move))
    for _ in range(2):  # the next land proves the updated head again: it never gets an unproven approval
        code, out = env.office("land")
        assert code == 4 and "approval-not-carried" in out and why in out and "office land --rebase" in out, out
    assert [p["state"] for p in gh(env)["prs"]] == ["open", "open"]
    assert not any(c.startswith(f"REVIEW: APPROVED head {calls[1]}") for c in _approvals(env))


def test_a_stacked_pr_behind_after_its_parent_merged_is_proven(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"), repo=SQUASH_ONLY)  # the child is restacked
    calls = _behind_once(env, bare, monkeypatch, lambda: _move_main(env, bare, {"NOTES.md": "one\n"}), merge=2)
    code, out = env.office("land")
    assert code == 0 and "T1 #1 merged" in out and "T2 #2 merged" in out, out
    assert '"restacked"' in _sql(env, "SELECT pr_json FROM tasks WHERE id='T2'")[0][0]
    approval = _approvals(env, 1)[-1]
    assert approval.splitlines()[0] == f"REVIEW: APPROVED head {calls[1]}", approval
    assert "carries the earlier approval over an identical patch" in approval, approval


def test_an_unpinned_run_updates_a_behind_branch_as_before(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    gates_ = json.loads(_sql(env, "SELECT gates_json FROM runs")[0][0])
    assert gates_.pop("rebase_carry") == contract.REBASE_CARRY
    _sql(env, "UPDATE runs SET gates_json=?", json.dumps(gates_))
    _behind_once(env, bare, monkeypatch, lambda: _move_main(env, bare, executable="calc.py"))
    code, out = env.office("land")
    assert code == 0 and "T1 #1 merged" in out and "T2 #2 merged" in out, out
    assert not any("carries" in c for pr in gh(env)["prs"] for c in pr["comments"])
    assert not any("update_branch" in (r[0] or "") for r in _sql(env, "SELECT pr_json FROM tasks"))


@pytest.mark.parametrize("change", [
    "UPDATE tasks SET checks_json='[\"true\"]' WHERE id='T1'",
    "UPDATE gates SET verdict='RECHECK' WHERE kind='convergence_review'",
])
def test_an_approval_or_check_that_changes_while_checks_run_discards_the_carry(env, monkeypatch, change):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _move_main(env, bare, {"NOTES.md": "one\n"})
    env.script(convergence_reviewer=[APPROVE])
    real = rebase_carry.check_failure
    seen = []

    def changing(con, run, commit, commands):
        out = real(con, run, commit, commands)
        if not seen:
            seen.append(commands)
            _sql(env, change)
        return out

    monkeypatch.setattr(rebase_carry, "check_failure", changing)
    _rebase(env)
    assert seen
    carried = _events(env, "convergence.carry_approved")
    if "checks_json" in change:  # decided again with the new checks
        assert len(carried) == 1 and "true" in _s_rebase(env)["carry"]["checks"], _s_rebase(env)
    else:
        assert not carried and not _s_rebase(env).get("carry")


def _push(env, bare: Path, branch: str, name: str, text: str | None) -> None:
    """Commit a file on a pushed branch, or delete it when `text` is None."""
    clone = _clone(env, bare, branch)
    if text is None:
        _git(clone, "rm", "-q", name)
    else:
        (clone / name).write_text(text)
        _git(clone, "add", name)
    _git(clone, "commit", "-qm", f"change {name}")
    _git(clone, "push", "-q", "origin", branch)


def _after_checks(monkeypatch, actions: list) -> None:
    """Run the next of `actions` once each carry check run has finished."""
    real = rebase_carry.check_failure

    def wrapped(con, run, commit, commands):
        out = real(con, run, commit, commands)
        if actions:
            actions.pop(0)()
        return out

    monkeypatch.setattr(rebase_carry, "check_failure", wrapped)


ANY_PATH = (("anything", lambda parts: "", "AMDT"),)  # a path class every changed file belongs to


def test_update_branch_approves_only_a_head_it_can_prove(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    calls = _behind_once(env, bare, monkeypatch, lambda: _move_main(env, bare, {"NOTES.md": "one\n"}))
    branch = gh(env)["prs"][0]["head"]
    build = convergence._check_production_build

    def refused(why: str, code_out=None) -> None:
        code, out = code_out or env.office("land")
        assert code == 4 and "approval-not-carried" in out and why in out, out
        assert [p["state"] for p in gh(env)["prs"]] == ["open", "open"]
        assert not any(c.startswith(f"REVIEW: APPROVED head {remote_head(bare, branch)}") for c in _approvals(env))

    with monkeypatch.context() as patched:  # both sides changed files of one path class
        patched.setattr(rebase_carry, "PATH_CLASSES", ANY_PATH)
        refused("both the run and the default branch changed a anything")
    monkeypatch.setattr(convergence, "_check_production_build",
                        lambda *a: {"status": "blocked", "detail": "composed Next.js build: exit 1"})
    refused("composed Next.js build: exit 1")
    monkeypatch.setattr(convergence, "_check_production_build", build)

    gone = bare.with_name(bare.name + ".gone")
    with monkeypatch.context() as patched:  # the fetch after the checks fails
        _after_checks(patched, [lambda: bare.rename(gone)])
        answer = env.office("land")
        gone.rename(bare)
    refused("could not fetch origin/main again after the checks", answer)

    _push(env, bare, branch, "evil.txt", "never reviewed\n")  # a commit nobody reviewed
    refused("its tree is not origin/main plus the accepted revision")
    _push(env, bare, branch, "evil.txt", None)

    moved: list[str] = []
    with monkeypatch.context() as patched:  # the default branch moves while the checks run
        _after_checks(patched, [lambda: moved.append(_move_main(env, bare, {"LATER.md": "two\n"}))])
        refused("origin/main moved again while the checks ran")

    code, out = env.office("land")  # the head lacks the new base: update-branch runs again, then it is proven
    assert code == 0 and "T2 #2 merged" in out, out
    assert len(calls) == 3, calls  # behind, the first update, the second update
    assert f"new base {moved[0]}" in _approvals(env)[-1]


def test_a_later_move_compares_with_an_approved_s_rebase_and_never_with_a_rejected_one(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, _plan("merge"))
    _move_main(env, bare, {"NOTES.md": "one\n"})
    env.script(convergence_reviewer=[APPROVE])
    with monkeypatch.context() as patched:  # a path class hit: reviewed, not carried
        patched.setattr(rebase_carry, "PATH_CLASSES", ANY_PATH)
        _rebase(env)
    assert not _s_rebase(env).get("carry")
    assert any("changed a anything" in s for s in _events(env, "convergence.carry_stopped"))
    reviewed = _s_rebase(env)["commit"]

    _move_main(env, bare, {"NOTES.md": "two\n"})  # the reviewed composition is the reference
    _rebase(env)
    record = _s_rebase(env)["carry"]
    assert record["reference"] == reviewed and [a["scope"] for a in record["approved"]] == ["S-rebase"], record
    assert _sql(env, "SELECT COUNT(*) FROM gates WHERE scope='S-rebase'")[0][0] == 1

    _sql(env, "UPDATE gates SET verdict='RECHECK' WHERE scope='S-rebase'")
    _move_main(env, bare, {"NOTES.md": "three\n"})
    env.script(convergence_reviewer=[APPROVE])
    _rebase(env)
    assert not _s_rebase(env).get("carry")
    assert any("review did not approve" in s for s in _events(env, "convergence.carry_stopped"))

    # A head on the base that review judged needs no lane approval.
    gate = _sql(env, "SELECT id FROM gates WHERE scope='S-rebase' AND verdict='APPROVED'")[0][0]
    landing = _landing(env)
    for scope, st in landing["convergence"].items():
        if scope != "S-rebase":
            st["approved"] = {}
    _sql(env, "UPDATE runs SET landing_json=?", json.dumps(landing))
    calls = _behind_once(env, bare, monkeypatch, lambda: None)
    code, out = env.office("land")
    assert code == 0 and "T2 #2 merged" in out, out
    approval = _approvals(env)[-1]
    assert approval.splitlines()[0] == f"REVIEW: APPROVED head {calls[1]}" and f"gate {gate}" in approval, approval


def test_a_carry_holds_only_for_the_approvals_and_the_patch_it_compared(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _move_main(env, bare, {"NOTES.md": "one\n"})
    actions = [lambda: _sql(env, "UPDATE tasks SET checks_json=? WHERE id='T1'", json.dumps(["true"]))]
    _after_checks(monkeypatch, actions)
    _rebase(env)  # a check changed while the checks ran: decided again, with the new one
    assert len(_events(env, "convergence.carry_approved")) == 1
    record = _s_rebase(env)["carry"]
    assert "true" in record["checks"], record

    scratch = env.tmp / "blob-only"
    _git(env.repo, "worktree", "add", "-q", "--detach", str(scratch), record["commit"])
    (scratch / "calc.py").write_text((scratch / "calc.py").read_text() + "# another blob, the same mode\n")
    _git(scratch, "commit", "-qam", "blob only")
    carried = rebase_carry.patch(env.repo, record["new_base"], record["commit"])
    edited = rebase_carry.patch(env.repo, record["new_base"], _git(scratch, "rev-parse", "HEAD"))
    assert rebase_carry.compare(carried, edited, carried, {}).differing == ("calc.py",)

    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    assert rebase_carry.carried_for(con, state.get_run(con, run_id), "T1")["gate"]
    original = con.execute("SELECT landing_json FROM runs").fetchone()[0]
    accepted = con.execute("SELECT accepted_revision_id FROM tasks WHERE id='T1'").fetchone()[0]
    con.execute("UPDATE tasks SET accepted_revision_id='R-repair' WHERE id='T1'")
    run = state.get_run(con, run_id)
    landing = json.loads(original)  # the APPROVED cleanup after a repair moves only the scope key
    landing["convergence"]["S-rebase"]["key"] = convergence._key(con, run, convergence.find_scope(con, run, "S-rebase"))
    con.execute("UPDATE runs SET landing_json=?", (json.dumps(landing),))
    assert rebase_carry.carried_for(con, state.get_run(con, run_id), "T1") is None
    con.execute("UPDATE runs SET landing_json=?", (original,))
    con.execute("UPDATE tasks SET accepted_revision_id=? WHERE id='T1'", (accepted,))
    con.commit()
    con.close()

    _move_main(env, bare, {"NOTES.md": "two\n"})  # discarded, then the automatic rebase reopens the conflicting task
    actions.append(lambda: _move_main(env, bare, {"calc.py": "def add(a, b):\n    return 0\n"}))
    _rebase(env)
    assert len(_events(env, "convergence.carry_approved")) == 1  # the second move's carry was discarded
    repair = _landing(env)["rebase"]["repair"]
    assert (repair["task"], repair["files"]) == ("T1", ["calc.py"]), repair
    assert _sql(env, "SELECT status FROM tasks WHERE id='T1'")[0][0] == "changes_required"


def test_land_rebase_writes_no_record_when_the_production_build_fails(env, monkeypatch):
    bare, _, _ = _run(env, monkeypatch, PLAN_STACKED)
    _move_main(env, bare, {"NOTES.md": "unrelated\n"})
    monkeypatch.setattr(convergence, "_check_production_build",
                        lambda *a: {"status": "blocked", "detail": "composed Next.js build: exit 1"})
    _rebase(env)
    assert not _s_rebase(env).get("carry") and _s_rebase(env)["status"] == "blocked"
