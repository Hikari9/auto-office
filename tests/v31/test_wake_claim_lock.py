"""#1698: the root wake claim derives its action before it takes the runs.db write lock.

All local: no paid models or real sessions.
"""
from __future__ import annotations

import subprocess

import pytest

from conftest import approved_run
from office import db, discovery, guide, hermes_access, paths, root_wake, state

from test_root_wake_723 import events, setup_root
from test_wake_coalesce import block, sender


@pytest.fixture
def root(env, monkeypatch):
    approved_run(env)
    monkeypatch.setattr(root_wake, "_claim_misses", {}, raising=False)
    con, run = setup_root(env, monkeypatch)
    return con, run, sender(monkeypatch)


def during_derivation(monkeypatch, act, times=1):
    """Run `act` right after the claim has derived its action, on its first `times` derivations."""
    derive, left = root_wake._derive_action, [times]

    def derived(con, run, seqs):
        found = derive(con, run, seqs)
        if left[0]:
            left[0] -= 1
            act()
        return found
    monkeypatch.setattr(root_wake, "_derive_action", derived)


def states(con, run):
    return [e["state"] for e in events(con, run)]


def test_the_action_is_derived_with_no_transaction_open(root, monkeypatch):
    con, run, sent = root
    held = []
    for name in ("_derive_action", "_authoritative_action_signature"):
        real = getattr(root_wake, name)
        monkeypatch.setattr(root_wake, name, lambda *a, _real=real: held.append(db.in_write_transaction()) or _real(*a))
    block(con, run, "needs a decision")
    assert root_wake.poll(con, run) == "delivered" and len(sent) == 1
    assert len(held) >= 4 and set(held) == {None}  # the claim and the check before delivery, two calls each


def test_a_change_during_the_derivation_settles_nothing_and_the_wake_goes_out_once(root, monkeypatch):
    con, run, sent = root
    block(con, run, "first decision")
    during_derivation(monkeypatch, lambda: block(con, run, "second decision"))
    assert root_wake.poll(con, run) == "no-action" and not sent
    assert states(con, run) == ["pending"], "the raced tick wrote nothing"
    assert root_wake.poll(con, run) == "delivered" and len(sent) == 1
    root_wake.observe(con, run)
    assert root_wake.poll(con, run) == "no-action" and len(sent) == 1


def test_a_batch_judged_stale_is_not_settled_when_the_run_moved_meanwhile(root, monkeypatch):
    """The derived answer says "nothing new", but it was derived from a state that is already gone."""
    con, run, sent = root
    block(con, run, "needs a decision")
    real, stale = root_wake._derive_action, [True]

    def derived(con, run, seqs):
        if stale.pop() if stale else False:
            block(con, run, "arrived while deriving")
            return None
        return real(con, run, seqs)
    monkeypatch.setattr(root_wake, "_derive_action", derived)
    assert root_wake.poll(con, run) == "no-action"
    assert states(con, run) == ["pending"]
    assert root_wake.poll(con, run) == "delivered" and len(sent) == 1


def test_a_stale_answer_never_settles_a_batch_however_often_the_run_moves(root, monkeypatch):
    con, run, sent = root
    block(con, run, "needs a decision")
    real, ticks = root_wake._derive_action, root_wake.CLAIM_MISSES + 2
    left = [ticks]

    def derived(con, run, seqs):
        if left[0]:
            left[0] -= 1
            with db.transaction(con):
                state.emit(con, run, "launch.session", "unrelated progress")
            return None
        return real(con, run, seqs)
    monkeypatch.setattr(root_wake, "_derive_action", derived)
    for _ in range(ticks):
        assert root_wake.poll(con, run) == "no-action"
        assert states(con, run) == ["pending"]
    assert root_wake.poll(con, run) == "delivered" and len(sent) == 1


def test_constant_change_cannot_starve_a_wake(root, monkeypatch):
    con, run, sent = root
    block(con, run, "needs a decision")

    def churn():
        with db.transaction(con):
            state.emit(con, run, "launch.session", "unrelated progress")
    during_derivation(monkeypatch, churn, times=root_wake.CLAIM_MISSES + 1)
    results = [root_wake.poll(con, run) for _ in range(root_wake.CLAIM_MISSES + 1)]
    assert results == ["no-action"] * root_wake.CLAIM_MISSES + ["delivered"]
    assert len(sent) == 1 and root_wake._claim_misses == {}


def test_a_wake_turned_off_or_rebound_during_the_derivation_is_not_claimed(root, monkeypatch):
    con, run, sent = root
    block(con, run, "needs a decision")

    def rebind():
        with db.transaction(con):
            con.execute("UPDATE root_wake_bindings SET generation=generation+1 WHERE run_id=?", (run["id"],))
    during_derivation(monkeypatch, rebind)
    assert root_wake.poll(con, run) == "no-action" and not sent
    assert states(con, run) == ["pending"]


