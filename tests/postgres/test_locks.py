"""What a write transaction holds on Postgres: machine, then run, then rules."""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager

import pytest

from office import db, storage_rules
from office.storage import postgres

pytestmark = pytest.mark.integration


@pytest.fixture
def con(pg_path, connections):
    con = connections(pg_path)
    con.execute("CREATE TABLE IF NOT EXISTS marks(name TEXT)")
    return con


@pytest.fixture
def other(pg_path, connections, con):
    return connections(pg_path)


@contextmanager
def held(path, run_id=None, rules=()):
    """Another thread holding a transaction with this scope until the block ends."""
    entered, release, errors = threading.Event(), threading.Event(), []

    def work():
        try:
            con = db.connect(path)
            try:
                with db.transaction(con, run_id, rules):
                    entered.set()
                    release.wait(30)
            finally:
                con.close()
        except BaseException as exc:
            errors.append(exc)
            entered.set()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    assert entered.wait(30) and not errors, errors
    try:
        yield release
    finally:
        release.set()
        thread.join(30)
        assert not errors, errors


def gets_in(con, run_id=None, rules=(), wait=0.4) -> bool:
    try:
        with db.try_transaction(con, wait, run_id, rules):
            return True
    except db.LockBusy:
        return False


R, Q = storage_rules.ROUTE_PROBES, storage_rules.QUEUE


@pytest.mark.parametrize("holder,asker,free", [
    (("a", ()), ("b", ()), True),                  # other runs do not wait
    (("a", ()), ("a", ()), False),                 # the same run does
    (("a", ()), (None, ()), False),                # a machine-wide transaction waits for every run
    ((None, ()), ("a", ()), False),                # and every run waits for it
    ((None, ()), (None, ()), False),
    (("a", (R,)), ("b", (R,)), False),             # a rule spans runs
    (("a", (R,)), ("b", (Q,)), True),
    (("a", (R,)), ("b", ()), True),
    ((None, (R,)), ("b", ()), True),               # rules with no run hold only the rules
    ((None, (R,)), (None, (R,)), False),
    ((None, (R,)), ("b", (R,)), False),
    ((None, (R,)), (None, (Q,)), True),
    ((None, (R,)), (None, ()), False),
    (("a", (storage_rules.SCHEMA_AND_MOVE,)), ("b", ()), False),
])
def test_who_waits_for_whom(pg_path, other, holder, asker, free):
    with held(pg_path, *holder):
        assert gets_in(other, *asker) is free
    assert gets_in(other, *asker)


def test_lock_busy_is_an_operational_error_that_writes_nothing(pg_path, other):
    with held(pg_path, "a"):
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="database is locked.*nothing was written"):
            with db.try_transaction(other, 0.5, "a"):
                pytest.fail("got the lock")
        assert 0.4 <= time.monotonic() - started < 3
        assert not other.in_transaction


def test_locks_are_taken_machine_then_run_then_rules_in_the_fixed_order(con, monkeypatch):
    taken, lock = [], postgres.Connection._lock

    def spy(self, function, key, *args, **kwargs):
        taken.append((function, key))
        return lock(self, function, key, *args, **kwargs)

    monkeypatch.setattr(postgres.Connection, "_lock", spy)
    monkeypatch.delenv("OFFICE_PG_SERIALIZABLE", raising=False)  # the test mode takes session locks: see below
    wanted = (storage_rules.WEB_COMMANDS, storage_rules.ROUTE_COOLDOWNS, storage_rules.QUEUE, storage_rules.QUEUE)
    with db.transaction(con, "a", wanted):
        granted = con.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype='advisory' AND granted "
                              "AND pid=pg_backend_pid()").fetchone()[0]
        level = con.execute("SHOW transaction_isolation").fetchone()[0]
    rules = [f"2, {storage_rules.ORDER.index(r)}" for r in storage_rules.ordered(wanted)]
    assert taken == [("pg_advisory_xact_lock_shared", "1, 0"), ("pg_advisory_xact_lock", str(postgres.run_key("a")))] \
        + [("pg_advisory_xact_lock", key) for key in rules]
    assert granted == 5
    assert level == "read committed"
    taken.clear()
    with db.transaction(con):
        pass
    assert taken == [("pg_advisory_xact_lock", "1, 0")]


