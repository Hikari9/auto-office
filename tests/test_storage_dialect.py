"""SQL outside office.storage runs on both engines, and the rewrites keep SQLite's results (#1716)."""
from __future__ import annotations

import ast
import re
import sqlite3
from functools import lru_cache
from pathlib import Path

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from office import convergence, db, economics, gates, route_learning, route_override, routing, state
from office.state import Usage

ROOT = Path(__file__).resolve().parents[1]

_STATEMENT = re.compile(r"^\s*\(?\s*(SELECT|INSERT|UPDATE|DELETE|WITH|REPLACE|CREATE|PRAGMA)\b")
_FRAGMENT = re.compile(r"\b(SELECT |WHERE |GROUP BY |ORDER BY |ON CONFLICT|DO UPDATE SET |json_\w+\(|COALESCE\()"
                       r"|\bAND [\w.]+\s*(=|<|>|IS |IN \(|LIKE |NOT GLOB|GLOB )")


def _dialect():
    """Imported in the test that needs it, so that a tree without the list fails there and not at collection."""
    from office import dialect
    return dialect


def _sources() -> list[Path]:
    office = ROOT / "src" / "office"
    return sorted(p for p in office.rglob("*.py") if "storage" not in p.relative_to(office).parts) \
        + sorted((ROOT / "scripts").glob("*.py"))


