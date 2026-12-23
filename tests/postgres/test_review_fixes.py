"""Regression tests for the self-review of the Postgres backend. New modules are imported inside the tests."""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from office import db


def rows(con, sql, params=()):
    return [tuple(r) for r in con.execute(sql, params).fetchall()]


def test_a_schema_lock_that_times_out_is_a_sqlite_error_and_keeps_the_transaction(pg_path, connections):
    first, second = connections(pg_path), connections(pg_path)
    first.execute("CREATE TABLE marks(name TEXT)")
    with db.transaction(first, run_id="a"):
        first.execute("CREATE TABLE made_by_a(x TEXT)")
        with db.try_transaction(second, 1.0, run_id="b"):
            second.execute("INSERT INTO marks VALUES('kept')")
            with pytest.raises(sqlite3.OperationalError):
                second.execute("CREATE TABLE made_by_b(x TEXT)")
    assert rows(second, "SELECT name FROM marks") == [("kept",)]


def test_a_connection_lost_during_commit_does_not_claim_nothing_was_committed(pg_path, connections, monkeypatch):
    import psycopg

    con = connections(pg_path)
    con.execute("CREATE TABLE marks(name TEXT)")
    real = con._pg.execute

    def commit_then_cut(sql, *args, **kwargs):
        result = real(sql, *args, **kwargs)
        if sql == "COMMIT":
            con._pg.close()
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        return result

    monkeypatch.setattr(con._pg, "execute", commit_then_cut)
    with pytest.raises(sqlite3.OperationalError, match="may or may not have committed"):
        with db.transaction(con):
            con.execute("INSERT INTO marks VALUES('there')")
    assert rows(con, "SELECT name FROM marks") == [("there",)]


def test_a_bounded_wait_also_bounds_the_wait_for_a_row(pg_path, connections):
    first, second = connections(pg_path), connections(pg_path)
    first.execute("CREATE TABLE counters(id TEXT PRIMARY KEY, n INTEGER)")
    first.execute("INSERT INTO counters VALUES('a', 0)")
    with db.transaction(first, run_id="a"):
        first.execute("UPDATE counters SET n=1 WHERE id='a'")
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            with db.try_transaction(second, 0.4, run_id="b"):
                second.execute("UPDATE counters SET n=2 WHERE id='a'")
        assert time.monotonic() - started < 5


@pytest.mark.parametrize("where, params", [
    ("json_extract(j, '$.n') = 1", ()), ("1 = json_extract(j, '$.n')", ()), ("? = json_extract(j, '$.n')", (1,)),
    ("json_extract(j, '$.n') > -1", ()), ("json_extract(j, '$.n') IN (1, 2)", ()),
    ("json_extract(j, '$.n') NOT IN (?, ?)", (5, 6)), ("json_extract(j, '$.n') BETWEEN 0 AND 3", ()),
])
def test_a_json_number_compares_with_a_number_however_it_is_written(engine, connections, where, params):
    con = connections(engine)
    con.execute("CREATE TABLE docs(j TEXT)")
    con.execute("INSERT INTO docs VALUES(?)", ('{"n": 1}',))
    assert len(rows(con, f"SELECT j FROM docs WHERE {where}", params)) == 1


def test_like_takes_its_escape_clause_right_after_the_pattern(engine, connections):
    con = connections(engine)
    con.execute("CREATE TABLE names(name TEXT)")
    con.execute("INSERT INTO names VALUES('apple')")
    con.execute("INSERT INTO names VALUES('berry')")
    assert rows(con, "SELECT name LIKE 'a%' x FROM names ORDER BY name") == [(1,), (0,)]
    assert rows(con, "SELECT name FROM names ORDER BY name LIKE ? DESC, name", ("b%",)) == [("berry",), ("apple",)]
    assert rows(con, "SELECT l.name FROM names l JOIN names r ON l.name LIKE r.name || '%' "
                     "LEFT JOIN names z ON z.name = l.name ORDER BY 1") == [("apple",), ("berry",)]


def test_ids_written_out_are_not_handed_out_again(engine, connections):
    con = connections(engine)
    con.execute("CREATE TABLE seqs(seq INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)")
    con.execute("INSERT INTO seqs(seq, name) VALUES(?, 'one')", (1,))
    con.execute("INSERT INTO seqs(name) VALUES('two')")
    con.execute("INSERT INTO seqs VALUES(?, 'ten')", (10,))
    con.execute("INSERT INTO seqs(name) VALUES('eleven')")
    assert rows(con, "SELECT seq, name FROM seqs ORDER BY seq") == [(1, "one"), (2, "two"), (10, "ten"), (11, "eleven")]
    con.execute("CREATE TABLE copied(name TEXT)")
    con.execute("INSERT INTO copied(rowid, name) VALUES(?, 'moved')", (5,))
    con.execute("INSERT INTO copied(name) VALUES('next')")
    assert rows(con, "SELECT rowid, name FROM copied ORDER BY rowid") == [(5, "moved"), (6, "next")]


