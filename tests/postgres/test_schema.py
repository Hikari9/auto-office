"""The Postgres schema holds what the SQLite schema holds, is migrated additively, and first opens may race."""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.postgres.conftest import configure
from office import db
from office.storage import pg_dialect, schema

pytestmark = pytest.mark.integration

SRC = str(Path(__file__).resolve().parents[2] / "src")


def _lazy_tables(con) -> None:
    """The tables callers create on first use, through the same translated DDL."""
    from office import economics, route_learning, route_override, routing, scoring
    scoring.ensure_trust_schema(con)
    routing.ensure_override_schema(con)
    route_learning.ensure_schema(con)
    con.execute("CREATE TABLE IF NOT EXISTS route_cooldown_resets(route TEXT PRIMARY KEY)")
    route_override.ensure_schema(con)
    economics.ensure_schema(con)


def _default(value):
    if value is None:
        return None
    return re.sub(r"::[a-z ]+$", "", str(value)).strip("'")


def _sqlite_shape(path: Path) -> dict:
    con = sqlite3.connect(path)
    types = {"TEXT": "text", "INTEGER": "bigint", "REAL": "double precision", "BLOB": "bytea"}
    shape = {}
    names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name<>'sqlite_sequence'")]
    for table in names:
        info = con.execute(f"PRAGMA table_info({table})").fetchall()
        key = tuple(r[1] for r in sorted(info, key=lambda r: r[5]) if r[5])
        unique, indexes = set(), {}
        for _, name, is_unique, origin, partial in con.execute(f"PRAGMA index_list({table})"):
            columns = tuple(r[2] for r in con.execute(f"PRAGMA index_info({name})"))
            if origin == "u":
                unique.add(columns)
            elif origin == "c":
                indexes[name] = (columns, bool(is_unique), bool(partial))
        ddl = con.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
        shape[table] = {
            "columns": {r[1]: (types[r[2]], bool(r[3]) or r[1] in key, _default(r[4])) for r in info},
            "key": key, "unique": unique, "checks": len(re.findall(r"\bCHECK\s*\(", ddl)), "indexes": indexes,
            "triggers": {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,))},
        }
    con.close()
    return shape


def _pg_shape(cluster, database: str) -> dict:
    with cluster.admin(database) as con:
        def rows(sql, *params):
            return con.execute(sql, params).fetchall()

        shape = {}
        for (table,) in rows("SELECT tablename FROM pg_tables WHERE schemaname='office'"):
            columns = {name: (kind, nullable == "NO", _default(default)) for name, kind, nullable, default in rows(
                "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
                "WHERE table_schema='office' AND table_name=%s", table) if name != pg_dialect.ROWID}
            # an AUTOINCREMENT column is an identity column here, never a default
            constraints = rows(
                "SELECT c.contype, ARRAY(SELECT a.attname::text FROM unnest(c.conkey) WITH ORDINALITY k(n, i) "
                "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.n ORDER BY k.i) "
                "FROM pg_constraint c WHERE c.conrelid=%s::regclass", f"office.{table}")
            indexes = {name: (tuple(cols), unique, partial) for name, unique, partial, cols in rows(
                "SELECT i.relname, x.indisunique, x.indpred IS NOT NULL, ARRAY(SELECT a.attname::text "
                "FROM unnest(x.indkey) WITH ORDINALITY k(n, o) JOIN pg_attribute a ON a.attrelid=x.indrelid "
                "AND a.attnum=k.n ORDER BY k.o) FROM pg_index x JOIN pg_class i ON i.oid=x.indexrelid "
                "WHERE x.indrelid=%s::regclass AND NOT EXISTS (SELECT 1 FROM pg_constraint c "
                "WHERE c.conindid=x.indexrelid)", f"office.{table}")}
            shape[table] = {
                "columns": columns,
                "key": next((tuple(cols) for kind, cols in constraints if kind == "p"), ()),
                "unique": {tuple(cols) for kind, cols in constraints if kind == "u" and cols != [pg_dialect.ROWID]},
                "checks": sum(kind == "c" for kind, _ in constraints),
                "indexes": indexes,
                "triggers": {r[0] for r in rows(
                    "SELECT tgname FROM pg_trigger WHERE tgrelid=%s::regclass AND NOT tgisinternal",
                    f"office.{table}")},
            }
        return shape