def _texts(node) -> list[str]:
    """What an expression that builds a string can read as; a part that is not a literal reads as `{}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return ["".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [a + b for a in _texts(node.left) for b in _texts(node.right)]
    if isinstance(node, ast.IfExp):
        return _texts(node.body) + _texts(node.orelse)
    return ["{}"]


@lru_cache(maxsize=None)
def _statements(path: Path) -> tuple[tuple[int, str], ...]:
    """(line, text) of every string in `path` that holds SQL, concatenated parts read as one."""
    covered, found = set(), []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):  # parents come before their parts
        if isinstance(node, ast.Expr):
            covered.add(id(node.value))  # a docstring is prose
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "table" and node.args:
            # web/observer.py's Snapshot.table builds its statement from these
            for order in (k.value for k in node.keywords if k.arg == "order"):
                found += [(node.lineno, f"SELECT * FROM {name} ORDER BY {by}")
                          for name in _texts(node.args[0]) for by in _texts(order)]
        parts = ([node.left, node.right] if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
                 else [node.body, node.orelse] if isinstance(node, ast.IfExp)
                 else node.values if isinstance(node, ast.JoinedStr) else [])
        covered.update(id(p) for p in parts if not isinstance(p, ast.FormattedValue))
        if id(node) in covered:
            continue
        for text in _texts(node):
            if _STATEMENT.match(text) or _FRAGMENT.search(text):
                found.append((node.lineno, " ".join(text.split())))
    return tuple(dict.fromkeys(found))


def _call_sites():
    for path in _sources():
        name = path.relative_to(ROOT).as_posix()
        if name not in _dialect().OTHER_DATABASES and name != "src/office/dialect.py":
            for line, text in _statements(path):
                yield name, line, text


# ------------------------------------------------------------------ what a statement may use

#: Functions and keyword-led parentheses both engines read the same way.
PORTABLE = {
    "abs", "avg", "cast", "coalesce", "count", "exists", "lag", "length", "lower", "max", "min", "nullif", "over",
    "replace", "round", "row_number", "rtrim", "substr", "sum", "trim", "unique", "upper",
    # not functions: what SQL writes before a parenthesis
    "all", "and", "as", "by", "check", "conflict", "else", "from", "in", "into", "join", "key", "not", "on", "or",
    "over", "select", "then", "union", "values", "when", "where", "with",
}
_LITERAL = re.compile(r"'(?:[^']|'')*'")
_CALL = re.compile(r"(?<![\w.{}])([A-Za-z_]\w*)\(")
_FORBIDDEN = {
    "INSERT OR": re.compile(r"\bINSERT OR\b|\bREPLACE INTO\b", re.I),
    "GLOB": re.compile(r"\bGLOB\b"),
    "REGEXP": re.compile(r"\b(REGEXP|MATCH)\b"),
    "PRAGMA": re.compile(r"\bPRAGMA\b|\bsqlite_\w+"),
    "COLLATE": re.compile(r"\bCOLLATE\b|\bINDEXED BY\b|\bNOT INDEXED\b"),
    "==": re.compile(r"=="),
    "IS column": re.compile(r"\bIS (?:NOT )?(?!NOT\b|NULL\b|TRUE\b|FALSE\b|DISTINCT\b|\?)[A-Za-z_(]"),
    "boolean context": re.compile(r"\b(?:WHERE|AND|OR) [01](?=$|\)| AND | OR | ORDER | GROUP | LIMIT )"),
    "AUTOINCREMENT": re.compile(r"\bAUTOINCREMENT\b"),
    "untyped parameter": re.compile(r"(?:\?|(?<![:\w]):[a-z]\w*) IS (?:NOT )?NULL\b"),
}


def _arguments(sql: str, start: int) -> list[str]:
    """The top-level arguments of the call whose `(` ends at `start`."""
    depth, args, last = 0, [], start
    for i in range(start, len(sql)):
        ch = sql[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return [*args, sql[last:i]]
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(sql[last:i])
            last = i + 1
    return [*args, sql[last:]]


def _is_boolean(expression: str) -> bool:
    bare = expression
    while (inner := re.sub(r"\([^()]*\)", " ", bare)) != bare:
        bare = inner
    if re.match(r"\s*(CASE\b|CAST\b)", expression) or re.match(r"\s*\{\}\s*$", bare):
        return False
    return bool(re.search(r"<|>|=|\bNOT\b|\bAND\b|\bOR\b|\bIS\b|\bIN\b|\bLIKE\b", bare))


def _unselected_order(sql: str) -> list[str]:
    """The ORDER BY terms of a SELECT DISTINCT that it does not select, which Postgres rejects."""
    flat = _top_level(sql)
    select = re.search(r"\bSELECT DISTINCT (.*?) FROM .* ORDER BY (.*?)(?= LIMIT |$)", flat)
    if not select:
        return []
    selected = set()
    for item in _arguments(sql[select.start(1):select.end(1)], 0):
        expression, _, alias = item.strip().partition(" AS ")
        selected |= {expression, alias}
    terms = (re.sub(r"( ASC| DESC)?( NULLS (FIRST|LAST))?$", "", t.strip())
             for t in _arguments(sql[select.start(2):select.end(2)], 0))
    return [t for t in terms if t not in selected]


def constructs(sql: str) -> set[str]:
    """Every construct of `sql` that is neither portable nor on the translated list."""
    code = _LITERAL.sub("''", sql)
    used = {name for name, pattern in _FORBIDDEN.items() if pattern.search(code)
            and name not in _dialect().TRANSLATED}
    if _ungrouped(sql):
        used.add("ungrouped column")
    if _unselected_order(code):
        used.add("DISTINCT ORDER BY")
    translated = {name.lower() for name in _dialect().TRANSLATED}
    for call in _CALL.finditer(code):
        name = call.group(1).lower()
        args = _arguments(code, call.end())
        table = re.search(r"\b(INTO|EXISTS|CREATE (UNIQUE )?INDEX [\w ]* ON) $", code[:call.start()], re.I)
        if name not in PORTABLE and name not in translated and not table:
            used.add(call.group(1))
        if name in ("max", "min") and len(args) > 1:
            used.add(f"scalar {call.group(1)}")
        if name in ("sum", "avg", "max", "min") and len(args) == 1 and _is_boolean(args[0]):
            used.add("boolean aggregate")
    return used


def test_no_call_site_uses_sqlite_wording_outside_the_translated_list():
    offending = []
    for name, line, text in _call_sites():
        allowed = _dialect().SQLITE_ONLY.get(name, ("", frozenset()))[1]
        if extra := constructs(text) - allowed:
            offending.append(f"{name}:{line}: {sorted(extra)}: {text[:120]}")
    assert not offending, "\n".join(offending)


@pytest.mark.parametrize("sql, construct", [
    ("INSERT OR REPLACE INTO t(a) VALUES(?)", "INSERT OR"),
    ("INSERT OR IGNORE INTO t(a) VALUES(?)", "INSERT OR"),
    ("REPLACE INTO t(a) VALUES(?)", "INSERT OR"),
    ("SELECT a FROM t WHERE b NOT GLOB 'x*'", "GLOB"),
    ("SELECT julianday(a) FROM t", "julianday"),
    ("SELECT strftime('%Y', a) FROM t", "strftime"),
    ("SELECT ifnull(a, 0) FROM t", "ifnull"),
    ("SELECT MAX(a, excluded.a) FROM t", "scalar MAX"),
    ("SELECT MIN(COALESCE(a, 0), 1) FROM t", "scalar MIN"),
    ("SELECT SUM(a IS NOT NULL) FROM t", "boolean aggregate"),
    ("SELECT COALESCE(SUM(a = 1 AND b > 2), 0) FROM t", "boolean aggregate"),
    ("SELECT MAX(run_id IS NULL) FROM t", "boolean aggregate"),
    ("SELECT a FROM t WHERE b IS NOT c.d", "IS column"),
    ("SELECT a FROM t WHERE 0", "boolean context"),
    ("SELECT name FROM sqlite_master", "PRAGMA"),
    ("SELECT code, level FROM findings GROUP BY code", "ungrouped column"),
    ("SELECT x FROM (SELECT a, b, COUNT(*) AS x FROM t GROUP BY a) y", "ungrouped column"),
    ("SELECT DISTINCT f.code FROM findings f ORDER BY f.disposition_at NULLS FIRST", "DISTINCT ORDER BY"),
    ("UPDATE t SET a=1 WHERE (? IS NULL OR id=?)", "untyped parameter"),
])
def test_the_scanner_sees_each_sqlite_construct(sql, construct):
    assert construct in constructs(sql)


@pytest.mark.parametrize("sql", [
    "SELECT COALESCE(MAX(seq), 0) FROM events WHERE run_id=? AND dispatch_id IS ? AND kind IN (?, ?)",
    "SELECT SUM(CAST(a = 1 AS INTEGER)), SUM(CASE WHEN a > 1 THEN 1 END), MIN(created_at) FROM t",
    "INSERT INTO t(a) VALUES(?) ON CONFLICT(a) DO NOTHING",
    "SELECT json_extract(p, '$.a'), instr(s, ?) FROM t WHERE x IS NOT NULL AND s LIKE ?",
    "SELECT a FROM t WHERE k='GLOB julianday(' AND 1=0",
])
def test_the_scanner_accepts_portable_and_translated_wording(sql):
    assert constructs(sql) == set()


def test_exemptions_name_files_that_still_need_them():
    for name in _dialect().OTHER_DATABASES:
        assert (ROOT / name).is_file(), name
    for name, (_, allowed) in _dialect().SQLITE_ONLY.items():
        used = set().union(*(constructs(text) for _, text in _statements(ROOT / name)))
        assert used == set(allowed), f"{name} uses {sorted(used)}, allows {sorted(allowed)}"


def _tables_with_rowid(sql: str) -> set[str]:
    """The tables whose `rowid` `sql` names: the alias in front of it, else the FROM it follows."""
    code = _LITERAL.sub("''", sql)
    aliases = {alias: table for table, alias in re.findall(r"\b(?:FROM|JOIN) (\w+) (?:AS )?([a-z]\w*)\b", code)}
    named = set()
    for use in re.finditer(r"(?:\b(\w+)\.)?\browid\b", code):
        before = re.findall(r"\b(?:FROM|UPDATE) (\w+)", code[:use.start()]) \
            or re.findall(r"\b(?:FROM|UPDATE) (\w+)", code[use.end():])
        if use[1]:
            named.add(aliases.get(use[1], use[1]))
        elif before:
            named.add(before[-1])
    return named


def test_every_statement_that_names_rowid_reads_a_listed_table(schema_db):
    named = set().union(*(_tables_with_rowid(text) for _, _, text in _call_sites()))
    for path in (ROOT / "src" / "office" / "web").glob("*.py"):  # the observer selects rowid from each table it reads
        source = path.read_text(encoding="utf-8")
        named |= set(re.findall(r"\.table\(\s*\"(\w+)\"", source))
        for names in re.findall(r"for table in \(([^)]*)\):\s+grouped", source):
            named |= set(re.findall(r"\w+", names))
    assert named & db.table_names(schema_db) == set(_dialect().ROWID_TABLES)


# ------------------------------------------------------------------ GROUP BY and NULL order

def _top_level(sql: str) -> str:
    """`sql` with every parenthesised part blanked, so clause keywords found are the outer statement's."""
    out, depth = [], 0
    for ch in sql:
        depth -= ch == ")"
        out.append(ch if depth == 0 else "_")
        depth += ch == "("
    return "".join(out)


