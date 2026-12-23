"""X1-X12: two racers meet between the check and the write, and each rule's lock keeps them apart.

Each race runs a real call site with its scope narrowed to the one rule under test, so no other lock can stand in
for it: `locked` keeps that rule, `unlocked` takes it away and must show the damage the rule prevents. A racer
pauses just after its check for the other to arrive. With the lock the other is still waiting outside, the pause
runs out and they take turns. Without it both are inside at once.
"""
from __future__ import annotations

import dataclasses
import json
import threading
from datetime import datetime, timezone

import pytest

from office import (commands, conformance, cooldowns, db, discovery, hydrogen_trials, land, queuecmd, route_learning,
                    route_override, routecmd, routing, state, storage_rules)
from office import route_probe
from office.storage import postgres, schema
from office.web.synthetic import insert_dispatch, insert_run

pytestmark = pytest.mark.integration

PAUSE = 1.5  # how long the first racer inside waits for the second


@pytest.fixture(params=["locked", "unlocked"])
def held(request, monkeypatch):
    if request.param == "unlocked":  # without its lock the damage is the claim; SERIALIZABLE would refuse it first
        monkeypatch.delenv("OFFICE_PG_SERIALIZABLE", raising=False)
    return request.param == "locked"


@pytest.fixture
def narrow(monkeypatch, held):
    """`narrow(rule)`: from here every scope holds `rule` only where it named it, or nothing when unlocked."""
    real = postgres.scope_for

    def apply(rule):
        def scope_for(run_id, rules):
            scope = real(run_id, rules)
            kept = tuple(r for r in scope.rules if r == rule and held)
            exclusive = scope.exclusive and held if rule == storage_rules.SCHEMA_AND_MOVE else scope.exclusive
            return dataclasses.replace(scope, rules=kept, exclusive=exclusive)

        monkeypatch.setattr(postgres, "scope_for", scope_for)

    return apply


class Meeting:
    """Where two racers can be inside at once. `met` says they were."""

    def __init__(self):
        self.barrier = threading.Barrier(2)
        self.met = False

    def here(self):
        try:
            self.barrier.wait(PAUSE)
            self.met = True
        except threading.BrokenBarrierError:
            pass

    def after(self, monkeypatch, owner, name):
        """Each call of `owner.name` stops at the meeting once it has its answer."""
        real = getattr(owner, name)

        def paused(*args, **kwargs):
            result = real(*args, **kwargs)
            self.here()
            return result

        monkeypatch.setattr(owner, name, paused)


def race(*racers) -> list:
    """Run each racer on its own thread and return what each returned, or the exception it raised."""
    results: list = [None] * len(racers)

    def work(i):
        try:
            results[i] = racers[i]()
        except BaseException as exc:
            results[i] = exc

    threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(len(racers))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not any(t.is_alive() for t in threads), "a racer never finished"
    return results


def errors(results) -> list:
    return [r for r in results if isinstance(r, BaseException)]


def on(path, work):
    """A racer: its own connection, closed when done."""

    def racer():
        con = db.connect(path)
        try:
            return work(con)
        finally:
            con.close()

    return racer


@pytest.fixture
def runs(pg_path, connections, tmp_path):
    """Two runs that share a repository, and the connection that made them."""
    con = connections(pg_path)
    with db.transaction(con):
        for run_id in ("run-a", "run-b"):
            insert_run(con, run_id, git_common_dir=str(tmp_path / "repo" / ".git"))
    return con


def _now():
    return datetime.now(timezone.utc)


def one(con, sql, *params):
    return con.execute(sql, params).fetchone()[0]


def test_x1_each_cleared_cooldown_is_audited_once(pg_path, runs, narrow, held, monkeypatch):
    route_learning.ensure_schema(runs)
    with db.transaction(runs):
        cooldowns.bench(runs, "codex/gpt", cooldowns.expiry(None, None, _now()), _now())
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(pg_path))
    narrow(storage_rules.ROUTE_COOLDOWNS)
    meeting = Meeting()
    meeting.after(monkeypatch, cooldowns, "active")

    clear = lambda: routecmd.cooldown("clear", None, all_=True, quote="clear them")
    results = race(clear, clear)

    assert not errors(results), results
    audited = one(runs, "SELECT COUNT(*) FROM route_audit WHERE phase='cooldown_clear'")
    assert audited == (1 if held else 2)


