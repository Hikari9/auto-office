"""The same SQL and the same expected answers on SQLite and on Postgres."""
from __future__ import annotations

import sqlite3

import pytest

from office import db

pytestmark = pytest.mark.integration

_ROWS = [("b", "B side", 2, None), ("a", "a side", 10, "x"), ("c", "É side", None, "y"), ("d", "é_%", 5, "X")]


@pytest.fixture
def con(engine, connections):
    con = connections(engine)
    con.execute("CREATE TABLE IF NOT EXISTS things(id TEXT PRIMARY KEY, label TEXT, n INTEGER, tag TEXT)")
    for row in _ROWS:
        con.execute("INSERT INTO things VALUES (?,?,?,?)", row)
    return con


def ids(con, tail: str, params=()) -> list[str]:
    return [row[0] for row in con.execute(f"SELECT id FROM things {tail}", params)]


def test_placeholders_and_literal_percent_signs(con):
    row = con.execute("SELECT ? AS a, '?' AS b, '100%' AS c, '%s' AS d, ? AS e FROM things LIMIT ?",
                      ("it's", "50% off \\ %s", 1)).fetchone()
    assert tuple(row) == ("it's", "?", "100%", "%s", "50% off \\ %s")
    assert con.execute("SELECT '100%'").fetchone()[0] == "100%"


@pytest.mark.parametrize("tail,params,expected", [
    ("WHERE label LIKE ?", ("A SIDE",), ["a"]),
    ("WHERE label LIKE 'é side'", (), []),                       # only ASCII folds
    ("WHERE label LIKE 'É SIDE'", (), ["c"]),
    ("WHERE label LIKE ?", ("é\\_%",), []),                    # no default escape character
    ("WHERE label LIKE 'é!_!%' ESCAPE '!'", (), ["d"]),
    ("WHERE label NOT LIKE '%side%' AND n > 0", (), ["d"]),
    ("WHERE id LIKE ? || '%'", ("B",), ["b"]),
    ("WHERE tag IS ?", (None,), ["b"]),
    ("WHERE tag IS ?", ("x",), ["a"]),
    ("WHERE tag IS NOT ? ORDER BY id", ("x",), ["b", "c", "d"]),
    ("WHERE tag IS NOT NULL ORDER BY id", (), ["a", "c", "d"]),
    ("WHERE tag == 'y'", (), ["c"]),
    ("ORDER BY n", (), ["c", "b", "d", "a"]),                    # NULL first ascending
    ("ORDER BY n DESC", (), ["a", "d", "b", "c"]),
    ("ORDER BY tag, id", (), ["b", "d", "a", "c"]),              # NULL, then code point order
    ("ORDER BY label", (), ["b", "a", "c", "d"]),
    ("ORDER BY rowid", (), ["b", "a", "c", "d"]),
    ("GROUP BY id, n ORDER BY MIN(n), id", (), ["c", "b", "d", "a"]),
    ("WHERE id IN (SELECT id FROM things ORDER BY coalesce(n, 0) DESC LIMIT 1)", (), ["a"]),
    ("WHERE label LIKE lower(?) AND n > 0", ("A SIDE",), ["a"]),
    ("ORDER BY rowid DESC LIMIT 2", (), ["d", "c"]),
    ("AS t WHERE t.rowid > (SELECT rowid FROM things WHERE id='a') ORDER BY t.rowid", (), ["c", "d"]),
])
def test_where_and_order(con, tail, params, expected):
    assert ids(con, tail, params) == expected


def test_rowid_is_selectable_and_star_does_not_show_it(con):
    first, second = con.execute("SELECT rowid, * FROM things ORDER BY rowid LIMIT 2").fetchall()
    assert first.keys() == ["rowid", "id", "label", "n", "tag"]
    assert second["rowid"] == first["rowid"] + 1
    assert con.execute("SELECT * FROM things").fetchone().keys() == ["id", "label", "n", "tag"]
    assert con.execute("SELECT rowid AS _rowid, * FROM things").fetchone().keys()[0] == "_rowid"


def test_named_parameters_and_the_empty_list(con):
    row = con.execute("SELECT id, :text, '10:30' FROM things WHERE n=:n AND id=:id", {"n": 10, "id": "a", "text": "5%"})
    assert tuple(row.fetchone()) == ("a", "5%", "10:30")
    assert ids(con, "WHERE id IN ()") == []
    assert ids(con, "WHERE id NOT IN () AND n = 10") == ["a"]