def test_copying_every_column_does_not_copy_rowids(engine, connections):
    con = connections(engine)
    con.execute("CREATE TABLE source(name TEXT)")
    con.execute("CREATE TABLE target(name TEXT)")
    con.execute("INSERT INTO source VALUES('a')")
    con.execute("INSERT INTO target VALUES('b')")
    con.execute("INSERT INTO target SELECT * FROM source")
    assert rows(con, "SELECT name FROM target ORDER BY rowid") == [("b",), ("a",)]


def test_text_with_a_nul_character_can_be_stored(engine, connections):
    con = connections(engine)
    con.execute("CREATE TABLE notes(body TEXT)")
    con.execute("INSERT INTO notes VALUES(?)", ("a\x00b",))
    assert rows(con, "SELECT body FROM notes")[0][0] in ("a\x00b", "a\N{REPLACEMENT CHARACTER}b")


def test_text_sorts_byte_by_byte_whatever_the_database_collation(engine, connections):
    con = connections(engine)
    con.execute("CREATE TABLE words(w TEXT)")
    for word in ("b", "B", "a", "A"):
        con.execute("INSERT INTO words VALUES(?)", (word,))
    assert rows(con, "SELECT w FROM words ORDER BY w") == [("A",), ("B",), ("a",), ("b",)]


def test_the_partial_unique_indexes_refuse_a_duplicate_only_inside_their_predicate(engine, connections):
    con = connections(engine)
    reserve = "INSERT INTO route_probe_reservations(id, probe_key, status) VALUES(?, 'k', ?)"
    for ident, status in (("1", "completed"), ("2", "completed"), ("3", "reserved")):
        con.execute(reserve, (ident, status))
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(reserve, ("4", "reserved"))
    record = ("INSERT INTO route_discovery_events(id, attempt_id, kind, origin, policy_digest, policy_version, "
              "probe_key, fingerprint_json, candidate_route, reason, probe_freshness, allocation_json, created_at) "
              "VALUES(?, 'att', ?, 'job', 'd', 'v', 'k', '{}', 'r', 'why', 'none', '{}', 't')")
    for ident, kind in (("e1", "trial-launched"), ("e2", "trial-launched"), ("e3", "trial-accepted")):
        con.execute(record, (ident, kind))
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(record, ("e4", "trial-rejected"))


def test_rowid_keeps_its_name_in_returning_and_through_a_subquery(engine, connections):
    con = connections(engine)
    con.execute("CREATE TABLE names(name TEXT)")
    assert con.execute("INSERT INTO names VALUES('a') RETURNING rowid").fetchone()["rowid"] == 1
    assert rows(con, "SELECT q.rowid FROM (SELECT rowid FROM names) q") == [(1,)]


def test_a_bracketed_json_valid_and_a_path_from_the_end(engine, connections):
    con = connections(engine)
    con.execute("CREATE TABLE docs(j TEXT)")
    con.execute("INSERT INTO docs VALUES(?)", ('{"a": [1, 2]}',))
    assert rows(con, "SELECT json_extract(j, '$.a[#-1]') FROM docs WHERE (json_valid(j))") == [(2,)]


def test_a_write_that_cannot_lock_leaves_the_plain_transaction_open(pg_path, connections):
    first, second = connections(pg_path), connections(pg_path, busy_timeout=0.5)
    first.execute("CREATE TABLE marks(name TEXT)")
    with db.transaction(first):
        second.execute("BEGIN")
        with pytest.raises(sqlite3.OperationalError):
            second.execute("INSERT INTO marks VALUES('x')")
        assert second.in_transaction
        second.execute("ROLLBACK")


def test_a_column_rolled_back_is_forgotten(pg_path, connections):
    con = connections(pg_path)
    con.execute("CREATE TABLE marks(name TEXT)")
    with db.transaction(con):
        con.execute("SAVEPOINT s")
        con.execute("ALTER TABLE marks ADD COLUMN extra TEXT")
        con.execute("INSERT INTO marks VALUES('a', 'b')")
        con.execute("ROLLBACK TO s")
        con.execute("INSERT INTO marks VALUES('c')")
    assert rows(con, "SELECT * FROM marks") == [("c",)]


def test_threads_sharing_one_connection_do_not_break_its_statements(pg_path):
    with db.connect(pg_path) as setup:
        setup.execute("CREATE TABLE counters(n INTEGER)")
        setup.execute("INSERT INTO counters VALUES(0)")
    shared = db.connect_plain(pg_path, isolation_level=None, check_same_thread=False)
    failures = []

    def bump():
        try:
            for _ in range(25):
                shared.execute("UPDATE counters SET n = n + 1")
        except sqlite3.Error as exc:
            failures.append(str(exc))

    workers = [threading.Thread(target=bump) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    try:
        assert not failures and rows(shared, "SELECT n FROM counters") == [(100,)]
    finally:
        shared.close()
