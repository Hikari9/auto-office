"""#1698: the root wake claim derives its action before it takes the runs.db write lock.

All local: no paid models or real sessions.
"""
from __future__ import annotations

import subprocess

import pytest

from conftest import approved_run
from office import db, dispatch, paths, root_wake, state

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
    derive, left = root_wake._actionable_now, [times]

    def derived(con, run, seqs):
        found = derive(con, run, seqs)
        if left[0]:
            left[0] -= 1
            act()
        return found
    monkeypatch.setattr(root_wake, "_actionable_now", derived)


def states(con, run):
    return [e["state"] for e in events(con, run)]


def test_the_action_is_derived_with_no_transaction_open(root, monkeypatch):
    con, run, sent = root
    held = []
    for name in ("_actionable_now", "_authoritative_action_signature"):
        real = getattr(root_wake, name)
        monkeypatch.setattr(root_wake, name, lambda *a, _real=real: held.append(db.in_write_transaction()) or _real(*a))
    block(con, run, "needs a decision")
    assert root_wake.poll(con, run) == "delivered" and len(sent) == 1
    assert len(held) >= 3 and set(held) == {None}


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
    real, stale = root_wake._actionable_now, [True]

    def derived(con, run, seqs):
        if stale.pop() if stale else False:
            block(con, run, "arrived while deriving")
            return None
        return real(con, run, seqs)
    monkeypatch.setattr(root_wake, "_actionable_now", derived)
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
    monkeypatch.setattr(db, "transaction", lambda c: opened.append(1) or real(c))
    root_wake._expire_claims(con, run["id"])
    assert opened == []
    con.execute("UPDATE root_wake_intents SET state='claimed', token='t', lease_until='2000-01-01T00:00:00+00:00'")
    root_wake._expire_claims(con, run["id"])
    assert len(opened) == 1 and states(con, run) == ["awaiting_attachment"]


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


def test_two_repositories_do_not_share_an_answer(commits, git_runs, tmp_path):
    repo, old, new = commits
    assert paths.changed_files(repo, old, new) == {"b.txt"}
    empty = tmp_path / "empty"
    empty.mkdir()
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    assert paths.changed_files(empty, old, new) == frozenset()
