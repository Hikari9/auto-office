"""Twelve runs doing real Office commands on Postgres while machine-wide transactions run throughout (#1716)."""
from __future__ import annotations

import sys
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
def test_no_wait_for_another_run_or_a_machine_wide_transaction_passes_a_second(cluster, round_):
    result = storage_bench.bench("postgres", RUNS, 5.0, machine=True, cluster=cluster)
    assert (result["failed_commands"], result["gave_up"]) == (0, 0), result["failures"]
    assert result["dispatched"] == RUNS * storage_bench.TASKS
    assert result["machine_wide_done"] > 0
    assert result["waits"]["other run"]["count"] > 0 and result["waits"]["machine-wide"]["count"] > 0, result
    slow = {cause: result["waits"][cause]["max"] for cause in CAUSES if result["waits"][cause]["max"] > LIMIT}
    assert not slow, result
    assert result["slowest_statement"] <= LIMIT, result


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
