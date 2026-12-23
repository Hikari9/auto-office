"""A JSON value compared with a column, a literal or a parameter gives the same rows on both backends.

SQLite compares the value by its own type; Postgres gets it as text, so `pg_dialect` picks the form of the JSON
side from what it is compared with. A form it cannot translate has to raise, never answer differently.
"""
from __future__ import annotations

import itertools
import json
import sqlite3

import pytest

from office.storage import query

from tests.postgres.conftest import configure

pytestmark = pytest.mark.integration

DOCS = ('{"n": 5}', '{"n": 5.0}', '{"n": "5"}', '{"n": " 5 "}', '{"n": "abc"}', '{"n": ""}', '{"n": 6}', '{"n": 4}',
        '{"n": true}', '{"n": null}', "{}", '{"n": {"a": 1}}', '{"n": [5]}', '{"n": 5e0}', '{"n": "1e3"}', '{"n": 1000}',
        '{"n": 1e3}', '{"n": 1.50}', '{"n": 0.00001}', '{"n": 1e20}', None)
# an INTEGER and a TEXT column, with a NULL row and the texts SQLite gives the real numbers above
NUMS = ((5, "5"), (1, "one"), (1000, "abc"), (None, None), (None, "1.5"), (None, "1.0e-05"), (None, "1.0e+20"))

J = "json_extract(d.j, '$.n')"
EACH = "json_each(CASE WHEN json_valid(d.j) THEN d.j ELSE '{}' END)"
CASE = f"CASE WHEN json_valid(d.j) THEN {J} END"
PAIRS = f"SELECT d.id, k.k FROM docs d, nums k WHERE "
OPERATORS = ("=", "!=", "<", "<=", ">", ">=")


class Both(list):
    paths: list


@pytest.fixture
def both(pg_path, tmp_path, connections):
    """The same rows on SQLite and on Postgres."""
    paths = [configure(tmp_path / "lite", {"backend": "sqlite"}), pg_path]
    cons = Both(connections(path) for path in paths)
    cons.paths = paths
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


def same(cons, sql, params=(), ordered=False) -> list:
    read = (lambda con, *a: [tuple(r) for r in con.execute(*a).fetchall()]) if ordered else rows
    lite, pg = (read(con, sql, params) for con in cons)
    assert pg == lite, sql
    return lite


def same_or_refused(cons, sql, params=()) -> list:
    """The rows both give, or [] where Postgres refuses: only an order against a string that may be empty may."""
    lite, pg = cons
    expected = rows(lite, sql, params)
    try:
        found = rows(pg, sql, params)
    except sqlite3.OperationalError as exc:
        assert "json_needs_cast" in str(exc) and any(f" {op} " in sql for op in ("<", "<=", ">", ">=")), sql
        return []
    assert found == expected, sql
    return expected


def compared(left: str, other: str, source: str = "docs d, nums k"):
    """`left` and `other` under every operator, in both orders."""
    for op in OPERATORS:
        yield f"SELECT d.id, k.k FROM {source} WHERE {left} {op} {other}"
        yield f"SELECT d.id, k.k FROM {source} WHERE {other} {op} {left}"


@pytest.mark.parametrize("other, params", [
    ("k.k", ()), ("k.label", ()), ("5", ()), ("'5'", ()), ("'abc'", ()), ("?", (5,)), ("?", ("5",)), ("?", (None,)),
    ("lower(k.label)", ()), ("k.label || ''", ()), ("+k.k", ()), ("k.k + 0", ()), ("''", ()),
    ("?", ("",)),
])
def test_json_extract_compares_as_sqlite_does(both, other, params):
    found = [same_or_refused(both, sql, params) for sql in compared(J, other)]  # every one, then whether any matched
    assert any(found) or params == (None,)


@pytest.mark.parametrize("other", ["k.k", "k.label", "5", "'5'"])
def test_a_json_each_value_compares_as_sqlite_does(both, other):
    found = [same_or_refused(both, sql) for sql in compared("e.value", other, f"docs d, nums k, {EACH} e")]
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
    unfiltered = sql.split(" WHERE ")[0].replace("JOIN nums k ON", "CROSS JOIN nums k --")
    assert found and len(found) < len(rows(both[0], unfiltered)), "the case must both match and miss"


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


