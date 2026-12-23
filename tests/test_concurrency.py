"""Many writers on one run and on many, a writer killed inside its transaction, and a reader that follows seq while
a lower one is still uncommitted (#1716). The database is SQLite, or Postgres under `--backend postgres`."""
from __future__ import annotations

import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from office import db, state, storage_rules  # noqa: E402

pytestmark = pytest.mark.integration

WRITERS, EACH = 8, 25


@pytest.fixture
def path(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("AUTO_OFFICE_RUNS_DB", raising=False)
    path = tmp_path / "data" / "runs.db"
    db.connect(path).close()
    return path


def emit(con, run_id: str, summary: str) -> int:
    return state.emit(con, {"id": run_id}, "test.step", summary)


def after(con, run_id: str, cursor: int) -> list[tuple[int, str]]:
    rows = con.execute("SELECT seq, summary FROM events WHERE run_id=? AND seq>? ORDER BY seq", (run_id, cursor))
    return [(row["seq"], row["summary"]) for row in rows]


def follow(path: Path, run_id: str, writing: threading.Event, seen: list) -> None:
    """Read forward from the last seq seen, as a wake or `office wait` does, until the writers are done."""
    con = db.connect(path)
    cursor = 0
    while True:
        last_pass = not writing.is_set()
        rows = after(con, run_id, cursor)
        if rows:
            seen.extend(rows)
            cursor = rows[-1][0]
        if last_pass:
            break
        time.sleep(0.001)
    con.close()


@pytest.mark.parametrize("runs", [1, WRITERS], ids=["one-run", "many-runs"])
def test_no_event_is_lost_or_reordered_and_a_follower_sees_each(path, runs):
    run_ids = [f"run-{n}" for n in range(runs)]
    failures: list[BaseException] = []
    writing = threading.Event()
    writing.set()

    def write(writer: int) -> None:
        run_id = run_ids[writer % runs]
        try:
            con = db.connect(path, busy_timeout=60)
            for step in range(EACH):
                with db.transaction(con, run_id):
                    emit(con, run_id, f"{writer}:{step}")
                    time.sleep(random.random() * 0.004)  # others reach their insert while this one is uncommitted
            con.close()
        except BaseException as exc:  # reported by the test, not lost with the thread
            failures.append(exc)

    seen: dict[str, list] = {run_id: [] for run_id in run_ids}
    followers = [threading.Thread(target=follow, args=(path, run_id, writing, seen[run_id])) for run_id in run_ids]
    writers = [threading.Thread(target=write, args=(n,)) for n in range(WRITERS)]
    for thread in followers + writers:
        thread.start()
    for thread in writers:
        thread.join(120)
    writing.clear()
    for thread in followers:
        thread.join(30)
    assert not failures, failures

    con = db.connect(path)
    written = 0
    for number, run_id in enumerate(run_ids):
        stored = after(con, run_id, 0)
        assert seen[run_id] == stored, f"the follower of {run_id} missed or reordered events"
        for writer in range(number, WRITERS, runs):
            steps = [int(s.split(":")[1]) for _, s in stored if s.startswith(f"{writer}:")]
            assert steps == list(range(EACH))
        written += len(stored)
    assert written == WRITERS * EACH


_KILLED = """
import sys, time
from office import db, state, storage_rules
con = db.connect(sys.argv[1], busy_timeout=30)
with db.transaction(con, "run-a"):
    state.emit(con, {"id": "run-a"}, "test.step", "committed before")
with db.transaction(con, "run-a", rules=(storage_rules.QUEUE,)):
    for step in range(3):
        state.emit(con, {"id": "run-a"}, "test.step", f"never committed {step}")
    print("inside", flush=True)
    time.sleep(120)
"""


def test_a_writer_killed_inside_its_transaction_leaves_nothing_and_holds_nothing(path):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    child = subprocess.Popen([sys.executable, "-c", _KILLED, str(path)], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "inside", child.stderr.read()
        other = db.connect(path, busy_timeout=0.3)
        with pytest.raises(db.LockBusy), db.transaction(other, "run-a"):  # it does hold the run
            pass
        other.close()
    finally:
        child.kill()
        child.wait(30)
    con = db.connect(path, busy_timeout=10)
    started = time.monotonic()
    with db.transaction(con, "run-a", rules=(storage_rules.QUEUE,)):
        emit(con, "run-a", "committed after")
    assert time.monotonic() - started < 5
    assert [summary for _, summary in after(con, "run-a", 0)] == ["committed before", "committed after"]
    assert db.integrity_check(con) == ["ok"]


def test_the_web_poller_shows_an_event_committed_after_a_higher_seq(path, tmp_path):
    """Two runs write; the one that took the lower seq commits last. A reader that only asked for a seq above the
    newest it had would never show it."""
    from office.web.service import MACHINE_EVENTS, Service
    service = Service(path, tmp_path / "state", host_probe=lambda: {}, config=lambda: {}).start()
    inserted, release = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def write(lock_run: str, summary: str, pause: bool) -> None:
        try:
            con = db.connect(path, busy_timeout=60)
            with db.transaction(con, lock_run):
                emit(con, MACHINE_EVENTS, summary)
                if pause:
                    inserted.set()
                    assert release.wait(60)
            con.close()
        except BaseException as exc:
            failures.append(exc)

    def shown() -> set[str]:
        service.poll()
        return {notice["summary"] for notice in service.snapshot()["scalars"]["orchestrator_notices"]}

    late = threading.Thread(target=write, args=("run-late", "late", True))
    early = threading.Thread(target=write, args=("run-early", "early", False))
    try:
        late.start()
        assert inserted.wait(30)
        early.start()
        early.join(1)  # it commits now where runs write at once, and waits where there is one writer
        assert "late" not in shown()
        release.set()
        late.join(30)
        early.join(30)
        assert not failures, failures
        assert shown() >= {"late", "early"}
        con = db.connect(path)
        seq = {summary: seq for seq, summary in after(con, MACHINE_EVENTS, 0)}
        assert seq["late"] < seq["early"]
    finally:
        release.set()
        service.close()