def test_x2_a_capped_route_takes_one_launch(pg_path, runs, narrow, held):
    cand = {"harness": "codex", "model_id": "gpt", "invocation_model_id": "gpt", "effort": "high",
            "max_concurrent": 1}
    before = routing.launch_counts(runs)
    narrow(storage_rules.ROUTE_CONCURRENCY)
    meeting = Meeting()

    def launch(run_id):
        def work(con):
            with db.transaction(con, run_id, rules=storage_rules.DISPATCHING):
                full = routing.filled_since(con, cand, before)
                meeting.here()
                if not full:
                    insert_dispatch(con, f"D-{run_id}", run_id, task_id="T1", route="codex/gpt/high")
            return full

        return on(pg_path, work)

    results = race(launch("run-a"), launch("run-b"))

    assert not errors(results), results
    assert one(runs, "SELECT COUNT(*) FROM dispatches") == (1 if held else 2)


def test_x3_one_probe_is_in_flight_per_key(pg_path, tmp_path, narrow, held, monkeypatch):
    from tests.test_route_probe import World, cand, ctx

    world = World(tmp_path, monkeypatch)
    world.db_path = pg_path
    db.connect(pg_path).close()
    narrow(storage_rules.ROUTE_PROBES)
    meeting = Meeting()
    meeting.after(monkeypatch, route_probe, "_inflight")

    def reserve(run_id):
        return on(pg_path, lambda con: route_probe._reserve(
            con, world.run(run_id), cand("codex/gpt-6.1-sol@medium"), attempt_id=f"A-{run_id}", context=ctx(world)))

    results = race(reserve("run-a"), reserve("run-b"))

    if held:
        assert not errors(results), results
        assert sorted(isinstance(r, route_probe.Refused) for r in results) == [False, True], results
    else:
        assert len(errors(results)) == 1 and "UNIQUE constraint failed" in str(errors(results)[0]), results


def test_x4_one_canary_of_a_budget_of_one_is_counted(pg_path, runs, narrow, held, monkeypatch):
    narrow(storage_rules.TRIAL_LIMITS)
    meeting = Meeting()
    meeting.after(monkeypatch, hydrogen_trials, "canary_spent")

    def book(run_id):
        def work(con):
            with db.transaction(con, run_id, rules=storage_rules.DISPATCHING):
                return hydrogen_trials.book_canary(con, run_id, "T1", "a/b@high", 1)["canary"]

        return on(pg_path, work)

    results = race(book("run-a"), book("run-b"))

    assert not errors(results), results
    assert sorted(results) == ([False, True] if held else [True, True])
    assert one(runs, "SELECT COUNT(*) FROM hydrogen_trial_opportunities WHERE canary=1") == (1 if held else 2)


def test_x5_a_session_is_checked_and_bound_by_one_run_at_a_time(pg_path, runs, narrow, monkeypatch, held):
    narrow(storage_rules.SESSION_BINDING)
    meeting = Meeting()
    meeting.after(monkeypatch, discovery, "executor_session_dispatch")

    def bind(run_id):
        def work(con):
            with db.transaction(con, run_id, rules=storage_rules.DISPATCHING):
                return discovery.bind(con, {"id": run_id}, [("claude", "session-1")], "test")

        return on(pg_path, work)

    results = race(bind("run-a"), bind("run-b"))

    assert not errors(results), results
    assert one(runs, "SELECT COUNT(*) FROM session_bindings") == 1
    assert meeting.met is (not held)


def test_x6_two_runs_issue_override_receipts_in_turn(pg_path, runs, narrow, held, monkeypatch, tmp_path):
    """A receipt belongs to one run and its single claim is a primary key, so two runs have no receipt row to
    damage: what the rule gives them is turns."""
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "config.yaml"))
    route_override._key()  # made once here: the race is for the database
    route_override.ensure_schema(runs)
    narrow(storage_rules.OVERRIDE_RECEIPTS)
    meeting = Meeting()
    meeting.after(monkeypatch, route_override, "ensure_schema")  # inside the issuing transaction

    def issue(run_id):
        return on(pg_path, lambda con: route_override.issue(
            con, run_id=run_id, role="executor", route="codex/gpt-6.1-sol@high", reason="needed here", ttl_s=600,
            confirm=lambda _: True, terminal_check=lambda: None))

    results = race(issue("run-a"), issue("run-b"))

    assert not errors(results), results
    assert meeting.met is (not held)
    assert one(runs, "SELECT COUNT(*) FROM route_override_receipts") == 2