@pytest.mark.parametrize("sql, params", [
    ("SELECT d.id FROM docs d WHERE " + J + " IN (:x, :y)", {"x": "5", "y": "abc"}),
    ("SELECT d.id FROM docs d WHERE " + J + " IN (:x, :y)", {"x": 5, "y": 6}),
    ("SELECT d.id FROM docs d WHERE " + J + " = :x", {"x": "5"}),
    ("SELECT d.id FROM docs d WHERE " + J + " BETWEEN :lo AND :hi", {"lo": 4, "hi": 5}),
    ("SELECT d.id FROM docs d WHERE " + J + " IN (?, ?)", ("5", None)),
    ("SELECT d.id FROM docs d WHERE " + J + " IS NOT DISTINCT FROM '5'", ()),
    ("SELECT d.id FROM docs d WHERE " + J + " IS DISTINCT FROM 5", ()),
    (PAIRS + J + " = k.label", ()),
    (PAIRS + J + " = k.label AND k.k IS NULL", ()),
    ("SELECT d.id, CAST(json_extract(d.j, '$.n') AS INTEGER), CAST(json_extract(d.j, '$.n') AS REAL) FROM docs d", ()),
    ("SELECT d.id, CAST(CASE WHEN json_valid(d.j) THEN json_extract(d.j, '$.n') END AS INTEGER) FROM docs d", ()),
    ("SELECT d.id, CAST(e.value AS INTEGER) FROM docs d, " + EACH + " e", ()),
    ("SELECT d.id, json_extract(d.j, '$.n') || '' FROM docs d", ()),
    ("SELECT d.id, CAST(json_extract(d.j, '$.n') AS TEXT) FROM docs d", ()),
])
def test_parameters_and_real_numbers_give_the_same_rows(both, sql, params):
    assert same(both, sql, params)


@pytest.mark.parametrize("where", [
    f"coalesce({J}, '') = '5'",
    f"{J} = coalesce(?, '5')",
    f"{J} = (SELECT '5')",
    f"(SELECT '5') = {J}",
    f"CASE {J} WHEN '5' THEN 1 ELSE 0 END",
    f"CASE WHEN d.id > 0 THEN {J} ELSE '' END = '5'",
    f"{J} IN (label)",
    f"{J} IN (5, '5')",
    f"ifnull({J}, 0) > 4",
    f"{J} > ''",
    "(SELECT count(*) FROM (SELECT json_extract(c.j, '$.n') AS n FROM docs c) q WHERE q.n = '5') > 0",
    "(SELECT count(*) FROM (SELECT json_extract(c.j, '$.n') n FROM docs c) q WHERE n = '5') > 0",
    f"EXISTS (WITH q AS (SELECT e.value FROM docs d, {EACH} e) "
    "SELECT 1 FROM q WHERE q.value = '5')",
])
def test_a_value_handed_on_or_compared_with_the_unknown_raises(both, where):
    lite, pg = both
    sql = f"SELECT d.id FROM docs d, nums k WHERE {where}"
    params = ("5",) if "?" in where else ()
    lite.execute(sql, params).fetchall()
    with pytest.raises(sqlite3.OperationalError, match="json_needs_cast"):
        pg.execute(sql, params)


def test_setting_columns_from_json_compares_nothing(both):
    """The second `=` of a SET follows a comma, as a compared column would. Read as a comparison, it would turn a
    value that is no number into Infinity and store it in a number column without a word."""
    for con in both:
        con.execute("CREATE TABLE copies(id INTEGER PRIMARY KEY, label TEXT, other TEXT, r REAL)")
        con.execute("INSERT INTO copies VALUES(1, 'x', 'x', 0)")
        con.execute("UPDATE copies SET label='y', other=json_extract(?, '$.s') WHERE id=1", ('{"s": "abc"}',))
    lite, pg = (rows(con, "SELECT label, other, r FROM copies") for con in both)
    assert pg == lite == [("y", "abc", 0.0)]
    for sql in ("UPDATE copies SET label='z', r=json_extract(?, '$.s') WHERE id=1",
                "INSERT INTO copies(id, r) VALUES(1, 0) ON CONFLICT(id) DO UPDATE SET label='z', "
                "r=json_extract(?, '$.s')"):
        with pytest.raises(sqlite3.Error):
            both[1].execute(sql, ('{"s": "abc"}',))
        assert rows(both[1], "SELECT label, r FROM copies") == [("y", 0.0)]
    for con in both:  # the `=` of the WHERE does compare, in the same statement
        con.execute("UPDATE copies SET label='w', other=json_extract(?, '$.s') WHERE id = json_extract(?, '$.id')",
                    ('{"s": "def"}', '{"id": 1}'))
    lite, pg = (rows(con, "SELECT label, other FROM copies") for con in both)
    assert pg == lite == [("w", "def")]


