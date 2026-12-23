"""The pinned shape of `office db query --json`. Outside tools rely on it: change it only on purpose."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from office import db
from tests.storage import helpers

ROWS = "SELECT id, n, big, ratio, label, data FROM shapes ORDER BY id"


def make(path: Path) -> None:
    con = db.connect(path)
    with db.transaction(con):
        con.execute("CREATE TABLE shapes(id INTEGER PRIMARY KEY, n INTEGER, big INTEGER, ratio REAL, label TEXT, "
                    "data BLOB)")
        con.execute("INSERT INTO shapes VALUES(1, 3, 9007199254740993, 2.5, 'é \"q\" %', ?)", (b"\x00\xff",))
        con.execute("INSERT INTO shapes VALUES(2, NULL, NULL, NULL, NULL, NULL)")
    con.close()


def query(path: Path, *args: str) -> tuple[int, dict]:
    """The real command, as a tool runs it."""
    env = {**helpers.child_env(), "OFFICE_DATA_HOME": str(path.parent)}
    done = subprocess.run([sys.executable, "-m", "office", "db", "query", *args], env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=120)
    assert done.stderr == "", done.stderr
    assert done.stdout.count("\n") == 1, done.stdout  # one line, nothing but the JSON
    return done.returncode, json.loads(done.stdout)


def check_answers(path: Path) -> None:
    code, answer = query(path, ROWS, "--json")
    assert code == 0
    assert answer == {"ok": True, "columns": ["id", "n", "big", "ratio", "label", "data"],
                      "rows": [[1, 3, 9007199254740993, 2.5, 'é "q" %', {"base64": "AP8="}],
                               [2, None, None, None, None, None]]}
    assert [type(v) for v in answer["rows"][0][:4]] == [int, int, int, float]
    code, answer = query(path, "--json", "--sql", "SELECT count(*) AS Rows, sum(n) AS total, avg(ratio) AS mean, "
                                                  "count(n) AS some FROM shapes;")
    assert (code, answer) == (0, {"ok": True, "columns": ["Rows", "total", "mean", "some"],
                                  "rows": [[2, 3, 2.5, 1]]})
    for sql, columns, rows in (  # with no alias, SQLite names a column after its expression's own text
            ("SELECT count(*), max(id), sum( n )  Total FROM shapes;", ["count(*)", "max(id)", "Total"], [[2, 2, 3]]),
            ("SELECT s.id, n + 1, -- next\n 'x', NULL, n IS NULL FROM shapes s WHERE id = 1",
             ["id", "n + 1", "'x'", "NULL", "n IS NULL"], [[1, 4, "x", None, 0]]),
            ("SELECT 7, *, id  +  0 FROM shapes WHERE id = 2",
             ["7", "id", "n", "big", "ratio", "label", "data", "id  +  0"], [[7, 2, None, None, None, None, None, 2]]),
            ("SELECT CASE WHEN 1 = 1 THEN 2 END \"The End\", coalesce(NULL, 3)", ["The End", "coalesce(NULL, 3)"], [[2, 3]]),
            ("SELECT 2 UNION SELECT 1 ORDER BY 1", ["2"], [[1], [2]]),
    ):
        code, answer = query(path, sql)
        assert (code, answer) == (0, {"ok": True, "columns": columns, "rows": rows}), sql
    code, answer = query(path, "SELECT id FROM shapes WHERE label LIKE 'nothing%' AND n IS NULL")
    assert (code, answer) == (0, {"ok": True, "columns": ["id"], "rows": []})
    code, answer = query(path, "WITH two AS (SELECT id FROM shapes) SELECT max(id) AS top FROM two", "--json")
    assert (code, answer["rows"]) == (0, [[2]])
    code, answer = query(path, "SELECT * FROM shapes WHERE id = 2")
    assert (code, answer["columns"]) == (0, ["id", "n", "big", "ratio", "label", "data"])


def check_refusals(path: Path, extra: list[str]) -> None:
    cases = [
        (1, "read-only", ["DELETE FROM shapes"]),
        (1, "read-only", ["INSERT INTO shapes(id) VALUES(3)"]),
        (1, "read-only", ["UPDATE shapes SET n = 0"]),
        (1, "read-only", ["DROP TABLE shapes"]),
        (1, "read-only", ["WITH x AS (SELECT 1) DELETE FROM shapes"]),
        (1, "query-failed", ["SELECT nope FROM shapes"]),
        (1, "query-failed", ["SELECT * FROM no_such_table"]),
        (1, "query-failed", ["SELECT FROM WHERE"]),
        (2, "usage", ["SELECT 1; DELETE FROM shapes"]),
        (2, "usage", [""]),
        (2, "usage", []),
        (2, "usage", ["SELECT 1", "--sql", "SELECT 2"]),
        (2, "usage", ["SELECT 1", "--nope"]),
    ] + [(1, None, [sql]) for sql in extra]
    for code, kind, args in cases:
        got, answer = query(path, *args, "--json")
        assert got == code, (args, answer)
        assert set(answer) == {"ok", "error"} and answer["ok"] is False, args
        assert set(answer["error"]) == {"code", "message"} and answer["error"]["message"], args
        assert kind is None or answer["error"]["code"] == kind, (args, answer)
    assert query(path, "SELECT count(*) AS n, sum(n) AS s FROM shapes")[1]["rows"] == [[2, 3]]
