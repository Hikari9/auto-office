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