@pytest.mark.parametrize("sql", [
    "SELECT id FROM docs WHERE json_extract(j, '$.n') IN (SELECT k FROM nums) ORDER BY id",
    "SELECT d.id FROM docs d JOIN nums k ON json_extract(d.j, '$.n') = k.k ORDER BY d.id",
    "SELECT count(*) FROM docs, nums WHERE json_extract(j, '$.n') = k",
])
def test_office_db_query_compares_by_the_column_types_too(both, sql):
    """`office db query` translates apart from a connection, and an outside user met `text = bigint` there."""
    lite, pg = (query.run(path, sql)["rows"] for path in both.paths)
    assert pg == lite and lite


@pytest.mark.parametrize("sql", [
    "SELECT id FROM docs ORDER BY json_extract(j, lower('$.N')), id",
    "SELECT id FROM docs ORDER BY CASE WHEN json_valid(j) THEN json_extract(j, '$.n') END, id",
    "SELECT id FROM docs ORDER BY coalesce(json_extract(j, '$.n'), '') DESC, id",
    "SELECT max(json_extract(j, '$.n')) FROM docs",
    "SELECT min(json_extract(j, '$.n')) FROM docs",
    "SELECT q.n FROM (SELECT json_extract(j, '$.n') AS n FROM docs) q ORDER BY q.n",
])
def test_sorting_a_json_value_raises_on_postgres(both, sql):
    """Sorted as text, 10 would come before 9."""
    lite, pg = both
    lite.execute(sql).fetchall()
    with pytest.raises(sqlite3.OperationalError, match="json_needs_cast"):
        pg.execute(sql)


@pytest.mark.parametrize("sql", [
    "SELECT id FROM docs ORDER BY json_extract(j, '$.n'), id",
    "SELECT d.id FROM docs d ORDER BY json_extract(d.j, '$.n') DESC, d.id",
    "SELECT id FROM docs ORDER BY json_extract(j, '$.n') ASC NULLS LAST, id DESC",
    f"SELECT d.id, e.key FROM docs d, {EACH} e ORDER BY e.value, d.id, e.key",
    f"SELECT d.id, e.key FROM docs d, {EACH} e ORDER BY e.value DESC, d.id, e.key",
    "SELECT id FROM docs ORDER BY CAST(json_extract(j, '$.n') AS REAL), id",
    "SELECT max(CAST(json_extract(j, '$.n') AS INTEGER)) FROM docs",
    "SELECT json_extract(j, '$.n') AS n FROM docs WHERE json_type(j, '$.n') IN ('integer', 'real') ORDER BY n",
])
def test_a_cast_or_a_selected_alias_sorts_the_same(both, sql):
    assert same(both, sql, ordered=True)


# A number beside the strings its string form could be taken for: chr(1) and the number, and that with the escape too.
NUMBER_AND_MARKED = ("5", "5.0", "true", "null", *(json.dumps(s) for s in (
    "5", "abc", "\x015", "\x011", "\x01\x025", "\x01abc")))
EVERY = "json_each(p.a) e, json_each(p.b) f"


@pytest.mark.parametrize("where", [
    "json_extract(p.a, '$') = json_extract(p.b, '$')",
    "json_extract(p.b, '$') = json_extract(p.a, '$')",
    "json_extract(p.a, '$') != json_extract(p.b, '$')",
    "json_extract(p.a, '$') IN (SELECT json_extract(q.b, '$') FROM pairs q WHERE q.id = p.id)",
    "json_extract(p.b, '$') IN (SELECT json_extract(q.a, '$') FROM pairs q WHERE q.id = p.id)",
    f"EXISTS (SELECT 1 FROM {EVERY} WHERE e.value = f.value)",
    f"EXISTS (SELECT 1 FROM {EVERY} WHERE f.value = e.value)",
    "json_extract(p.a, '$') IN (SELECT f.value FROM json_each(p.b) f)",
    "json_extract(p.b, '$') IN (SELECT e.value FROM json_each(p.a) e)",
])
def test_a_json_number_is_never_a_string_that_starts_with_its_mark(both, where):
    """Every ordered pair of the values, so the number and the string meet in both orders."""
    for con in both:
        con.execute("CREATE TABLE pairs(id INTEGER PRIMARY KEY, a TEXT, b TEXT)")
        for i, (a, b) in enumerate(itertools.product(NUMBER_AND_MARKED, repeat=2)):
            con.execute("INSERT INTO pairs VALUES(?,?,?)", (i, a, b))
    assert same(both, f"SELECT p.a, p.b FROM pairs p WHERE {where} ORDER BY p.id", ordered=True)