def test_casts_to_a_number_take_what_sqlite_takes(con):
    row = con.execute("SELECT CAST(n > 5 AS INTEGER), CAST(NOT n > 5 AS INTEGER), CAST(-2.7 AS INTEGER), "
                      "CAST(' 12abc' AS INTEGER), CAST('x' AS INTEGER), CAST(NULL AS INTEGER), CAST(? AS INTEGER), "
                      "CAST(n > 5 AS REAL), CAST('2.5x' AS REAL), CAST(n AS REAL) FROM things WHERE id='a'", (7,))
    assert tuple(row.fetchone()) == (1, 0, -2, 12, 0, None, 7, 1.0, 2.5, 10.0)


def test_row_access_by_name_index_and_unpacking(con):
    row = con.execute("SELECT id, n AS Total FROM things WHERE id='a'").fetchone()
    assert (row["id"], row["ID"], row["total"], row[1], len(row)) == ("a", "a", 10, 10, 2)
    assert dict(row) == {"id": "a", "Total": 10}
    key, total = row
    assert (key, total) == ("a", 10) == tuple(row)
    with pytest.raises(IndexError):
        row["missing"]


def test_large_integers_floats_and_aggregates(con):
    big = 2 ** 63 - 1
    con.execute("UPDATE things SET n=? WHERE id='a'", (big,))
    con.execute("UPDATE things SET n=? WHERE id='b'", (-(2 ** 63),))
    assert [r[0] for r in con.execute("SELECT n FROM things WHERE id IN ('a','b') ORDER BY id")] == [big, -(2 ** 63)]
    with pytest.raises(OverflowError):
        con.execute("UPDATE things SET n=? WHERE id='a'", (2 ** 63,))
    total, average, count = con.execute("SELECT SUM(n), AVG(n), COUNT(*) FROM things WHERE id IN ('c','d')").fetchone()
    assert (total, average, count) == (5, 5.0, 2)
    assert type(total) is int and type(average) is float
    assert con.execute("SELECT CAST('5000000000' AS INTEGER)").fetchone()[0] == 5_000_000_000


def test_python_booleans_are_the_integers_0_and_1(con):
    con.execute("UPDATE things SET n=? WHERE id='a'", (True,))
    assert ids(con, "WHERE n=?", (True,)) == ["a"]
    row = con.execute("SELECT n, tag IS NULL, n > ?, EXISTS(SELECT 1 FROM things) FROM things WHERE id='a'",
                      (False,)).fetchone()
    assert tuple(row) == (1, 0, 1, 1)
    assert all(type(value) is int for value in row)


def test_json_on_valid_documents(con):
    doc = '{"s":"text","n":7,"f":1.5,"t":true,"z":null,"o":{"b":1,"a":[1,2]},"ids":["a","d"]}'
    con.execute("UPDATE things SET tag=? WHERE id='a'", (doc,))

    def one(sql, *params):
        return con.execute(f"SELECT {sql} FROM things WHERE id='a'", params).fetchone()[0]

    for path, value in [("$.s", "text"), ("$.n", 7), ("$.f", 1.5), ("$.t", 1), ("$.z", None), ("$.missing", None),
                        ("$.o", '{"b":1,"a":[1,2]}'), ("$.o.a[1]", 2)]:
        found = one(f"json_extract(tag, '{path}') AS v")
        assert (found, type(found)) == (value, type(value)), path
    for path, value in [("$.s", "text"), ("$.n", 7), ("$.t", 1), ("$.f", 1.5)]:
        assert ids(con, f"WHERE id='a' AND json_extract(tag, '{path}') = ?", (value,)) == ["a"], path
    assert ids(con, "WHERE id='a' AND json_extract(tag, '$.n') > ?", (6,)) == ["a"]
    assert ids(con, "WHERE id='a' AND json_extract(tag, '$.s') IN ('text','other')") == ["a"]
    assert one("json_valid(tag)") == 1
    assert one("json_type(tag, '$.n') || json_type(tag, '$.s') || json_type(tag, '$.o')") == "integertextobject"
    assert [tuple(r) for r in con.execute(
        "SELECT j.value, j.type FROM things t, json_each(t.tag, '$.ids') j WHERE t.id='a' ORDER BY j.value")] == \
        [("a", "text"), ("d", "text")]
    assert ids(con, "WHERE EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(tag) THEN tag ELSE '{}' END, "
                    "'$.ids') WHERE value = things.id) ") == ["a"]


