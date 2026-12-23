"""route_audit indexes and disclosure_json retention (#1486 F3)."""
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from office import adaptive, db, inspect_cmd, plan_view, route_learning, route_probe  # noqa: E402

NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
# candidates.py's per-run explored count is outside this module; the drift test below pins its text.
CANDIDATES_SQL = "SELECT COUNT(*) FROM route_audit WHERE run_id=? AND role=? AND explored=1"
QUERIES = {
    "recent_exploration": (route_learning.RECENT_EXPLORATION_SQL, ("executor", 20)),
    "rolling": (route_probe.ROLLING_AUDIT_SQL, (20,)),
    "explored_count": (CANDIDATES_SQL, ("run1", "executor")),
}


def _con(tmp_path):
    con = db.connect(tmp_path / "runs.db")
    route_learning.ensure_schema(con)
    return con


def _big_audit(i: int) -> dict:
    return {"task_id": f"T{i}", "role": "executor", "phase": "dispatch", "decision_hash": f"h{i}",
            "planner": {"primary": "codex/x"}, "slate": [{"route": f"r{j}", "reason": "x" * 200} for j in range(60)],
            "evidence": {"rows": ["y" * 100] * 80}}


def _insert(con, i, *, age_days, role="executor", phase="dispatch", run="run1", disclosure=None, explored=0):
    created = (NOW - timedelta(days=age_days, seconds=-i)).isoformat(timespec="microseconds")
    con.execute("INSERT INTO route_audit(id, run_id, task_id, role, phase, plan_version, decision_hash, policy_version, "
                "learner_version, seed, primary_route, dispatched_route, explored, disclosure_json, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"RA{i:05d}", run, f"T{i}", role, phase, 3, f"h{i}", "pv", "lv", "seed", "codex/x", "codex/y", explored,
                 json.dumps(disclosure if disclosure is not None else _big_audit(i), sort_keys=True), created))


def _plan(con, sql, args):
    return " | ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql, args))


@pytest.mark.parametrize("name", sorted(QUERIES))
def test_named_queries_use_an_index_not_a_table_scan(tmp_path, name):
    con = _con(tmp_path)
    for i in range(30):
        _insert(con, i, age_days=1)
    sql, args = QUERIES[name]
    plan = _plan(con, sql, args)
    assert "USING" in plan and "INDEX" in plan, plan
    assert not re.search(r"SCAN (TABLE )?route_audit(?! USING)", plan), plan


def test_without_the_migration_the_same_queries_scan(tmp_path):
    """The assertion above is not vacuous: the pre-migration table plans a scan."""
    con = sqlite3.connect(tmp_path / "bare.db")
    con.execute("CREATE TABLE route_audit(id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT, role TEXT, phase TEXT NOT NULL, "
                "plan_version INTEGER, decision_hash TEXT, policy_version TEXT, learner_version TEXT, seed TEXT, "
                "primary_route TEXT, dispatched_route TEXT, explored INTEGER, disclosure_json TEXT NOT NULL, "
                "created_at TEXT NOT NULL)")
    for name, (sql, args) in QUERIES.items():
        assert re.search(r"SCAN (TABLE )?route_audit", _plan(con, sql, args)), name


def test_candidates_query_text_is_still_the_one_the_index_serves():
    text = (ROOT / "src" / "office" / "candidates.py").read_text()
    assert CANDIDATES_SQL in re.sub(r'"\s*\n\s*"', "", text)


def test_ensure_schema_is_idempotent_and_indexes_old_databases(tmp_path):
    con = sqlite3.connect(tmp_path / "old.db")
    con.execute("CREATE TABLE route_audit(id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT, role TEXT, phase TEXT NOT NULL, "
                "plan_version INTEGER, decision_hash TEXT, policy_version TEXT, learner_version TEXT, seed TEXT, "
                "primary_route TEXT, dispatched_route TEXT, explored INTEGER, disclosure_json TEXT NOT NULL, "
                "created_at TEXT NOT NULL)")
    con.execute("INSERT INTO route_audit(id, phase, disclosure_json, created_at) VALUES('a','plan','{}','2026-01-01')")
    con.commit()  # ensure_schema builds indexes only outside a transaction
    for _ in range(3):
        route_learning.ensure_schema(con)
    cols = {tuple(r[2] for r in con.execute(f"PRAGMA index_info({name})"))
            for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='route_audit' "
                                       "AND name LIKE 'route_audit_%'")}
    assert ("role", "phase", "created_at") in cols and ("run_id", "role") in cols
    assert con.execute("SELECT COUNT(*) FROM route_audit").fetchone()[0] == 1