# Text that the string form of a number (chr(1) chr(1) and its digits), or of an escaped string, could be taken for.
MARKED = ("\x015", "\x011", "\x01\x015", "\x01\x025", "\x01\x0110", "\x01abc", "5", "abc", "")
# Numbers and booleans beside those strings, under one path.
MARKED_DOCS = tuple(json.dumps({"n": value}) for value in (5, 5.0, 1, 10, True, None, *MARKED))
MJ = "json_extract(m.j, '$.n')"
MEACH = "json_each(m.j) e"


@pytest.fixture
def marked(both):
    """Every document beside every label, the labels being the strings of the documents."""
    for con in both:
        con.execute("CREATE TABLE marked(id INTEGER PRIMARY KEY, j TEXT, label TEXT)")
        for i, (doc, label) in enumerate(itertools.product(MARKED_DOCS, (*MARKED, None))):
            con.execute("INSERT INTO marked VALUES(?,?,?)", (i, doc, label))
    return both


def agree(cons, side: str, other: str, source: str = "marked m", params=()) -> None:
    """`side` and `other` under every operator, in both orders; `params` are those of `other`."""
    found = [same_or_refused(cons, f"SELECT m.id FROM {source} WHERE {sql}", params)
             for op in OPERATORS for sql in (f"{side} {op} {other}", f"{other} {op} {side}")]
    assert any(found), (side, other, params)


@pytest.mark.parametrize("value", MARKED)
@pytest.mark.parametrize("side, source", [(MJ, "marked m"), ("e.value", f"marked m, {MEACH}")])
def test_text_that_starts_with_the_mark_compares_as_sqlite_does(marked, side, source, value):
    """As a parameter, as a literal and as what an expression computes."""
    agree(marked, side, "?", source, (value,))
    agree(marked, side, f"'{value}'", source)
    agree(marked, side, "? || ''", source, (value,))


@pytest.mark.parametrize("side, source", [(MJ, "marked m"), ("e.value", f"marked m, {MEACH}")])
@pytest.mark.parametrize("other", ["m.label", "lower(m.label)", "CAST(m.label AS TEXT)"])
def test_a_text_column_that_starts_with_the_mark_compares_as_sqlite_does(marked, side, source, other):
    agree(marked, side, other, source)


@pytest.mark.parametrize("where, params", [
    (f"{MJ} IN (?, ?)", ("\x015", "\x011")),
    (f"{MJ} NOT IN ('\x015', '\x01abc')", ()),
    (f"{MJ} IN (? || '', ?, NULL)", ("\x015", "5")),
    (f"{MJ} BETWEEN ? AND ?", ("\x01", "\x01z")),
    (f"{MJ} NOT BETWEEN '\x011' AND '\x015'", ()),
    (f"e.value IN (?, ?)", ("\x015", "\x01\x025")),
    (f"e.value BETWEEN ? AND ?", ("\x01\x01", "abc")),
    (f"? IN (SELECT f.value FROM json_each(m.j) f)", ("\x015",)),
    (f"'\x015' NOT IN (SELECT DISTINCT f.value FROM json_each(m.j) f)", ()),
    (f"m.label IN (SELECT f.value FROM json_each(m.j) f)", ()),
    (f"m.label NOT IN (SELECT f.value FROM json_each(m.j) f)", ()),
    (f"e.value IN (SELECT n.label FROM marked n WHERE n.id = m.id)", ()),
    (f"e.value NOT IN (SELECT n.label FROM marked n WHERE n.id = m.id)", ()),
    (f"{MJ} IN (SELECT n.label FROM marked n WHERE n.id = m.id)", ()),
    # a bound beside a JSON bound is compared with the same text, so it is escaped with it
    (f"? BETWEEN {MJ} AND m.label", ("\x015",)),
    (f"? BETWEEN m.label AND {MJ}", ("\x015",)),
    (f"{MJ} IS :x OR {MJ} = :y", {"x": "\x015", "y": "\x01abc"}),
])
def test_in_and_between_take_text_that_starts_with_the_mark(marked, where, params):
    source = f"marked m, {MEACH}" if "e.value" in where else "marked m"
    found = same(marked, f"SELECT m.id FROM {source} WHERE {where}", params)
    assert found and len(found) < len(MARKED_DOCS) * (len(MARKED) + 1)


@pytest.mark.parametrize("sql", [
    f"SELECT m.id FROM marked m ORDER BY {MJ}, m.id",
    f"SELECT m.id FROM marked m ORDER BY {MJ} DESC, m.id",
    f"SELECT m.id FROM marked m, {MEACH} ORDER BY e.value, m.id",
    f"SELECT m.id FROM marked m, {MEACH} ORDER BY e.value DESC, m.id",
])
def test_strings_that_start_with_the_mark_sort_as_on_sqlite(marked, sql):
    assert same(marked, sql, ordered=True)