def _groupings(sql: str):
    """(selected expressions, grouped expressions) for each SELECT ... GROUP BY, at any depth."""
    parts, stack = [""], []
    for ch in _LITERAL.sub("''", sql):
        if ch == "(":
            stack.append("")
        elif ch == ")" and stack:
            body = stack.pop()
            parts.append(body)
            if stack:
                stack[-1] += f"({body})"
            else:
                parts[0] += f"({body})"
            continue
        if stack:
            if ch != "(":
                stack[-1] += ch
        elif ch != "(":
            parts[0] += ch
    for part in parts:
        flat = _top_level(part)
        for select in re.finditer(r"\bSELECT (?:DISTINCT )?", flat):
            found = re.compile(r" FROM .*? GROUP BY (.*?)(?= HAVING | ORDER BY | LIMIT | UNION |$)").search(flat, select.end())
            if not found or "SELECT " in flat[select.end():found.start()]:
                continue
            start = select.end()
            selected = _arguments(part[start:found.start()], 0)
            grouped = _arguments(part[found.start(1):found.end(1)], 0)
            yield [s.strip() for s in selected], [g.strip() for g in grouped]


def _ungrouped(sql: str) -> list[str]:
    bad = []
    for selected, grouped in _groupings(sql):
        for position, item in enumerate(selected, 1):
            expression, _, alias = item.partition(" AS ")
            if str(position) in grouped or expression in grouped or alias in grouped or "{" in item:
                continue
            if re.search(r"\b(COUNT|SUM|MIN|MAX|AVG|group_concat)\(", expression, re.I) \
                    or re.fullmatch(r"''|\?|\d+", expression):
                continue
            bad.append(item)
    return bad