def test_the_schema_matches_sqlite(cluster, tmp_path, connections):
    lite = configure(tmp_path / "sqlite", {"backend": "sqlite"})
    database = cluster.create_database()
    postgres = configure(tmp_path / "pg", cluster.config(database))
    for path in (lite, postgres):
        _lazy_tables(connections(path))
    expected, found = _sqlite_shape(lite), _pg_shape(cluster, database)
    assert len(expected) > 45
    assert sorted(found) == sorted(expected)
    for table in expected:
        assert found[table] == expected[table], table
    assert any(i[2] for t in found.values() for i in t["indexes"].values())  # a partial index was compared
    assert sum(len(t["triggers"]) for t in found.values()) == 6


def test_catalog_helpers_answer_as_on_sqlite(engine, connections):
    con = connections(engine)
    assert {"runs", "outbox", "events"} <= db.table_names(con)
    columns = db.column_names(con, "runs")
    assert {"id", "status", "office_version", "landing_json"} <= columns and pg_dialect.ROWID not in columns
    assert db.column_names(con, "no_such_table") == set()
    assert {"runs_repo", "route_probe_inflight"} <= db.index_names(con)
    assert db.index_names(con, "outbox") >= {"outbox_run"} and "runs_repo" not in db.index_names(con, "outbox")
    assert not db.missing_columns(con)
    assert db.integrity_check(con) == ["ok"]


def test_an_older_database_is_migrated_additively(cluster, tmp_path, connections):
    database = cluster.create_database()
    path = configure(tmp_path / "pg", cluster.config(database))
    con = connections(path)
    con.execute("INSERT INTO runs(id, goal) VALUES('r1', 'kept')")
    con.execute("CREATE TABLE IF NOT EXISTS extra_from_a_newer_release(x TEXT)")
    with cluster.admin(database) as admin:
        for statement in ("ALTER TABLE office.runs DROP COLUMN landing_json",
                          "DROP TABLE office.visual_refs",
                          "DROP INDEX office.route_probe_run",
                          "DROP TRIGGER route_discovery_no_update ON office.route_discovery_events",
                          "DROP FUNCTION office.instr(text, text)",
                          "UPDATE office.schema_meta SET value='99' WHERE key='office_schema'"):
            admin.execute(statement)
    assert db._drifted(con)
    con = connections(path)
    assert not db._drifted(con)
    assert "landing_json" in db.column_names(con, "runs")
    assert {"visual_refs", "extra_from_a_newer_release"} <= db.table_names(con)
    assert "route_probe_run" in db.index_names(con)
    row = con.execute("SELECT goal, instr(goal, 'p') AS at FROM runs WHERE id='r1'").fetchone()
    assert tuple(row) == ("kept", 3)
    assert db._schema_version(con) == 99  # a stamp a newer runtime wrote is never lowered


def test_a_plain_connection_can_create_a_table_in_a_new_database(engine):
    plain = db.connect_plain(engine)
    try:
        plain.execute("CREATE TABLE IF NOT EXISTS early(x TEXT)")
        plain.execute("INSERT INTO early VALUES('a')")
        plain.commit()
        assert [tuple(r) for r in plain.execute("SELECT * FROM early")] == [("a",)]
    finally:
        plain.close()


def test_a_budgeted_connection_leaves_the_migration_to_the_next_open(pg_path, connections):
    con = connections(pg_path, busy_timeout=5)
    assert db.table_names(con) == set()
    assert "runs" in db.table_names(connections(pg_path))


def test_concurrent_first_opens_all_succeed(cluster, tmp_path):
    path = configure(tmp_path / "pg", cluster.config(cluster.create_database()))
    script = ("import sys, time; from office import db; "
              "time.sleep(max(0.0, float(sys.argv[2]) - time.time())); "
              "con = db.connect(sys.argv[1]); assert not db._drifted(con); "
              "con.execute(\"INSERT INTO schema_meta(key, value) VALUES(?, '1')\", (sys.argv[3],))")
    import time
    start = str(time.time() + 1.0)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([SRC, os.environ.get("PYTHONPATH", "")])}
    procs = [subprocess.Popen([sys.executable, "-c", script, str(path), start, f"opener-{i}"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for i in range(8)]
    results = [(p.communicate(timeout=60)[0], p.returncode) for p in procs]
    assert all(code == 0 for _, code in results), results
    con = db.connect(path)
    assert con.execute("SELECT COUNT(*) FROM schema_meta WHERE key LIKE 'opener-%'").fetchone()[0] == 8
    con.close()