@pytest.mark.parametrize("sql", [
    f"SELECT d.id FROM docs d WHERE {J} IN (SELECT '5' UNION SELECT 'abc')",
    "SELECT k FROM nums WHERE label IN (SELECT 'one' UNION SELECT json_extract(j, '$.n') FROM docs)",
])
def test_a_compound_select_with_json_raises_on_postgres(both, sql):
    """Its arms would need one form between them."""
    lite, pg = both
    lite.execute(sql).fetchall()
    with pytest.raises(sqlite3.OperationalError, match="json_needs_cast"):
        pg.execute(sql)


@pytest.mark.parametrize("where", [
    f"'5' IN ({MJ})", f"? IN ({MJ}, 'zz')", f"'5' NOT IN ({MJ})", f"'5' IN (VALUES ({MJ}))", f"lower(m.label) IN ({MJ})",
    "? IN (e.value)", "'5' IN ('zz', e.value)",
    f"? BETWEEN coalesce(m.label, '') AND {MJ}", f"? BETWEEN {MJ} AND (SELECT '5')",
    "? = (SELECT m.label WHERE 1 = 0 UNION ALL SELECT f.value FROM json_each(m.j) f)",
])
def test_a_json_value_where_no_column_gives_it_a_type_raises(marked, where):
    lite, pg = marked
    source = f"marked m, {MEACH}" if "e.value" in where else "marked m"
    sql = f"SELECT m.id FROM {source} WHERE {where}"
    params = ("5",) if "?" in where else ()
    lite.execute(sql, params).fetchall()
    with pytest.raises(sqlite3.OperationalError, match="json_needs_cast"):
        pg.execute(sql, params)


@pytest.mark.parametrize("sql, params", [
    (f"SELECT m.id FROM marked m WHERE m.label IN ({MJ})", ()),  # the column's type converts the item
    (f"SELECT m.id FROM marked m WHERE m.label IN ({MJ}, 'abc')", ()),
    (f"SELECT m.id FROM marked m, {MEACH} WHERE m.label IN (e.value)", ()),
    (f"SELECT m.id FROM marked m WHERE {MJ} IN (VALUES ('\x015'), (?))", ("abc",)),
    # byte order for both bounds, not the database's collation for the one beside the text
    (f"SELECT m.id FROM marked m WHERE ? BETWEEN {MJ} AND 'a'", ("B",)),
])
def test_an_in_list_and_a_between_bound_give_the_same_rows(marked, sql, params):
    assert same(marked, sql, params)


def test_one_case_of_each_comparison_review_found_wrong(both):
    """A case of each in one short test: the tests above hold the full set."""
    lite, pg = both
    for sql, params in (
            (f"SELECT d.id FROM docs d WHERE {J} IN (:x, :y)", {"x": 5, "y": 6}),  # named parameters in a list
            (f"SELECT d.id FROM docs d WHERE {J} IN (?, ?)", ("5", None)),  # a NULL in the list
            ("SELECT d.id, CAST(json_extract(d.j, '$.n') AS TEXT) FROM docs d", ()),  # real numbers as SQLite writes them
            (PAIRS + f"{J} = k.k", ())):  # a number column
        assert same(both, sql, params)
    same_or_refused(both, f"SELECT d.id FROM docs d WHERE {J} > ''")  # an order against the empty string
    for where in (f"{J} != ?", f"{J} > ?", "? > " + J):  # text that reads like the string form of the number 5
        assert same(both, f"SELECT d.id FROM docs d WHERE {where}", ("\x015",))
    assert not same(both, f"SELECT d.id FROM docs d WHERE {J} = ?", ("\x015",))
    handed_on = f"SELECT d.id FROM docs d WHERE coalesce({J}, '') = '5'"
    lite.execute(handed_on).fetchall()
    with pytest.raises(sqlite3.OperationalError, match="json_needs_cast"):
        pg.execute(handed_on)
    for con in both:  # the second `=` of a SET is an assignment, not a comparison
        con.execute("CREATE TABLE copies(id INTEGER PRIMARY KEY, label TEXT, other TEXT)")
        con.execute("INSERT INTO copies VALUES(1, 'x', 'x')")
        con.execute("UPDATE copies SET label='y', other=json_extract(?, '$.s') WHERE id=1", ('{"s": "abc"}',))
    assert rows(pg, "SELECT label, other FROM copies") == rows(lite, "SELECT label, other FROM copies") == [("y", "abc")]
