"""scripts/storage_bench.py: each wait is put down to what held the lock, and a small SQLite round runs."""
from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import storage_bench  # noqa: E402


def held(pid, run, asked, got, released, *, rules=(), machine=False):
    return {"pid": pid, "run": run, "rules": list(rules), "machine": machine, "asked": asked, "held": got,
            "released": released}


@pytest.mark.parametrize("holder, waiter, cause", [
    (held(1, "a", 0, 0, 2), held(2, "a", 1, 2, 3), "same run"),
    (held(1, "a", 0, 0, 2, rules=["queue"]), held(2, "b", 1, 2, 3, rules=["queue"]), "other run"),
    (held(1, None, 0, 0, 2, machine=True), held(2, "b", 1, 2, 3), "machine-wide"),
    (held(1, "a", 0, 0, 2, rules=["queue"]), held(2, "b", 1, 2, 3, rules=["trial-limits"]), "unattributed"),
    (held(1, "a", 0, 0, 2), held(2, None, 1, 2, 3, machine=True), "of a machine-wide transaction"),
    (held(2, "a", 0, 0, 2), held(2, "b", 1, 2, 3), "unattributed"),  # a process does not wait for itself
])
def test_a_wait_is_put_down_to_what_held_a_conflicting_lock(holder, waiter, cause):
    holder = {**holder, "asked": 0, "held": 0}
    waits = storage_bench.analyse([holder, waiter], "postgres")["waits"]
    assert {name: found["count"] for name, found in waits.items() if found["count"]} == {cause: 1}
    assert waits[cause]["max"] == 1


def test_one_writer_makes_every_other_transaction_a_possible_holder():
    pair = [held(1, "a", 0, 0, 2), held(2, "b", 1, 2, 3)]
    assert storage_bench.analyse(pair, "sqlite")["waits"]["other run"]["count"] == 1
    assert storage_bench.analyse(pair, "postgres")["waits"]["unattributed"]["count"] == 1


def test_an_acquisition_that_did_not_wait_is_not_a_wait_and_giving_up_is_counted():
    result = storage_bench.analyse([held(1, "a", 0, 0.0005, 1), held(2, "a", 0.2, None, 0.9)], "postgres")
    assert result["gave_up"] == 1
    assert sum(found["count"] for found in result["waits"].values()) == 1 and result["waits"]["same run"]["count"] == 1


def test_outside_a_source_checkout_it_says_what_it_needs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(storage_bench, "FAKE_AGENT", tmp_path / "fake_agent.py")
    with pytest.raises(SystemExit) as stopped:
        storage_bench.main(["--runs", "2"])
    assert stopped.value.code == 2 and "source checkout" in capsys.readouterr().err


@pytest.mark.integration
@pytest.mark.skipif(sys.platform == "win32", reason="the fake harnesses of the bench are shebang scripts")
def test_a_round_on_sqlite_drives_two_runs_through_dispatch():
    result = storage_bench.bench("sqlite", 2, 1.0, machine=True)
    assert (result["failed_commands"], result["gave_up"]) == (0, 0), result["failures"]
    assert result["dispatched"] == 2 * storage_bench.TASKS
    assert result["machine_wide_done"] > 0 and result["transactions"] > result["dispatched"]
    text = storage_bench.render(result)
    assert "sqlite, 2 runs" in text and "wait other run" in text


@pytest.mark.integration
@pytest.mark.skipif(sys.platform == "win32", reason="the fake harnesses of the bench are shebang scripts")
def test_machine_wide_transactions_run_until_the_last_run_ends(monkeypatch):
    entries, analyse = [], storage_bench.analyse
    monkeypatch.setattr(storage_bench, "analyse",
                        lambda found, backend: entries.extend(found) or analyse(found, backend))
    storage_bench.bench("sqlite", 1, 0.0, machine=True)  # no time asked for: the run's writes outlast it
    movers = {e["pid"] for e in entries if "machine_wide" in e}
    workers = {e["pid"] for e in entries if "commands" in e}

    def last_release(pids):
        return max((e["released"] for e in entries if "released" in e and e["pid"] in pids), default=0.0)

    assert last_release(movers) > last_release(workers) > 0
    first = min(e["asked"] for e in entries if "released" in e and e["pid"] in workers)
    during = [e for e in entries if "released" in e and e["pid"] in movers
              and first < e["released"] < last_release(workers)]
    assert len(during) >= 3  # over and over while the run writes, not only at its two ends


def test_the_machine_process_ends_when_its_stdin_closes(tmp_path, monkeypatch):
    """What a bench() that dies leaves behind: a closed pipe, so no process is orphaned."""
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO("go\n"))
    monkeypatch.setattr(storage_bench, "_watch", lambda log: None)
    storage_bench.machine_wide(tmp_path)
    assert (tmp_path / "waits-machine.jsonl").read_text(encoding="utf-8").count('"machine_wide"') == 1