def test_opposite_rule_orders_do_not_deadlock(pg_path, connections, con):
    errors = []

    def work(run_id, rules):
        mine = db.connect(pg_path)
        try:
            for _ in range(40):
                with db.transaction(mine, run_id, rules):
                    mine.execute("INSERT INTO marks VALUES(?)", (run_id,))
        except BaseException as exc:
            errors.append(exc)
        finally:
            mine.close()

    threads = [threading.Thread(target=work, args=("a", (R, Q))), threading.Thread(target=work, args=("b", (Q, R)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors
    assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 80


def test_a_waiting_machine_wide_transaction_does_not_hold_back_other_runs(pg_path, con, other):
    """A queued exclusive request would block every new shared one until the first holder ended."""
    with held(pg_path, "a") as release:
        done = threading.Event()

        def machine_wide():
            mine = db.connect(pg_path)
            try:
                with db.transaction(mine):
                    mine.execute("INSERT INTO marks VALUES('machine')")
            finally:
                mine.close()
                done.set()

        thread = threading.Thread(target=machine_wide, daemon=True)
        thread.start()
        time.sleep(0.5)  # it is queueing by now
        worst = 0.0
        for _ in range(5):
            started = time.monotonic()
            with db.transaction(other, "b"):
                other.execute("INSERT INTO marks VALUES('b')")
            worst = max(worst, time.monotonic() - started)
            time.sleep(0.07)
        assert worst < 1.0
        assert not done.is_set()
        release.set()
        assert done.wait(10)
    assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 6


def test_a_machine_wide_transaction_gives_up_after_its_total_limit(pg_path, connections, con):
    opened = time.monotonic()  # the limit counts from the connection's opening, not from the transaction
    budgeted = connections(pg_path, busy_timeout=1.0)
    with held(pg_path, "a"):
        started = time.monotonic()
        with pytest.raises(db.LockBusy, match="machine-wide lock"):
            with db.transaction(budgeted):
                pytest.fail("got the lock")
        assert 0.9 <= time.monotonic() - opened and time.monotonic() - started < 2.5
        started = time.monotonic()
        with pytest.raises(db.LockBusy):  # the budget is the connection's: it is spent
            budgeted.execute("INSERT INTO marks VALUES('x')")
        assert time.monotonic() - started < 0.5
    assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0


def test_an_unbudgeted_transaction_gives_up_too(pg_path, connections, con, monkeypatch):
    monkeypatch.setattr(postgres, "DEFAULT_LOCK_WAIT", 0.6)
    mine = connections(pg_path)
    mine.lock_wait = 0.6
    with held(pg_path, "a"):
        for run_id in (None, "a"):
            started = time.monotonic()
            with pytest.raises(db.LockBusy):
                with db.transaction(mine, run_id):
                    pytest.fail("got the lock")
            assert 0.5 <= time.monotonic() - started < 2.5


def test_a_write_outside_a_transaction_takes_the_machine_lock(pg_path, connections, con):
    budgeted = connections(pg_path, busy_timeout=0.5)
    with held(pg_path, "a"):
        with pytest.raises(db.LockBusy):
            budgeted.execute("INSERT INTO marks VALUES('x')")
        assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0  # reads never wait


@pytest.mark.parametrize("outer,inner,covered", [
    ((None, ()), ("a", (R,)), True),
    ((None, ()), (None, ()), True),
    (("a", (R, Q)), ("a", (R,)), True),
    (("a", (R,)), ("a", ()), True),
    (("a", ()), ("b", ()), False),
    (("a", ()), ("a", (R,)), False),
    (("a", ()), (None, ()), False),
    (("a", (R,)), (None, (R,)), False),
])
def test_a_nested_scope_must_be_covered(con, outer, inner, covered):
    for nested in (db.transaction, lambda c, *scope: db.try_transaction(c, 1.0, *scope)):
        con.execute("DELETE FROM marks")
        with db.transaction(con, *outer):
            con.execute("INSERT INTO marks VALUES('outer')")
            if covered:
                with nested(con, *inner):
                    con.execute("INSERT INTO marks VALUES('inner')")
        if not covered:
            with pytest.raises(postgres.UncoveredScope, match="widen the outer scope"):
                with db.transaction(con, *outer):
                    with nested(con, *inner):
                        con.execute("INSERT INTO marks VALUES('inner')")
        names = [row[0] for row in con.execute("SELECT name FROM marks")]
        assert names == (["outer", "inner"] if covered else ["outer"])
        assert not con.in_transaction


def test_run_keys_that_collide_only_cost_waiting(pg_path, con, other, monkeypatch):
    monkeypatch.setattr(postgres, "run_key", lambda run_id: 7)
    with held(pg_path, "a"):
        assert not gets_in(other, "b")
    assert gets_in(other, "b")
    with pytest.raises(postgres.UncoveredScope):
        with db.transaction(con, "a"):
            with db.transaction(con, "b"):
                pass


def test_run_keys_are_64_bit_and_distinct():
    keys = {postgres.run_key(f"01e9f19c-{i}") for i in range(20_000)}
    assert len(keys) == 20_000
    assert all(-(2 ** 63) <= k < 2 ** 63 for k in keys)


def test_a_plain_begin_reads_one_snapshot_and_refuses_a_stale_write(con, other):
    con.execute("BEGIN")
    assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0
    other.execute("INSERT INTO marks VALUES('late')")  # a reader holds no lock
    assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        con.execute("INSERT INTO marks VALUES('stale')")
    con.rollback()
    con.execute("BEGIN")
    con.execute("INSERT INTO marks VALUES('fresh')")  # nothing was read yet, so this takes the lock
    assert not gets_in(other, "a")
    con.execute("COMMIT")
    assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 2


def test_serializable_mode_takes_session_locks_and_releases_them(pg_path, con, other, monkeypatch):
    monkeypatch.setenv("OFFICE_PG_SERIALIZABLE", "1")
    with db.transaction(con, "a", (R,)):
        assert con.execute("SHOW transaction_isolation").fetchone()[0] == "serializable"
        assert not gets_in(other, "a")
        con.execute("INSERT INTO marks VALUES('a')")
    assert con.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()") \
        .fetchone()[0] == 0
    with pytest.raises(RuntimeError):
        with db.transaction(con, "a"):
            raise RuntimeError("boom")
    assert gets_in(other, "a")


def test_the_lock_holder_is_reported(pg_path, con):
    from office import db_lock
    assert db_lock.probe(pg_path) == "free"
    assert db_lock.inspect(pg_path)["holder"] is None
    with held(pg_path, "a"):
        report = db_lock.inspect(pg_path)
        assert db_lock.probe(pg_path) == "held" == report["lock"]
        assert report["holder"]["pid"] > 0 and report["held_seconds"] >= 0


def test_a_scope_s_locks_and_its_begin_go_to_the_server_as_one_message(con, monkeypatch):
    """A transaction that holds its first lock then never waits for its own process to be scheduled to ask for the
    next one, which on a loaded host was a good part of what other runs waited for."""
    monkeypatch.delenv("OFFICE_PG_SERIALIZABLE", raising=False)  # that test mode takes its locks before BEGIN
    sent = _messages_to_the_server(monkeypatch)
    with db.transaction(con, "a", storage_rules.DISPATCHING):
        opening, held_now = list(sent), con.execute(
            "SELECT COUNT(*) FROM pg_locks WHERE locktype='advisory' AND granted AND pid=pg_backend_pid()"
        ).fetchone()[0]
    assert len(opening) == 1 and opening[0].startswith("BEGIN ")
    assert held_now == 2 + len(storage_rules.DISPATCHING) == opening[0].count("pg_advisory")


def _messages_to_the_server(monkeypatch) -> list[str]:
    """What goes out as transaction control and locks, one entry a round trip."""
    sent, raw = [], postgres.Connection._raw

    def spy(self, sql):
        sent.append(sql)
        return raw(self, sql)

    monkeypatch.setattr(postgres.Connection, "_raw", spy)
    return sent


def test_locks_asked_for_together_still_share_one_time_limit(pg_path, connections, con, monkeypatch):
    """The wait for the second lock of a message gets what the first left, not the whole limit again."""
    monkeypatch.delenv("OFFICE_PG_SERIALIZABLE", raising=False)
    mine = connections(pg_path)
    mine.lock_wait = 3.0
    sent = _messages_to_the_server(monkeypatch)
    with held(pg_path, "a") as run_lock, held(pg_path, None, (Q,)):
        first_freed = threading.Timer(2.0, run_lock.set)
        first_freed.start()
        started = time.monotonic()
        with pytest.raises(db.LockBusy):
            with db.transaction(mine, "a", (Q,)):
                pytest.fail("got the locks")
        waited = time.monotonic() - started
        assert run_lock.is_set()  # the run lock was had, so the limit ran out on the rule's
        together = [sql for sql in sent if str(postgres.run_key("a")) in sql and f"2, {storage_rules.ORDER.index(Q)}" in sql]
        assert together, sent  # both locks were asked for in one message, as the limit under test assumes
        first_freed.join()
    assert 2.7 <= waited < 4.5  # two limits in turn would be five seconds
    assert not mine.in_transaction


def _names_read(monkeypatch) -> list[str]:
    read, run = [], postgres.Connection._run

    def spy(self, sql, *args, **kwargs):
        if "pg_class" in sql:
            read.append(sql)
        return run(self, sql, *args, **kwargs)

    monkeypatch.setattr(postgres.Connection, "_run", spy)
    return read


def test_a_transaction_reads_the_schema_once_however_often_it_asks(con, monkeypatch):
    """Office asks whether a table exists before most writes to it. Under a rule lock, each ask was a round trip."""
    con.execute("CREATE TABLE IF NOT EXISTS more(name TEXT)")
    read = _names_read(monkeypatch)
    with db.transaction(con, "a"):
        for _ in range(3):
            con.execute("CREATE TABLE IF NOT EXISTS marks(name TEXT)")
            assert {"marks", "more"} <= db.table_names(con)
            con.execute("INSERT INTO marks VALUES('x')")
            con.execute("INSERT INTO more VALUES('x')")
    assert len(read) == 2  # the names of the tables, and their columns
    with db.transaction(con, "a"):
        db.table_names(con)
    assert len(read) == 3  # the next transaction reads again


def test_a_transaction_sees_its_own_schema_changes_and_their_undoing(con):
    with db.transaction(con, "a"):
        assert "later" not in db.table_names(con)
        con.execute("SAVEPOINT s")
        con.execute("CREATE TABLE later(name TEXT)")
        con.execute("INSERT INTO later VALUES('x')")
        assert "later" in db.table_names(con)
        con.execute("ROLLBACK TO s")
        assert "later" not in db.table_names(con)
        con.execute("RELEASE s")
        con.execute("CREATE TABLE IF NOT EXISTS later(name TEXT)")
        con.execute("INSERT INTO later VALUES('y')")
    assert [row[0] for row in con.execute("SELECT name FROM later")] == ["y"]


def test_a_table_another_run_made_after_the_names_were_read_is_not_made_again(pg_path, connections, con):
    other_run = connections(pg_path)
    with db.transaction(con, "a"):
        assert "theirs" not in db.table_names(con)
        with db.transaction(other_run, "b"):
            other_run.execute("CREATE TABLE theirs(name TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS theirs(name TEXT)")
        con.execute("INSERT INTO theirs VALUES('x')")
    assert [row[0] for row in con.execute("SELECT name FROM theirs")] == ["x"]


@pytest.mark.parametrize("serial", [False, True])
def test_row_and_table_locks_get_what_the_advisory_locks_left_of_the_wait(pg_path, connections, con, monkeypatch,
                                                                          serial):
    if serial:
        monkeypatch.setenv("OFFICE_PG_SERIALIZABLE", "1")
    else:
        monkeypatch.delenv("OFFICE_PG_SERIALIZABLE", raising=False)
    mine = connections(pg_path)
    mine.lock_wait = 6.0
    sent = _messages_to_the_server(monkeypatch)
    with held(pg_path, "a") as run_lock:
        freed = threading.Timer(2.0, run_lock.set)
        freed.start()
        sent.clear()
        with db.transaction(mine, "a"):
            opening = [sql for sql in sent if "pg_advisory" in sql or sql.startswith("BEGIN")]
            left = int(mine.execute("SELECT setting FROM pg_settings WHERE name='lock_timeout'").fetchone()[0])
        freed.join()
    assert 0 < left <= 4200  # six seconds, two of them spent waiting
    assert len(opening) == (2 if serial else 1), opening  # the locks together; SERIALIZABLE begins after them


def test_a_table_this_connection_has_not_written_is_read_as_it_is_now(pg_path, connections, con, monkeypatch):
    con.execute("CREATE TABLE IF NOT EXISTS more(name TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS other(name TEXT)")
    other_connection = connections(pg_path)
    read = _names_read(monkeypatch)
    with db.transaction(con, "a"):
        con.execute("INSERT INTO marks VALUES('x')")  # reads every table's shape, `more` among them
        con.execute('INSERT INTO "other" VALUES(?)', ("x",))
    assert len([sql for sql in read if "attidentity" in sql]) == 1  # one reading served both tables
    other_connection.execute("ALTER TABLE more ADD COLUMN extra TEXT")
    with db.transaction(con, "a"):
        con.execute("INSERT INTO more VALUES('y', 'z')")
    assert list(con.execute("SELECT name, extra FROM more").fetchone()) == ["y", "z"]


def test_a_column_undone_to_a_savepoint_is_not_written(con):
    with db.transaction(con, "a"):
        con.execute("SAVEPOINT s")
        con.execute("ALTER TABLE marks ADD COLUMN extra TEXT")
        con.execute("INSERT INTO marks VALUES('x', 'y')")
        con.execute("ROLLBACK TO s")
        con.execute("RELEASE s")
        con.execute("INSERT INTO marks VALUES('z')")
    assert [row[0] for row in con.execute("SELECT name FROM marks")] == ["z"]


@pytest.mark.parametrize("scope", ["machine-wide", "deferred"])
def test_a_transaction_that_does_not_share_the_database_reads_the_names_each_time(con, monkeypatch, scope):
    """A move changes the schema past this connection's statements, inside its own machine-wide transaction."""
    read = _names_read(monkeypatch)
    if scope == "machine-wide":
        with db.transaction(con):
            db.table_names(con), db.table_names(con)
    else:
        con.execute("BEGIN")
        db.table_names(con), db.table_names(con)
        con.commit()
    assert len(read) == 2


def test_a_quoted_table_name_still_reports_the_inserted_row(con):  # as one not quoted does
    con.execute("CREATE TABLE IF NOT EXISTS ids(name TEXT)")
    with db.transaction(con, "a"):
        assert con.execute('INSERT INTO "ids" VALUES(?)', ("x",)).lastrowid == 1