@pytest.fixture(scope="module")
def schema_db(tmp_path_factory):
    con = db.connect(tmp_path_factory.mktemp("schema") / "runs.db")
    economics.ensure_schema(con)
    route_learning.ensure_schema(con)
    route_override.ensure_schema(con)
    routing.ensure_override_schema(con)
    con.execute("CREATE TABLE IF NOT EXISTS route_cooldown_resets(route TEXT PRIMARY KEY)")
    yield con
    con.close()


def test_order_by_a_column_that_can_be_null_says_where_the_nulls_go(schema_db):
    """SQLite sorts NULL first ascending and Postgres sorts it last."""
    nullable = {t: {r["name"] for r in schema_db.execute(f"PRAGMA table_info({t})") if not (r["notnull"] or r["pk"])}
                for t in db.table_names(schema_db)}
    offending = []
    for name, line, text in _call_sites():
        if name in _dialect().SQLITE_ONLY:
            continue
        aliases = {a: t for t, a in re.findall(r"\b(?:FROM|JOIN) (\w+) (?:AS )?([a-z]\w*)\b", text)}
        tables = [t for t in re.findall(r"\b(?:FROM|JOIN) (\w+)", text) if t in nullable]
        for start in (m.end() for m in re.finditer(r"ORDER BY ", text)):
            clause = _arguments(text, start)
            clause[-1] = clause[-1].split(" LIMIT ")[0]
            for term in clause:
                column = re.fullmatch(r"(?:(\w+)\.)?(\w+)(?: (?:ASC|DESC))?", term.strip())
                if not column or f"{term.strip().split()[0]} IS NOT NULL" in text:
                    continue
                owners = [aliases.get(column[1], column[1])] if column[1] else tables
                # a clause built apart from its FROM names no table here: then any table's column counts
                owners = [t for t in owners if t in nullable] or list(nullable)
                if any(column[2] in nullable.get(t, ()) for t in owners):
                    offending.append(f"{name}:{line}: {term.strip()}: {text[:100]}")
    assert not offending, "\n".join(offending)