def test_a_batch_claimed_after_misses_is_still_held_behind_an_unobserved_wake(root, monkeypatch):
    """A forced claim must not pass an ordinary action off as an urgent one."""
    con, run, sent = root
    block(con, run, "first decision")
    assert root_wake.poll(con, run) == "delivered"
    block(con, run, "second decision")
    during_derivation(monkeypatch, lambda: block(con, run, "and another"), times=root_wake.CLAIM_MISSES + 1)
    for _ in range(root_wake.CLAIM_MISSES + 1):
        assert root_wake.poll(con, run) == "no-action"
    assert len(sent) == 1 and states(con, run).count("pending") >= 2


@pytest.mark.parametrize("native", [False, True])
def test_an_event_that_lands_while_a_root_attaches_still_becomes_a_receipt(root, monkeypatch, native):
    con, run, _ = root
    with db.transaction(con):
        con.execute("DELETE FROM root_wake_bindings")  # a first attach
        if native:
            discovery.bind(con, run, [("proc", "claude:1:Mon")], "resume")
    if native:
        monkeypatch.delenv("HERDR_PANE_ID")
        monkeypatch.setattr(root_wake, "_native_proc_key", lambda: "claude:1:Mon")
        monkeypatch.setattr(root_wake, "_native_hook_installed", lambda: True)
        monkeypatch.setattr(root_wake, "_index_proc", lambda run, key: None)
    real, landed = root_wake._authoritative_action_signature, []

    def derive(con, run):
        assert db.in_write_transaction() is None
        baseline = real(con, run)
        if not landed:
            landed.append(block(con, run, "arrived while attaching"))
        return baseline
    monkeypatch.setattr(root_wake, "_authoritative_action_signature", derive)
    root_wake.attach(con, run)
    root_wake.reconcile(con, run)
    assert landed[0] in [e["event_seq"] for e in events(con, run) if e["state"] == "pending"]


def test_two_supervisors_racing_on_one_batch_deliver_one_wake(env, root, monkeypatch):
    con, run, sent = root
    block(con, run, "needs a decision")
    other, second = db.connect(busy_timeout=5), []  # bounded: a claim that computes under the lock would block it
    during_derivation(monkeypatch, lambda: second.append(root_wake.poll(other, run)))
    first = root_wake.poll(con, run)
    assert (second, first) == (["delivered"], "no-action") and len(sent) == 1
    assert states(con, run) == ["delivered"]
    other.close()


def test_expiring_claims_takes_the_lock_only_when_one_expired(root, monkeypatch):
    con, run, _ = root
    block(con, run, "needs a decision")
    root_wake.reconcile(con, run)
    opened, real = [], db.transaction
    monkeypatch.setattr(db, "transaction", lambda c, *a, **k: opened.append(1) or real(c, *a, **k))
    root_wake._expire_claims(con, run["id"])
    assert opened == []
    con.execute("UPDATE root_wake_intents SET state='claimed', token='t', lease_until='2000-01-01T00:00:00+00:00'")
    root_wake._expire_claims(con, run["id"])
    assert len(opened) == 1 and states(con, run) == ["awaiting_attachment"]


def test_a_quiet_watchdog_tick_takes_no_lock(root, monkeypatch):
    from office import guide, questions, watchdog
    con, run, _ = root
    monkeypatch.setattr(questions, "scan", lambda *a, **kw: ([], [], {}))
    monkeypatch.setattr(watchdog, "review_episodes", lambda *a, **kw: [])
    stalls = ["T1 reviewer D-test no output or progress for 900s"]
    monkeypatch.setattr(guide, "stalls", lambda *a, **kw: stalls)
    assert root_wake.watchdog_tick(con, run) == "alerted"
    opened, real = [], db.transaction
    monkeypatch.setattr(db, "transaction", lambda c, *a, **k: opened.append(1) or real(c, *a, **k))
    assert root_wake.watchdog_tick(con, run) == "unchanged" and opened == []
    stalls.clear()
    assert root_wake.watchdog_tick(con, run) == "cleared" and len(opened) == 1


# ------------------------------------------------------------------ answers about two fixed commits

@pytest.fixture
def commits(tmp_path):
    repo = tmp_path / "pair"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    shas = []
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text(name)
        git("add", "-A")
        git("commit", "-qm", name)
        shas.append(git("rev-parse", "HEAD"))
    paths.clear_caches()
    return repo, *shas


@pytest.fixture
def git_runs(monkeypatch):
    ran, real = [], subprocess.run
    monkeypatch.setattr(paths.subprocess, "run", lambda argv, *a, **kw: ran.append(argv) or real(argv, *a, **kw))
    return ran