def test_x7_two_sweeps_compact_each_audit_row_once(pg_path, runs, narrow, held, monkeypatch):
    route_learning.ensure_schema(runs)
    with db.transaction(runs):
        for i in range(3):
            runs.execute("INSERT INTO route_audit(id, run_id, phase, disclosure_json, created_at) VALUES(?,?,?,?,?)",
                         (f"RA{i}", "run-a", "dispatch", json.dumps({"slate": "x" * 20000}),
                          f"2020-01-0{i + 1}T00:00:00.000000+00:00"))
    narrow(storage_rules.ROUTE_LEARNING)
    meeting = Meeting()
    real = route_learning.compact_disclosure
    seen = threading.local()

    def paused(text):
        if not getattr(seen, "met", False):  # once a racer: after its read, before its first write
            seen.met = True
            meeting.here()
        return real(text)

    monkeypatch.setattr(route_learning, "compact_disclosure", paused)
    sweep = on(pg_path, lambda con: route_learning.compact_route_audit_all(con, days=1)["compacted"])

    results = race(sweep, sweep)

    assert not errors(results), results
    assert sum(results) == (3 if held else 6)


def test_x8_two_runs_demoted_at_once_get_different_places(pg_path, runs, narrow, held, monkeypatch):
    narrow(storage_rules.QUEUE)
    meeting = Meeting()
    meeting.after(monkeypatch, queuecmd, "_next_demotion")

    results = race(on(pg_path, lambda con: queuecmd.demote(con, "run:run-a")),
                   on(pg_path, lambda con: queuecmd.demote(con, "run:run-b")))

    assert not errors(results), results
    places = [r[0] for r in runs.execute("SELECT demoted_seq FROM sched_items ORDER BY demoted_seq")]
    assert places == ([1, 2] if held else [1, 1])


def test_x9_runs_of_one_repository_record_a_deployment_in_turn(pg_path, runs, narrow, held, monkeypatch):
    narrow(storage_rules.REPOSITORY)
    meeting = Meeting()
    meeting.after(monkeypatch, land, "now_iso")

    def record(run_id):
        return on(pg_path, lambda con: land._record_deployed(con, {"id": run_id}, "web", "c" * 40, "t" * 40))

    results = race(record("run-a"), record("run-b"))

    assert not errors(results), results
    assert meeting.met is (not held)


def test_x10_capability_proofs_are_written_in_turn(pg_path, runs, narrow, held, monkeypatch, tmp_path):
    from office import adapters, dispatch, gates

    adapter = adapters.load_all()["codex"]
    cand = {"harness": "codex", "model_id": "gpt", "invocation_model_id": "gpt", "effort": "high",
            "adapter_id": "codex", "harness_version": "1"}
    monkeypatch.setattr(dispatch, "launch", lambda *a, **k: None)
    monkeypatch.setattr(dispatch, "reclaim_pane", lambda *a, **k: None)
    monkeypatch.setattr(gates, "_reply_text", lambda *a, **k: "PROBE NO_IMAGE")
    narrow(storage_rules.CAPABILITY_TRUST)
    meeting = Meeting()
    meeting.after(monkeypatch, conformance, "sha256_file")  # inside the transaction that records the proof

    def probe(run_id):
        return on(pg_path, lambda con: conformance.probe_vision(con, state.get_run(con, run_id), cand, adapter))

    results = race(probe("run-a"), probe("run-b"))

    assert meeting.met is (not held)
    assert not errors(results), results
    assert one(runs, "SELECT COUNT(*) FROM capability_proofs") == 1


def test_x11_one_command_id_is_accepted_once(pg_path, runs, narrow, held, monkeypatch):
    narrow(storage_rules.WEB_COMMANDS)
    meeting = Meeting()
    meeting.after(monkeypatch, commands, "get")
    record = on(pg_path, lambda con: commands.record(
        con, command_id="c1", kind="queue.add", target="o/r#1", payload={}, origin="test")["replayed"])

    results = race(record, record)

    if held:
        assert sorted(results) == [False, True], results
    else:
        assert results.count(False) == 1 and len(errors(results)) == 1, results


def test_x12_two_first_opens_migrate_in_turn(cluster, tmp_path, narrow, held, monkeypatch):
    from tests.postgres.conftest import configure

    path = configure(tmp_path / "fresh", cluster.config(cluster.create_database()))
    narrow(storage_rules.SCHEMA_AND_MOVE)
    meeting = Meeting()
    meeting.after(monkeypatch, schema, "repair_historical_plan_review_routes")  # the schema is made, not committed
    first_open = lambda: db.connect(path).close()

    results = race(first_open, first_open)

    if held:
        assert not errors(results), results
    else:
        assert len(errors(results)) == 1, results