# ------------------------------------------------------------------ the upserts against what they replaced

def _upsert(table: str) -> list[str]:
    """The source statements that upsert into `table`."""
    found = [text for _, _, text in _call_sites()
             if re.match(rf"INSERT INTO {table}\b", text) and "ON CONFLICT" in text]
    assert found, table
    return found


def _fill(columns, seed: str, choices: dict) -> dict:
    """A value for every column, different for each seed; `choices` for columns a CHECK restricts."""
    n = 1 if seed == "old" else 2
    return {c["name"]: (choices[c["name"]][n - 1] if c["name"] in choices else 7 * n if "INT" in c["type"]
                        else 2.5 * n if "REAL" in c["type"] else f"{seed}-{c['name']}") for c in columns}


def _choices(ddl: str) -> dict:
    return {col: tuple(re.findall(r"'([^']*)'", allowed))[:2]
            for col, allowed in re.findall(r"CHECK\s*\(\s*(\w+) IN \(([^)]*)\)", ddl)}


def _rows(con, table: str) -> list[tuple]:
    return [tuple(r) for r in con.execute(f"SELECT * FROM {table}")]


#: Tables whose statement was INSERT OR REPLACE, with their conflict column.
REPLACED = {"sched_state": "scope", "deliveries": "id", "capability_proofs": "key", "route_attributions":
            "dispatch_id", "route_probes": "key", "recorded_overrides": "override_id"}


@pytest.mark.parametrize("table", sorted(REPLACED))
def test_an_upsert_leaves_the_row_insert_or_replace_left(tmp_path, schema_db, table):
    """Also for the columns the statement does not name, which REPLACE put back to their defaults."""
    ddl = schema_db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
    columns = list(schema_db.execute(f"PRAGMA table_info({table})"))
    key = REPLACED[table]
    for sql in _upsert(table):
        named = re.match(rf"INSERT INTO {table}\(([^)]*)\)", sql)[1].replace(" ", "").split(",")
        oracle = f"INSERT OR REPLACE INTO {table}({','.join(named)}) " + sql[sql.index("VALUES"):sql.index(" ON CONFLICT")]
        choices = _choices(ddl)
        new = _fill(columns, "new", choices)
        new[key] = f"old-{key}"
        values = _arguments(sql, sql.index("(", sql.index("VALUES")) + 1)
        params = [new[c] for c, value in zip(named, values) if value.strip() == "?"]
        results = []
        for statement in (oracle, sql):
            con = sqlite3.connect(":memory:")
            con.execute(ddl)
            old = _fill(columns, "old", choices)
            con.execute(f"INSERT INTO {table} VALUES({','.join('?' * len(columns))})", [old[c["name"]] for c in columns])
            con.execute(statement, params)
            results.append(_rows(con, table))
            con.close()
        assert results[0] == results[1], sql
        assert len(results[1]) == 1


def _insert(con, table: str, sql: str, row: dict) -> None:
    """Run the source statement `sql` with `row`'s values for its `?` placeholders."""
    if table == "route_override_claims":  # INSERT ... SELECT from the receipt being claimed
        con.execute("CREATE TABLE IF NOT EXISTS route_override_receipts(id TEXT, revoked_at TEXT, expires_at TEXT)")
        con.execute("INSERT INTO route_override_receipts VALUES(?, NULL, '2')", (row["receipt_id"],))
        con.execute(sql, (row["scope"], row["claimed_at"], row["receipt_id"], "1"))
        return
    named = re.match(rf"INSERT INTO {table}\(([^)]*)\)", sql)[1].replace(" ", "").split(",")
    values = _arguments(sql, sql.index("(", sql.index("VALUES")) + 1)
    con.execute(sql, [row[c] for c, value in zip(named, values) if value.strip() == "?"])


@pytest.mark.parametrize("table", ["outbox", "root_wake_intents", "route_cooldown_resets", "route_override_claims",
                                   "outcome_labels"])
