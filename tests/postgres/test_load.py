"""Twelve runs doing real Office commands on Postgres while machine-wide transactions run throughout (#1716)."""
from __future__ import annotations

import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import storage_bench  # noqa: E402

from office import db  # noqa: E402

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(sys.platform == "win32", reason="the fake harnesses of the bench are shebang scripts")]

RUNS, LIMIT = 12, 1.0
CAUSES = ("other run", "machine-wide", "unattributed", "of a machine-wide transaction")


@pytest.mark.parametrize("round_", [1, 2, 3])
def test_no_wait_for_another_run_or_a_machine_wide_transaction_passes_a_second(cluster, monkeypatch, round_):
    # The default mode: under SERIALIZABLE, runs that write at once are cancelled for sharing a page (the case below).
    monkeypatch.delenv("OFFICE_PG_SERIALIZABLE", raising=False)
    result = storage_bench.bench("postgres", RUNS, 5.0, machine=True, cluster=cluster)
    assert (result["failed_commands"], result["gave_up"]) == (0, 0), result["failures"]
    assert result["dispatched"] == RUNS * storage_bench.TASKS
    assert result["machine_wide_done"] > 0
    slow = {cause: result["waits"][cause]["max"] for cause in CAUSES if result["waits"][cause]["max"] > LIMIT}
    assert not slow, result
    assert result["slowest_statement"] <= LIMIT, result
    # The limits say nothing about a kind of wait the round never produced. Twelve runs wait on one another by
    # themselves, and the bench holds the machine-wide lock until one of them is queued behind it.
    assert result["waits"]["other run"]["count"] and result["waits"]["machine-wide"]["count"], result


def test_the_bench_holds_the_machine_lock_until_a_run_queues_and_no_longer_than_its_cap(
        pg_path, connections, monkeypatch):
    run, machine, observer = (connections(pg_path) for _ in range(3))
    with db.transaction(machine):
        started = time.monotonic()
        assert not storage_bench.hold_until_queued(observer)
        assert time.monotonic() - started >= storage_bench.MACHINE_HOLD_CAP
    monkeypatch.setattr(storage_bench, "MACHINE_HOLD_CAP", 30.0)  # room for the thread on a busy host
    written = []

    def write():
        with db.transaction(run, "run-a"):
            written.append(True)

    waiter = threading.Thread(target=write, daemon=True)
    with db.transaction(machine):
        waiter.start()
        assert storage_bench.hold_until_queued(observer)
        assert not written  # it is still queued: the hold ended because of it
    waiter.join(30)
    assert written


def test_serializable_mode_cancels_a_run_for_sharing_an_index_page_with_another(pg_path, connections, monkeypatch):
    """Why the test above leaves SERIALIZABLE off. Postgres tracks what a serializable transaction read by page, not
    by row, so two runs that hold their own run locks and touch only their own rows can still cancel each other."""
    monkeypatch.setenv("OFFICE_PG_SERIALIZABLE", "1")
    one, two = connections(pg_path), connections(pg_path)
    one.execute("CREATE TABLE notes(run_id TEXT, n INTEGER)")
    one.execute("CREATE INDEX notes_by_run ON notes(run_id)")
    one.execute("INSERT INTO notes VALUES('run-a', 0), ('run-b', 0)")
    one.commit()
    with pytest.raises(sqlite3.OperationalError, match="serialization failure"):
        with db.transaction(one, "run-a"):
            one.execute("SELECT n FROM notes WHERE run_id='run-a'").fetchall()
            with db.transaction(two, "run-b"):
                two.execute("SELECT n FROM notes WHERE run_id='run-b'").fetchall()
                two.execute("INSERT INTO notes VALUES('run-b', 1)")
                one.execute("INSERT INTO notes VALUES('run-a', 1)")


def test_a_machine_wide_transaction_that_cannot_get_the_lock_stops_at_its_limit_with_nothing_written(
        pg_path, connections):
    run, machine = connections(pg_path), connections(pg_path, busy_timeout=1.5)
    insert = "INSERT INTO schema_meta(key, value) VALUES(?, 'x')"
    with db.transaction(run, "run-a"):
        with pytest.raises(db.LockBusy, match=r"gave up after 1\.\d s waiting for the machine-wide lock; "
                                              r"nothing was written"):
            with db.transaction(machine):
                machine.execute(insert, ("machine",))
        run.execute(insert, ("run",))  # the run that held it is unharmed
    assert not machine.in_transaction
    keys = {row["key"] for row in run.execute("SELECT key FROM schema_meta")}
    assert "run" in keys and "machine" not in keys
    with db.transaction(machine):
        machine.execute(insert, ("machine",))
