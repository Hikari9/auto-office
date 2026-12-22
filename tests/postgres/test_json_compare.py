"""A JSON value compared with a column, a literal or a parameter gives the same rows on both backends.

SQLite compares the value by its own type; Postgres gets it as text, so `pg_dialect` picks the form of the JSON
side from what it is compared with. A form it cannot translate has to raise, never answer differently.
"""
from __future__ import annotations

import sqlite3

import pytest

from tests.postgres.conftest import configure

pytestmark = pytest.mark.integration

DOCS = ('{"n": 5}', '{"n": 5.0}', '{"n": "5"}', '{"n": " 5 "}', '{"n": "abc"}', '{"n": ""}', '{"n": 6}', '{"n": 4}',
        '{"n": true}', '{"n": null}', "{}", '{"n": {"a": 1}}', '{"n": [5]}', '{"n": 5e0}', '{"n": "1e3"}', '{"n": 1000}',
        '{"n": 1e3}', None)
NUMS = ((5, "5"), (1, "one"), (1000, "abc"), (None, None))  # an INTEGER and a TEXT column, with a NULL row

J = "json_extract(d.j, '$.n')"
EACH = "json_each(CASE WHEN json_valid(d.j) THEN d.j ELSE '{}' END)"
CASE = f"CASE WHEN json_valid(d.j) THEN {J} END"
PAIRS = f"SELECT d.id, k.k FROM docs d, nums k WHERE "
OPERATORS = ("=", "!=", "<", "<=", ">", ">=")


@pytest.fixture
def both(pg_path, tmp_path, connections):
    """The same rows on SQLite and on Postgres."""
    cons = [connections(configure(tmp_path / "lite", {"backend": "sqlite"})), connections(pg_path)]
    for con in cons:
        con.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, j TEXT)")
        con.execute("CREATE TABLE nums(k INTEGER, label TEXT)")
        for i, doc in enumerate(DOCS, 1):
            con.execute("INSERT INTO docs VALUES(?,?)", (i, doc))
        for row in NUMS:
            con.execute("INSERT INTO nums VALUES(?,?)", row)
    return cons


def rows(con, sql, params=()) -> list:
    return sorted((tuple(r) for r in con.execute(sql, params).fetchall()), key=repr)


def same(cons, sql, params=()) -> list:
    lite, pg = (rows(con, sql, params) for con in cons)
    assert pg == lite, sql
    return lite


def compared(left: str, other: str, source: str = "docs d, nums k"):
    """`left` and `other` under every operator, in both orders."""
    for op in OPERATORS:
        yield f"SELECT d.id, k.k FROM {source} WHERE {left} {op} {other}"
        yield f"SELECT d.id, k.k FROM {source} WHERE {other} {op} {left}"


@pytest.mark.parametrize("other, params", [
    ("k.k", ()), ("k.label", ()), ("5", ()), ("'5'", ()), ("'abc'", ()), ("?", (5,)), ("?", ("5",)),
])
def test_json_extract_compares_as_sqlite_does(both, other, params):
    found = [same(both, sql, params) for sql in compared(J, other)]
    assert any(found)


@pytest.mark.parametrize("other", ["k.k", "k.label", "5", "'5'"])
def test_a_json_each_value_compares_as_sqlite_does(both, other):
    found = [same(both, sql) for sql in compared("e.value", other, f"docs d, nums k, {EACH} e")]
    assert any(found)


@pytest.mark.parametrize("sql", [
    f"SELECT d.id FROM docs d WHERE {J} IN (SELECT k FROM nums)",
    f"SELECT d.id FROM docs d WHERE {J} NOT IN (SELECT k FROM nums WHERE k IS NOT NULL)",
    f"SELECT d.id FROM docs d WHERE {J} IN (SELECT label FROM nums)",
    "SELECT k FROM nums WHERE k IN (SELECT json_extract(j, '$.n') FROM docs)",
    f"SELECT d.id, k.k FROM docs d JOIN nums k ON {J} = k.k",
    "SELECT d.id, k.k FROM docs d JOIN nums k ON k.k = json_extract(d.j, '$.n')",
    "SELECT id, k FROM docs, nums WHERE json_extract(j, '$.n') = k",
    PAIRS + f"({J}) = k.k",
    PAIRS + f"{CASE} = k.k",
    PAIRS + f"CAST({J} AS INTEGER) = k.k",
    f"SELECT d.id FROM docs d WHERE CAST({J} AS INTEGER) IN (SELECT k FROM nums)",
    PAIRS + f"{J} BETWEEN k.k AND k.k",
    f"SELECT d.id FROM docs d WHERE {J} BETWEEN 1 AND 10",
    f"SELECT d.id FROM docs d WHERE {J} IN (5, 6)",
    f"SELECT d.id FROM docs d WHERE {J} NOT IN ('5', 'abc')",
    f"SELECT d.id, o.id FROM docs d, docs o WHERE {J} = json_extract(o.j, '$.n')",
    f"SELECT d.id FROM docs d WHERE {J} IS '5'",
    f"SELECT d.id FROM docs d WHERE {J} IS NOT 5",
    f"SELECT d.id FROM docs d WHERE {J} < 'B'",  # byte order, not the database's collation
    f"SELECT d.id FROM docs d WHERE {J} < '{{'",
    "SELECT json_extract(j, '$.n'), CAST(json_extract(j, '$.n') AS TEXT) FROM docs WHERE id < 12",
    "SELECT k FROM nums WHERE k IN (SELECT value FROM json_each('[5, \"1000\", \"x\"]'))",
    "SELECT label FROM nums WHERE label IN (SELECT value FROM json_each('[5, \"one\"]'))",
])
def test_other_forms_give_the_same_rows(both, sql):
    found = same(both, sql)
    everything = rows(both[0], "SELECT id FROM docs")
    assert found and found != everything, "the case must both match and miss"


@pytest.mark.parametrize("value", [5, "5", "abc", 4.0, None])
def test_a_guarded_json_extract_compares_with_a_parameter(both, value):
    same(both, f"SELECT d.id FROM docs d WHERE {CASE} = ?", (value,))


def test_the_expected_rows_for_a_number_column(both):
    """Pinned, so that both backends agreeing on a wrong answer still fails: number-like text counts."""
    assert [r[0] for r in same(both, "SELECT d.id FROM docs d WHERE " + J + " IN (SELECT k FROM nums WHERE k=5)")] \
        == [1, 14, 2, 3, 4]


@pytest.mark.parametrize("where", [
    f"{J} BETWEEN k.k AND 10",  # SQLite converts for each bound on its own
    f"{J} BETWEEN '1' AND k.label",
    f"{J} < json_extract(d.j, '$.n')",  # the order of two JSON values depends on both types
])
def test_a_form_with_no_translation_raises_on_postgres(both, where):
    lite, pg = both
    lite.execute(PAIRS + where).fetchall()
    with pytest.raises(sqlite3.OperationalError, match="json_needs_cast"):
        pg.execute(PAIRS + where)


def test_the_cast_form_works_for_what_has_no_translation(both):
    number = f"CAST({J} AS INTEGER)"
    assert same(both, PAIRS + f"{number} BETWEEN k.k AND 10")
    assert same(both, f"SELECT d.id FROM docs d, docs o WHERE {number} < CAST(json_extract(o.j, '$.n') AS INTEGER)")