def test_commit_pair_answers_are_computed_once(commits, git_runs):
    repo, old, new = commits
    for _ in range(3):
        assert paths.changed_files(repo, old, new) == {"b.txt"}
        assert paths.is_ancestor(repo, old, new) and not paths.is_ancestor(repo, new, old)
    assert len(git_runs) == 3


def test_a_failed_or_movable_lookup_is_asked_again(commits, git_runs):
    repo, old, new = commits
    missing = "0" * 40
    for _ in range(2):
        assert paths.changed_files(repo, old, missing) == frozenset()
        assert not paths.is_ancestor(repo, missing, new)
        assert paths.changed_files(repo, old, "HEAD") == {"b.txt"}  # a name can move
    assert len(git_runs) == 6


def test_a_deepened_clone_or_a_redirected_git_is_asked_again(commits, git_runs, monkeypatch):
    repo, old, new = commits
    assert paths.is_ancestor(repo, old, new) and len(git_runs) == 1
    (repo / ".git" / "shallow").write_text("")  # the boundary moved, so ancestry may have changed
    assert paths.is_ancestor(repo, old, new) and len(git_runs) == 2
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    for _ in range(2):
        assert paths.is_ancestor(repo, old, new)
    assert len(git_runs) == 4


def test_two_repositories_do_not_share_an_answer(commits, git_runs, tmp_path):
    repo, old, new = commits
    assert paths.changed_files(repo, old, new) == {"b.txt"}
    empty = tmp_path / "empty"
    empty.mkdir()
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    assert paths.changed_files(empty, old, new) == frozenset()


def test_the_first_event_a_watchdog_writes_starts_no_process_inside_the_write_transaction(root, monkeypatch):
    """#1700: a source checkout resolves the Office version with git, and the first event a watchdog writes names it.

    The resolution runs before the write transaction opens, so no git process starts while the lock is held."""
    from office import guide, questions, version, watchdog
    con, run, _ = root
    monkeypatch.setattr(questions, "scan", lambda *a, **kw: ([], [], {}))
    monkeypatch.setattr(watchdog, "review_episodes", lambda *a, **kw: [])
    monkeypatch.setattr(guide, "stalls", lambda *a, **kw: ["T1 reviewer D-test no output or progress for 900s"])
    version.current.cache_clear()  # a memoised version would spawn nothing, and prove nothing
    owners, real = [], subprocess.run

    def spy(argv, *a, **kw):
        owners.append(db.in_write_transaction())
        return real(argv, *a, **kw)
    monkeypatch.setattr(subprocess, "run", spy)
    assert root_wake.watchdog_tick(con, run) == "alerted"
    if version._is_source_checkout():
        assert owners, "the source checkout resolved its version with a git process"
    assert owners == [None] * len(owners), f"a process started inside the write transaction: {owners}"


def test_the_supervisor_tick_resolves_the_version_before_its_write_transaction(root, monkeypatch):
    """#1700: the supervisor's first event resolves the Office version with git, before the write lock opens."""
    from office import board_card, version
    con, run, _ = root
    monkeypatch.setattr(root_wake, "_binding", lambda *a, **kw: True)
    for name in ("apply_pending", "_expire_claims", "poll", "_recover_reinstall"):
        monkeypatch.setattr(root_wake, name, lambda *a, **kw: None)
    monkeypatch.setattr(board_card, "sweep", lambda *a, **kw: None)
    version.current.cache_clear()
    owners, real = [], subprocess.run

    def spy(argv, *a, **kw):
        owners.append(db.in_write_transaction())
        return real(argv, *a, **kw)
    monkeypatch.setattr(subprocess, "run", spy)
    assert root_wake._supervise_tick(run["id"]) is True
    if version._is_source_checkout():
        assert owners, "the source checkout resolved its version with a git process"
    assert owners == [None] * len(owners), f"a process started inside the write transaction: {owners}"


@pytest.mark.approved
def test_status_says_the_hermes_provider_state_is_unknown_before_any_probe(env, monkeypatch, tmp_path):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    approved_run(env)
    monkeypatch.setattr(guide, "effective_routes", lambda con, run, tasks: {"T1": "hermes@1/gpt-6-astra@high"})
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        assert hermes_access.stored()["providers"] is None
        lines = guide.status(con, run).lines
    finally:
        con.close()
    assert "hermes providers: unknown, no successful probe yet" in lines


@pytest.mark.approved
def test_status_says_nothing_about_hermes_without_a_hermes_route(env, monkeypatch, tmp_path):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    approved_run(env)
    monkeypatch.setattr(guide, "effective_routes", lambda con, run, tasks: {"T1": "claude/claude-haiku-5-5@high"})
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        lines = guide.status(con, run).lines
    finally:
        con.close()
    assert not any("hermes providers" in line for line in lines)