def test_a_conflicting_insert_is_still_ignored(schema_db, table):
    ddl = schema_db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
    columns = list(schema_db.execute(f"PRAGMA table_info({table})"))
    unique = {c["name"] for c in columns if c["pk"]}
    for index in schema_db.execute(f"PRAGMA index_list({table})").fetchall():
        if index["unique"]:
            unique |= {c["name"] for c in schema_db.execute(f"PRAGMA index_info({index['name']})")}
    statements = [text for text in _upsert(table) if "DO NOTHING" in text]
    assert statements
    for sql in statements:
        old = _fill(columns, "old", _choices(ddl))
        new = {name: old[name] if name in unique else value
               for name, value in _fill(columns, "new", _choices(ddl)).items()}
        con = sqlite3.connect(":memory:")
        con.execute(ddl)
        _insert(con, table, sql, old)
        first = _rows(con, table)
        _insert(con, table, sql, new)
        assert first and _rows(con, table) == first
        con.close()


def test_a_job_with_a_taken_dedup_key_is_not_queued_again(tmp_path):
    con = db.connect(tmp_path / "runs.db")
    run = {"id": "run-1", "office_version": __import__("office.version").version.current()}
    with db.transaction(con):
        first = state.enqueue(con, run, "integrate", {}, dedup_key="k")
        assert first and state.enqueue(con, run, "integrate", {}, dedup_key="k") is None
    assert [r["id"] for r in con.execute("SELECT id FROM outbox")] == [first]


@given(st.lists(st.integers(0, 50), min_size=1, max_size=6))
def test_a_cursor_only_moves_forward(seqs):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE cursors(run_id TEXT, consumer TEXT, last_seq INTEGER NOT NULL, updated_at TEXT, "
                "PRIMARY KEY(run_id, consumer))")
    for seq in seqs:
        state.advance_cursor(con, "r", "c", seq)
    assert con.execute("SELECT last_seq FROM cursors").fetchone()[0] == max(seqs)


_maybe_count = st.none() | st.integers(0, 9)
_maybe_time = st.none() | st.sampled_from(["2026-01-01T00:00:01", "2026-01-01T00:00:02", "2026-01-01T00:00:03"])


@given(st.lists(st.tuples(_maybe_count, _maybe_time), min_size=2, max_size=4))
def test_a_repeated_usage_event_keeps_the_largest_count_and_the_earliest_time(events):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    economics.ensure_schema(con)
    base = {"harness": "h", "session_id": "s", "turn_id": "t", "event_id": "e", "model": None, "source": "x",
            "source_path": None, "output_tokens": None, "cache_read_tokens": None, "cache_write_tokens": None,
            "cost_usd": None, "cost_kind": "unknown"}
    for tokens, at in events:
        economics.record(con, [{**base, "input_tokens": tokens, "occurred_at": at}])
    row = con.execute("SELECT input_tokens, occurred_at FROM usage_events").fetchone()
    assert row["input_tokens"] == max((t for t, _ in events if t is not None), default=None)
    assert row["occurred_at"] == min((a for _, a in events if a is not None), default=None)


# ------------------------------------------------------------------ the rewritten queries against the old ones