def _old_db_with_rows(path):
    """An existing runs.db: route_audit rows, none of the three indexes."""
    con = db.connect(path)
    route_learning.ensure_schema(con)
    for i in range(5):
        _insert(con, i, age_days=1)
    for name in ("route_audit_role_phase_created", "route_audit_run_role", "route_audit_created"):
        con.execute(f"DROP INDEX {name}")
    assert route_learning.audit_indexes_missing(con)
    con.close()


def _audit_index_names(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'route_audit_%'")}


def test_ensure_schema_inside_a_transaction_builds_no_index_on_an_existing_db(tmp_path):
    path = tmp_path / "runs.db"
    _old_db_with_rows(path)
    raw = sqlite3.connect(path, isolation_level=None)  # not db.connect: that would run the migration
    raw.execute("BEGIN IMMEDIATE")
    route_learning.ensure_schema(raw)
    assert route_learning.ensure_audit_indexes(raw) is False
    assert _audit_index_names(raw) == set()
    raw.execute("COMMIT")
    assert _audit_index_names(raw) == set()


def test_db_connect_builds_the_indexes_once_outside_any_transaction(tmp_path):
    path = tmp_path / "runs.db"
    _old_db_with_rows(path)
    con = db.connect(path)
    assert not con.in_transaction
    assert _audit_index_names(con) >= {"route_audit_role_phase_created", "route_audit_run_role", "route_audit_created"}
    assert route_learning.ensure_audit_indexes(con) is False  # second pass is a no-op
    for name, (sql, args) in QUERIES.items():
        plan = _plan(con, sql, args)
        assert "USING" in plan and "INDEX" in plan, (name, plan)


def test_a_locked_database_postpones_the_build_instead_of_raising(tmp_path):
    path = tmp_path / "runs.db"
    _old_db_with_rows(path)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")  # e.g. another process is building the same indexes
    try:
        con = sqlite3.connect(path, isolation_level=None, timeout=0.2)
        con.execute("PRAGMA busy_timeout=200")
        assert not con.in_transaction and route_learning.audit_indexes_missing(con)
        assert route_learning.ensure_audit_indexes(con) is False
        assert _audit_index_names(con) == set()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert route_learning.ensure_audit_indexes(con) is True  # a later connect retries and builds
    assert not route_learning.audit_indexes_missing(con)


class _BudgetedConnection(sqlite3.Connection):
    """Stands in for db.connect(busy_timeout=...), which sets lock_deadline on the connection."""
    lock_deadline = None


def test_a_budgeted_connection_never_builds_the_indexes(tmp_path):
    path = tmp_path / "runs.db"
    _old_db_with_rows(path)
    con = sqlite3.connect(path, isolation_level=None, factory=_BudgetedConnection)
    con.lock_deadline = 12345.0
    assert route_learning.audit_indexes_missing(con)
    assert route_learning.ensure_audit_indexes(con) is False
    route_learning.ensure_schema(con)
    assert _audit_index_names(con) == set()
    con.lock_deadline = None  # the same connection without a budget does build them
    assert route_learning.ensure_audit_indexes(con) is True
    assert not route_learning.audit_indexes_missing(con)


def test_ensure_schema_indexes_a_table_it_just_created_even_inside_a_transaction(tmp_path):
    con = db.connect(tmp_path / "runs.db")
    assert not route_learning._has_table(con, "route_audit")
    con.execute("BEGIN IMMEDIATE")
    route_learning.ensure_schema(con)
    con.execute("COMMIT")
    assert not route_learning.audit_indexes_missing(con)


def test_compaction_shrinks_old_rows_keeps_every_decision_column_and_leaves_recent_rows_alone(tmp_path):
    con = _con(tmp_path)
    for i in range(10):
        _insert(con, i, age_days=30, explored=i % 2)
    for i in range(10, 15):
        _insert(con, i, age_days=2)
    columns = "id, run_id, task_id, role, phase, plan_version, decision_hash, policy_version, learner_version, seed, " \
              "primary_route, dispatched_route, explored, created_at"
    before = con.execute(f"SELECT {columns} FROM route_audit ORDER BY id").fetchall()
    recent = {r[0]: r[1] for r in con.execute("SELECT id, disclosure_json FROM route_audit WHERE id >= 'RA00010'")}
    old_bytes = con.execute("SELECT SUM(LENGTH(disclosure_json)) FROM route_audit WHERE id < 'RA00010'").fetchone()[0]

    with db.transaction(con):
        step = route_learning.compact_route_audit(con, now=NOW, batch=100)
    assert step["compacted"] == 10 and step["done"] is True

    assert con.execute(f"SELECT {columns} FROM route_audit ORDER BY id").fetchall() == before
    assert {r[0]: r[1] for r in con.execute("SELECT id, disclosure_json FROM route_audit WHERE id >= 'RA00010'")} == recent
    new_bytes = con.execute("SELECT SUM(LENGTH(disclosure_json)) FROM route_audit WHERE id < 'RA00010'").fetchone()[0]
    assert new_bytes < old_bytes / 10
    row = json.loads(con.execute("SELECT disclosure_json FROM route_audit WHERE id='RA00003'").fetchone()[0])
    assert row["task_id"] == "T3" and row["decision_hash"] == "h3" and row["planner"] == {"primary": "codex/x"}
    assert "slate" not in row and "slate" in row["compacted"]["dropped"] and row["compacted"]["original_bytes"] > 4096


def test_compaction_is_idempotent_and_small_or_foreign_disclosures_are_untouched(tmp_path):
    con = _con(tmp_path)
    _insert(con, 0, age_days=30)
    _insert(con, 1, age_days=30, disclosure={"task_id": "T1", "tiny": True})
    con.execute("UPDATE route_audit SET disclosure_json='not json' || ? WHERE id='RA00001'", ("x" * 5000,))
    route_learning.compact_route_audit_all(con, now=NOW, days=14)
    snapshot = con.execute("SELECT id, disclosure_json FROM route_audit ORDER BY id").fetchall()
    again = route_learning.compact_route_audit_all(con, now=NOW, days=14)
    assert again["compacted"] == 0
    assert con.execute("SELECT id, disclosure_json FROM route_audit ORDER BY id").fetchall() == snapshot
    assert snapshot[1][1].startswith("not json")


def test_batches_are_small_transactions_and_resume_from_the_watermark(tmp_path):
    con = _con(tmp_path)
    for i in range(25):
        _insert(con, i, age_days=30)
    con.commit()
    other = db.connect(tmp_path / "runs.db")
    seen = []
    real = db.transaction

    def watching(c, *a, **k):
        seen.append(c.execute("SELECT COUNT(*) FROM route_audit WHERE LENGTH(disclosure_json) > 4096").fetchone()[0])
        # between batches the write lock is free: another writer gets in at once
        other.execute("PRAGMA busy_timeout=0")
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        return real(c, *a, **k)

    db_transaction = db.transaction
    db.transaction = watching
    try:
        out = route_learning.compact_route_audit_all(con, days=14, batch=10, now=NOW)
    finally:
        db.transaction = db_transaction
    assert out == {"scanned": 25, "compacted": 25, "batches": 3, "done": True, "enabled": True}
    assert seen == [25, 15, 5]
    assert route_learning.compact_route_audit_all(con, days=14, batch=10)["scanned"] == 0


def test_compaction_query_walks_the_created_at_index(tmp_path):
    con = _con(tmp_path)
    for i in range(5):
        _insert(con, i, age_days=30)
    plan = _plan(con, "SELECT rowid, created_at, disclosure_json FROM route_audit WHERE created_at < ? AND "
                      "(created_at, rowid) > (?, ?) ORDER BY created_at, rowid LIMIT ?", ("z", "", 0, 10))
    assert "route_audit_created" in plan and "TEMP B-TREE" not in plan, plan


def test_retention_window_is_configurable_and_can_be_switched_off(tmp_path, monkeypatch):
    con = _con(tmp_path)
    _insert(con, 0, age_days=5)
    monkeypatch.setenv(route_learning.AUDIT_RETENTION_ENV, "3")
    with db.transaction(con):
        assert route_learning.compact_route_audit(con, now=NOW)["compacted"] == 1
    _insert(con, 1, age_days=5)
    monkeypatch.setenv(route_learning.AUDIT_RETENTION_ENV, "off")
    with db.transaction(con):
        assert route_learning.compact_route_audit(con, now=NOW) == {"scanned": 0, "compacted": 0, "done": True,
                                                                     "enabled": False}
    assert route_learning.maybe_compact_route_audit(con, now=NOW) is None
    monkeypatch.setenv(route_learning.AUDIT_RETENTION_ENV, "garbage")
    assert route_learning.audit_retention_days() == route_learning.AUDIT_RETENTION_DAYS == 14.0
    assert route_learning.audit_retention_days(2) == 2.0


def test_record_audit_schedules_one_batch_per_interval_and_never_fails_routing(tmp_path):
    con = _con(tmp_path)
    for i in range(300):
        _insert(con, i, age_days=30)
    run = {"id": "run1"}
    t0 = datetime.now(timezone.utc)
    with db.transaction(con):
        plan_view.record_audit(con, run, {"task_id": "T9", "role": "executor", "phase": "dispatch"}, plan_version=1)
    left = lambda: con.execute("SELECT COUNT(*) FROM route_audit WHERE LENGTH(disclosure_json) > 4096").fetchone()[0]  # noqa: E731
    assert left() == 300 - route_learning.AUDIT_COMPACT_BATCH
    with db.transaction(con):  # inside the interval: nothing more
        plan_view.record_audit(con, run, {"task_id": "T9", "role": "executor", "phase": "dispatch"}, plan_version=1)
    assert left() == 300 - route_learning.AUDIT_COMPACT_BATCH
    stamp = datetime.fromisoformat(con.execute("SELECT last_run_at FROM route_audit_retention").fetchone()[0])
    assert stamp >= t0
    con.execute("UPDATE route_audit_retention SET last_run_at=?",
                ((stamp - timedelta(seconds=route_learning.AUDIT_COMPACT_INTERVAL_S + 1)).isoformat(),))
    with db.transaction(con):
        plan_view.record_audit(con, run, {"task_id": "T9", "role": "executor", "phase": "dispatch"}, plan_version=1)
    assert left() == 300 - 2 * route_learning.AUDIT_COMPACT_BATCH
    # a failing sweep never raises into the routing write
    con.execute("DROP TABLE route_audit_retention")
    con.execute("CREATE TABLE route_audit_retention(id INTEGER)")
    with db.transaction(con):
        plan_view.record_audit(con, run, {"task_id": "T9", "role": "executor", "phase": "dispatch"}, plan_version=1)


def test_query_results_are_the_same_with_and_without_indexes_and_compaction(tmp_path):
    con = _con(tmp_path)
    for i in range(40):
        _insert(con, i, age_days=40 - i, role="executor" if i % 3 else "worker", phase="dispatch" if i % 2 else "plan",
                explored=int(i % 5 == 0))
    results = lambda: {name: con.execute(sql, args).fetchall() for name, (sql, args) in QUERIES.items()}  # noqa: E731
    indexed = results()
    for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'route_audit_%'").fetchall():
        con.execute(f"DROP INDEX {name}")
    assert results() == indexed
    route_learning.ensure_schema(con)
    route_learning.compact_route_audit_all(con, days=0, batch=7, now=NOW)
    assert results() == indexed
    assert route_learning.recent_exploration(con, "executor") == [bool(r[0]) for r in reversed(indexed["recent_exploration"])]


def test_readers_of_a_compacted_row_degrade_to_absent_fields_not_errors(tmp_path):
    """inspect route and the slate renderer read old rows with .get(); a dropped key is just absent."""
    con = _con(tmp_path)
    audit = {**_big_audit(1), "policy_version": "pv", "learner_version": "lv",
             "candidates": [{"route": f"r{j}", "rank": j + 1, "reason": "z" * 300} for j in range(40)]}
    _insert(con, 1, age_days=30, disclosure=audit)
    with db.transaction(con):
        route_learning.compact_route_audit(con, now=NOW)
    compact = json.loads(con.execute("SELECT disclosure_json FROM route_audit").fetchone()[0])
    assert "candidates" not in compact and compact["policy_version"] == "pv"
    assert adaptive.slate_for(compact, compact.get("planner") or {}) == []
    assert inspect_cmd._matrix(compact)[1].startswith("evidence (pv, lv")