@pytest.mark.parametrize("sql", [
    "SELECT json_extract('not json', '$.a')",
    "SELECT json_extract(?, '$.a')",
    "SELECT * FROM json_each('{')",
    "SELECT json_type('nope')",
])
def test_json_functions_on_invalid_json_raise(con, sql):
    with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
        con.execute(sql, ("{bad",) if "?" in sql else ()).fetchall()


def test_json_valid_on_invalid_and_null(con):
    row = con.execute("SELECT json_valid('not json'), json_valid(''), json_valid(NULL), json_valid('[1]'), "
                      "CASE WHEN json_valid('x') THEN json_extract('x', '$.a') END").fetchone()
    assert tuple(row) == (0, 0, None, 1, None)


def test_instr_and_group_concat(con):
    row = con.execute("SELECT instr(label, 'side'), instr(label, 'zz'), instr(tag, 'x') FROM things WHERE id='a'")
    assert tuple(row.fetchone()) == (3, 0, 1)
    joined = con.execute("SELECT group_concat(id, ', ') FROM things WHERE n > 0").fetchone()[0]
    assert sorted(joined.split(", ")) == ["a", "b", "d"]
    assert con.execute("SELECT group_concat(tag) FROM things WHERE id='b'").fetchone()[0] is None
    assert con.execute("SELECT group_concat('A' || n) FROM things WHERE id='a'").fetchone()[0] == "A10"


def test_a_column_needs_no_type(con):
    con.execute("CREATE TABLE IF NOT EXISTS loose(x, y NOT NULL)")
    con.execute("INSERT INTO loose VALUES('a', 'b')")
    assert tuple(con.execute("SELECT * FROM loose").fetchone()) == ("a", "b")


def test_rowcount_lastrowid_and_upsert(con):
    assert con.execute("UPDATE things SET tag='z' WHERE n > 0").rowcount == 3
    assert con.execute("DELETE FROM things WHERE id='nope'").rowcount == 0
    inserted = con.execute("INSERT INTO things(id) VALUES('e') ON CONFLICT(id) DO NOTHING")
    assert inserted.rowcount == 1
    assert inserted.lastrowid == con.execute("SELECT rowid FROM things WHERE id='e'").fetchone()[0]
    assert con.execute("INSERT INTO things(id) VALUES('e') ON CONFLICT(id) DO NOTHING").rowcount == 0
    before = con.execute("SELECT rowid FROM things WHERE id='e'").fetchone()[0]
    con.execute("INSERT INTO things(id, n) VALUES('e', 3) ON CONFLICT(id) DO UPDATE SET n=excluded.n")
    assert tuple(con.execute("SELECT rowid, n FROM things WHERE id='e'").fetchone()) == (before, 3)
    assert con.executemany("UPDATE things SET n=? WHERE id=?", [(1, "a"), (2, "b")]).rowcount == 2
    con.execute("INSERT INTO things(id, n, tag) VALUES('a', 5, 'new') ON CONFLICT(id) DO UPDATE SET "
                "n=n+excluded.n, tag=COALESCE(excluded.tag, tag), label=label || '!' WHERE n < ?", (100,))
    assert tuple(con.execute("SELECT n, tag, label FROM things WHERE id='a'").fetchone()) == (6, "new", "a side!")
    cur = con.execute("INSERT INTO events(run_id,kind,audience,summary,office_version,created_at) "
                      "VALUES('r','k','a','s','v','t')")
    assert cur.lastrowid == con.execute("SELECT seq FROM events").fetchone()[0] == 1


def test_a_caught_constraint_error_leaves_the_transaction_usable(con):
    with db.transaction(con, "r1"):
        con.execute("UPDATE things SET n=100 WHERE id='a'")
        with pytest.raises(sqlite3.IntegrityError, match=r"UNIQUE constraint failed: things\.id"):
            con.execute("INSERT INTO things(id) VALUES('a')")
        with pytest.raises(sqlite3.OperationalError, match="no such table: nowhere"):
            con.execute("SELECT * FROM nowhere")
        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            con.execute("SELECT bogus FROM things")
        con.execute("UPDATE things SET tag='after' WHERE id='a'")
    assert tuple(con.execute("SELECT n, tag FROM things WHERE id='a'").fetchone()) == (100, "after")