def _findings(con, rows) -> None:
    con.execute("DELETE FROM findings")
    for i, row in enumerate(rows):
        row = {"id": f"f{i}", "run_id": "r", "scope": "s", "gate_kind": "k", "task_id": "T1", "contract":
               "convergence-v1", "location": "a.py", "summary": "x", "severity": "high", "level": "defect",
               "blocking": 1, "disposition_by": "user", "disposition_note": "n", **row}
        con.execute(f"INSERT INTO findings({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


def _minute(n: int) -> str:
    return f"2026-01-01T00:{n:02d}:00"


@pytest.fixture(scope="module")
def findings_db(tmp_path_factory):
    con = db.connect(tmp_path_factory.mktemp("findings") / "runs.db")
    yield con
    con.close()


_task = st.sampled_from([None, "T1", "T2"])


@given(st.lists(st.tuples(st.sampled_from("ABC"), _task, st.integers(0, 3), st.sampled_from(["x", "y"])), max_size=8))
@example([("A", "T2", 1, "x"), ("A", "T1", 1, "y")])  # equal times: the row scanned first is carried
def test_the_carried_findings_are_the_oldest_row_of_each_code_as_before(findings_db, rows):
    _findings(findings_db, [{"code": code, "task_id": task, "created_at": _minute(at), "summary": s, "state": "open"}
                            for code, task, at, s in rows])
    before = findings_db.execute(
        "SELECT code, level, severity, blocking, location, summary FROM findings WHERE run_id=? AND scope=? "
        "AND gate_kind=? AND state='open' GROUP BY code ORDER BY MIN(created_at)", ("r", "s", "k")).fetchall()
    carried = convergence._carried(findings_db, {"id": "r"}, "s", "k")
    assert [{column: f[column] for column in before[0].keys()} for f in carried] == [dict(r) for r in before]


#: Rows of one listed finding can differ in task, state and time (a later review raises and disposes it again).
_disposed = st.lists(st.tuples(st.sampled_from("ABC"), _task, st.sampled_from(["nonblocking", "resolved"]),
                               st.integers(0, 3), st.sampled_from(["x", "y"])), max_size=8)


def _dispose(con, rows) -> None:
    _findings(con, [{"code": code, "task_id": task, "state": state_, "summary": s, "disposition": "dismissed",
                     "disposition_at": _minute(at), "created_at": _minute(at)} for code, task, state_, at, s in rows])


@given(_disposed)
@example([("A", "T2", "nonblocking", 1, "x"), ("B", "T1", "nonblocking", 1, "x")])  # inserted last, scanned first
def test_the_dismissed_findings_are_listed_once_and_in_the_order_they_were(findings_db, rows):
    _dispose(findings_db, rows)
    quote = convergence._DISMISSAL_QUOTE
    before = findings_db.execute(
        f"SELECT DISTINCT f.code, f.location, f.summary, f.gate_kind, f.disposition_by, f.disposition_note, "
        f"{quote} AS authority_quote FROM findings f WHERE f.run_id=? AND f.scope=? AND f.disposition='dismissed' "
        "ORDER BY f.disposition_at", ("r", "s")).fetchall()
    assert convergence._dismissed(findings_db, {"id": "r"}, "s") == [dict(r) for r in before]


@given(_disposed)
@example([("A", "T2", "nonblocking", 1, "x"), ("B", "T1", "nonblocking", 1, "x")])
def test_the_receipt_lists_each_disposition_once_and_in_the_order_it_did(findings_db, rows):
    _dispose(findings_db, rows)
    quote = convergence._DISMISSAL_QUOTE
    before = findings_db.execute(
        f"SELECT DISTINCT f.scope, f.code, f.gate_kind, f.level, f.disposition, f.disposition_note, "
        f"f.disposition_by, f.blocking, {quote} AS authority_quote FROM findings f "
        "WHERE f.run_id=? AND f.contract=? AND f.disposition IS NOT NULL ORDER BY f.created_at",
        ("r", "convergence-v1")).fetchall()
    assert convergence._dispositions(findings_db, {"id": "r"}) == [{**dict(r), "blocking": True} for r in before]


def test_the_tried_reviewer_routes_are_listed_once_in_the_order_first_tried(tmp_path):
    con = db.connect(tmp_path / "runs.db")
    con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, created_at) "
                "VALUES('g', 'r', 'task', 'code_review', 'k', 'done', 'now')")
    for n, triple in ((3, "b"), (1, "c"), (4, "a"), (2, "c"), (5, "b")):
        con.execute("INSERT INTO dispatches(id, run_id, gate_id, triple, started_at) VALUES(?, 'r', 'g', ?, ?)",
                    (f"d{n}", triple, _minute(n)))
    assert gates.tried_reviewer_routes(con, "g.id=?", ("g",)) == ["c", "b", "a"]


def test_disposing_an_unknown_finding_sends_no_empty_in_list(findings_db, monkeypatch):
    """`IN ()` is a syntax error on Postgres."""
    monkeypatch.delenv("OFFICE_DISPATCH_ID", raising=False)
    monkeypatch.setattr(state, "get_run", lambda con, run_id: {"id": run_id})
    seen: list[str] = []
    findings_db.set_trace_callback(seen.append)
    try:
        with pytest.raises(Usage):
            convergence.disposition(findings_db, {"id": "r"}, "T1:NOPE", "dismissed", "n")
    finally:
        findings_db.set_trace_callback(None)
    assert seen and not [sql for sql in seen if "IN ()" in sql]
