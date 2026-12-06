"""The runs.db write lock holder: who holds the lock and since when.

db.transaction writes a holder record right after its BEGIN IMMEDIATE succeeds and removes it before COMMIT
and before ROLLBACK, while it still holds the lock. So at most one record exists per database, and a record
never outlives its holder's transaction unless the process died inside it. The record says who held the lock.
Only the probe says whether the lock is held now.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from office import paths, portable

ARGV_LIMIT = 300


def record_path(db_path: Path) -> Path:
    """The record file for one database: one per resolved database path, under the state home."""
    digest = hashlib.sha256(str(Path(db_path).resolve()).encode("utf-8")).hexdigest()[:16]
    return paths.state_home() / f"runs-db-lock-{digest}.json"


def attach(db_path: Path) -> Path | None:
    """The record path for a connection, with its directory made. None when the state home is unusable: the
    holder then goes unrecorded and the transaction still runs."""
    record = record_path(db_path)
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return record


def begin(record: Path | None) -> None:
    """Record this process as the holder: one small write. A failed write is ignored."""
    if record is None:
        return
    payload = json.dumps({"pid": os.getpid(), "argv": " ".join(sys.argv)[:ARGV_LIMIT], "started_at": time.time()})
    try:
        record.write_text(payload, encoding="utf-8")
    except OSError:
        pass


def end(record: Path | None) -> None:
    """Remove the record. Called while the write lock is still held, so no other holder's record can be removed."""
    if record is None:
        return
    try:
        record.unlink()
    except OSError:
        pass


def probe(db_path: Path) -> str:
    """'held' or 'free' for the write lock of an existing database, 'missing' when there is no file.

    BEGIN IMMEDIATE with no busy wait, then ROLLBACK: the probe takes and gives back the write lock and writes
    nothing. The file is opened only if it exists, so a probe never creates a database."""
    db = Path(db_path).resolve()
    if not db.is_file():
        return "missing"
    con = sqlite3.connect(f"{db.as_uri()}?mode=rw", uri=True, timeout=0, isolation_level=None)
    try:
        try:
            con.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                return "held"
            raise
        con.execute("ROLLBACK")
        return "free"
    finally:
        con.close()


def _read(record: Path) -> dict | None:
    """The record, or None when it is absent or malformed. A write cut short, or a value no pid or epoch can hold,
    reads as absent."""
    try:
        rec = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    pid, started = rec.get("pid"), rec.get("started_at")
    if type(pid) is not int or not 0 < pid < 2**31 or type(started) not in (int, float) or not 0 <= started < 2.5e11:
        return None
    return rec


def _alive(pid: int) -> bool:
    """Not dead: portable.pid_exists is False only for a process that is gone. Never os.kill(pid, 0) directly: on
    native Windows that call terminates the process."""
    return portable.pid_exists(pid) is not False


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def inspect(db_path: Path | None = None, *, now: float | None = None) -> dict:
    """The lock state and its holder. `holder` and `held_seconds` are set only while the lock is held and the
    record names a live process. A record that names a dead pid, or any record while the lock is free, is
    `stale_record`: reported, never counted as the holder."""
    db = Path(db_path or paths.runs_db()).resolve()
    now = time.time() if now is None else now
    lock = probe(db)
    rec = _read(record_path(db))
    holder = held_seconds = stale = None
    if rec is not None:
        pid = rec["pid"]
        summary = {"pid": pid, "argv": str(rec.get("argv", "")), "started_at": _iso(rec["started_at"])}
        if lock == "held" and _alive(pid):
            holder = summary
            held_seconds = max(0.0, now - rec["started_at"])
        else:
            stale = {**summary, "reason": "pid not running" if lock == "held" else "lock not held"}
    return {"database": str(db), "lock": lock, "holder": holder, "held_seconds": held_seconds, "stale_record": stale}