def test_driver_errors_are_the_sqlite3_classes(con):
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed: events.run_id"):
        con.execute("INSERT INTO events(kind,audience,summary,office_version,created_at) VALUES('k','a','s','v','t')")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        con.execute("INSERT INTO route_probes(key, result) VALUES('k', 'maybe')")
    with pytest.raises(sqlite3.ProgrammingError):
        con.execute("SELECT ?, ?", (1,))
    with pytest.raises(sqlite3.Error):
        con.execute("SELECT ?", ([1],))
    with pytest.raises(sqlite3.OperationalError):
        con.execute("SELEC 1")


def test_a_failed_statement_outside_a_transaction_leaves_nothing_open(con):
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO things(id) VALUES('a')")
    assert not con.in_transaction
    with db.transaction(con):
        con.execute("UPDATE things SET n=0")


def test_append_only_and_foreign_key_triggers(con):
    con.execute("INSERT INTO hydrogen_trial_opportunities(id,run_id,task_id,selected_route,experimental,created_at) "
                "VALUES('h1','r','t','x',1,'now')")
    for sql in ("UPDATE hydrogen_trial_opportunities SET experimental=0",
                "DELETE FROM hydrogen_trial_opportunities"):
        with pytest.raises(sqlite3.IntegrityError, match="hydrogen trial opportunities are append-only"):
            con.execute(sql)
    with pytest.raises(sqlite3.IntegrityError, match="finding references an unrecorded dispatch"):
        con.execute("INSERT INTO findings(id, run_id, dispatch_id) VALUES('f','r','ghost')")
    con.execute("INSERT INTO findings(id, dispatch_id) VALUES('f3', 'ghost')")  # a v3 row is not checked
    event = ("INSERT INTO route_discovery_events(id,attempt_id,kind,origin,policy_digest,policy_version,probe_key,"
             "fingerprint_json,candidate_route,reason,probe_freshness,allocation_json,created_at) "
             "VALUES(?,?,?,'job','d','v','k','{}','r','why','none','{}','now')")
    con.execute(event, ("e1", "at", "trial-accepted"))
    con.execute(event, ("e2", "at", "probe-result"))
    for row in (("e1", "other", "probe-result"), ("e3", "at", "trial-rejected")):
        with pytest.raises(sqlite3.IntegrityError, match="route discovery events are append-only"):
            con.execute(event, row)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        con.execute("DELETE FROM route_discovery_events")


def test_manual_transactions_and_savepoints(con):
    con.execute("BEGIN IMMEDIATE")
    con.execute("UPDATE things SET n=1 WHERE id='a'")
    con.execute("SAVEPOINT mine")
    con.execute("UPDATE things SET n=2 WHERE id='a'")
    con.execute("ROLLBACK TO mine")
    con.execute("RELEASE mine")
    assert con.in_transaction
    con.execute("COMMIT")
    assert not con.in_transaction and ids(con, "WHERE n=1") == ["a"]
    con.execute("SAVEPOINT alone")  # outside a transaction it starts one
    con.execute("UPDATE things SET n=3 WHERE id='a'")
    assert con.in_transaction
    con.execute("RELEASE alone")
    assert not con.in_transaction and ids(con, "WHERE n=3") == ["a"]
    con.execute("BEGIN")
    assert ids(con, "WHERE n=3") == ["a"]
    con.execute("ROLLBACK")
    with pytest.raises(sqlite3.OperationalError, match="no transaction"):
        con.execute("COMMIT")


def test_plain_connections_keep_the_implicit_transaction(engine, con):
    plain = db.connect_plain(engine)
    other = db.connect_plain(engine)
    try:
        plain.execute("UPDATE things SET n=42 WHERE id='a'")
        assert plain.in_transaction
        assert other.execute("SELECT n FROM things WHERE id='a'").fetchone()[0] == 10
        plain.commit()
        assert other.execute("SELECT n FROM things WHERE id='a'").fetchone()[0] == 42
        plain.execute("UPDATE things SET n=43 WHERE id='a'")
        plain.rollback()
        assert other.execute("SELECT n FROM things WHERE id='a'").fetchone()[0] == 42
    finally:
        plain.close()
        other.close()


def test_a_readonly_connection_cannot_write(engine, con):
    ro = db.connect_readonly(engine)
    try:
        assert ro.execute("SELECT COUNT(*) FROM things").fetchone()[0] == 4
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ro.execute("UPDATE things SET n=0")
    finally:
        ro.close()
    assert ids(con, "WHERE n=0") == []
