"""`office db query` on both engines."""
from __future__ import annotations

import pytest

from office.storage import query
from tests.storage.helpers import home
from tests.storage.query_contract import check_answers, check_refusals, make, query as ask

pytestmark = pytest.mark.integration

# Writes each engine spells its own way, or that pass the first-word check.
WRITES = {
    "sqlite": ["PRAGMA query_only=OFF", "ATTACH DATABASE 'x.db' AS x", "VACUUM", "SELECT load_extension('x')",
               "EXPLAIN DELETE FROM shapes"],
    "postgres": ["SELECT nextval(pg_get_serial_sequence('office.events', 'seq'))",
                 "SELECT set_config('transaction_read_only', 'off', true)",
                 "WITH x AS (DELETE FROM shapes RETURNING id) SELECT * FROM x",
                 "SELECT $$ ' $$; DELETE FROM shapes; --'", "EXPLAIN ANALYZE DELETE FROM shapes"],
}


@pytest.fixture
def database(engine):
    make(engine)
    return engine


def test_the_json_shape_of_an_answer(database):
    check_answers(database)


def test_the_json_shape_of_a_refusal_and_that_nothing_is_written(database):
    name = "postgres" if database.parent.name == "pg" else "sqlite"
    check_refusals(database, WRITES[name])
    assert not (database.parent / "x.db").exists()


def test_a_postgres_array_is_a_json_array(pg_path):
    make(pg_path)
    code, answer = ask(pg_path, "SELECT ARRAY[1, NULL] AS n, ARRAY['NaN'::float8] AS f")
    assert code == 1  # not SQLite's SQL: refused as a statement, never a traceback
    code, answer = ask(pg_path, "SELECT array_agg(n ORDER BY id) AS n, array_agg(data ORDER BY id) AS d, "
                                "array_agg(CAST('NaN' AS float8)) AS f, array_agg(current_date) AS t FROM shapes")
    assert code == 0, answer
    n, d, f, t = answer["rows"][0]
    assert n == [3, None] and d == [{"base64": "AP8="}, None] and f == ["NaN", "NaN"]
    assert len(t) == 2 and all(isinstance(x, str) for x in t)


def test_a_database_that_cannot_be_opened_exits_3():
    path = home()
    for config in (None, '{"backend": "postgres", "host": "127.0.0.1", "port": 1, "database": "d", "role": "r"}'):
        if config:
            path.with_name("storage.json").write_text(config)
        code, answer = ask(path, "SELECT 1")
        assert (code, answer["error"]["code"]) == (3, "unavailable")
    assert not path.exists()


def test_the_exit_codes_are_the_documented_ones():
    assert query.EXIT_CODES == {"query-failed": 1, "read-only": 1, "usage": 2, "unavailable": 3}
