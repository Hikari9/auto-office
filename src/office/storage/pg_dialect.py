"""SQLite's dialect, rewritten for Postgres. Pure text work: no driver is imported here.

Callers write SQL once. What Postgres takes unchanged is left alone; everything this module rewrites, or
supplies as a function in the `office` schema (FUNCTIONS), is listed in TRANSLATED. A construct outside that
list has to be portable at its call site.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import NamedTuple

SCHEMA = "office"
ROWID = "office_rowid"  # the column that stands in for SQLite's rowid; hidden from `SELECT *` results

TRANSLATED = (
    "?", ":name", "%", "IN ()", "rowid", "IS", "IS NOT", "LIKE", "==", "ORDER BY (NULL placement)", "CAST AS INTEGER/REAL",
    "BEGIN", "SAVEPOINT", "CREATE TABLE", "ALTER TABLE ADD COLUMN", "CREATE INDEX", "CREATE TRIGGER",
    "INSERT without a column list", "bare columns in ON CONFLICT DO UPDATE", "json_extract", "json_valid", "json_each", "json_type", "instr", "group_concat",
)

_TOKEN = re.compile(r"""
      (?P<space>\s+)
    | (?P<comment>--[^\n]*|/\*.*?\*/)
    | (?P<string>'(?:[^']|'')*')
    | (?P<quoted>"(?:[^"]|"")*")
    | (?P<word>[A-Za-z_][A-Za-z0-9_$]*)
    | (?P<number>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?)
    | (?P<op><>|!=|==|<=|>=|\|\||<<|>>|.)
""", re.S | re.X)

_NOT_A_VALUE = {"NULL", "NOT", "DISTINCT", "TRUE", "FALSE", "UNKNOWN", "JSON"}
_ORDER_END = {"LIMIT", "OFFSET", "ROWS", "RANGE", "GROUPS", "UNION", "EXCEPT", "INTERSECT", "RETURNING", "FOR"}
_COMPARISONS = {"=", "==", "!=", "<>", "<", ">", "<=", ">="}
_TYPES = {"TEXT": 'TEXT COLLATE "C"', "INTEGER": "BIGINT", "REAL": "DOUBLE PRECISION", "BLOB": "BYTEA"}
_TABLE_CONSTRAINTS = {"PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "CONSTRAINT"}
_COLUMN_CONSTRAINTS = _TABLE_CONSTRAINTS | {"NOT", "NULL", "DEFAULT", "REFERENCES", "COLLATE"}


class Token(NamedTuple):
    kind: str
    text: str

    @property
    def upper(self) -> str:
        return self.text.upper() if self.kind == "word" else self.text


def tokenize(sql: str) -> list[Token]:
    """The significant tokens: whitespace and comments are dropped."""
    return [Token(m.lastgroup, m.group()) for m in _TOKEN.finditer(sql) if m.lastgroup not in ("space", "comment")]


def _depths(tokens: list[Token]) -> list[int]:
    """The parenthesis depth of each token; a parenthesis carries the depth outside it."""
    out, depth = [], 0
    for t in tokens:
        if t.text == ")":
            depth -= 1
        out.append(depth)
        if t.text == "(":
            depth += 1
    return out


def _word(tokens: list[Token], i: int) -> str:
    return tokens[i].upper if 0 <= i < len(tokens) else ""


def _close(tokens: list[Token], opening: int) -> int:
    depth = 0
    for i in range(opening, len(tokens)):
        depth += {"(": 1, ")": -1}.get(tokens[i].text, 0)
        if depth == 0:
            return i
    return len(tokens) - 1


def _join(tokens: list[Token] | list[str]) -> str:
    out: list[str] = []
    for t in tokens:
        text = t if isinstance(t, str) else t.text
        if out and not (text in (".", ",", ")") or out[-1] in (".", "(")):
            out.append(" ")
        out.append(text)
    return "".join(out)


class Statement(NamedTuple):
    sql: str
    kind: str               # read | write | ddl | begin | commit | rollback | savepoint | release | rollback_to
    name: str = ""          # savepoint name; the table or index of a DDL or INSERT
    exists: str = ""        # for CREATE ... IF NOT EXISTS: table | index | trigger
    immediate: bool = False  # BEGIN IMMEDIATE or EXCLUSIVE
    positional: bool = False  # INSERT without a column list
    returning: bool = False
    columns: tuple = ()     # the column list an INSERT names, lowercased
    aliases: tuple = ()     # (folded, written) result names: Postgres folds an unquoted alias, SQLite keeps it


def _control(tokens: list[Token], words: list[str]) -> Statement | None:
    head = words[0]
    if head == "BEGIN":
        return Statement("BEGIN", "begin", immediate=bool({"IMMEDIATE", "EXCLUSIVE"} & set(words)))
    if head in ("COMMIT", "END"):
        return Statement("COMMIT", "commit")
    if head == "SAVEPOINT":
        return Statement(_join(tokens), "savepoint", name=words[1])
    if head == "RELEASE":
        return Statement(_join(tokens), "release", name=words[-1])
    if head == "ROLLBACK":
        if "TO" in words:
            return Statement(_join(tokens), "rollback_to", name=words[-1])
        return Statement("ROLLBACK", "rollback")
    return None


def _kind(words: list[str]) -> str:
    if words[0] in ("CREATE", "ALTER", "DROP"):
        return "ddl"
    writes = {"INSERT", "UPDATE", "DELETE", "REPLACE", "TRUNCATE"}
    if words[0] in writes or (words[0] == "WITH" and writes & set(words)):
        return "write"
    return "read"


def _items_of(tokens: list[Token], depths: list[int], select: int) -> list[tuple[int, int]]:
    """(start, end) token spans of the items of the SELECT list opening at token `select`."""
    spans = []
    depth, start = depths[select], select + 1
    if _word(tokens, start) in ("DISTINCT", "ALL"):
        start += 1
    for j in range(start, len(tokens) + 1):
        end = j == len(tokens) or depths[j] < depth or (depths[j] == depth and tokens[j].upper in (
            "FROM", "WHERE", "UNION", "EXCEPT", "INTERSECT", "ORDER", "GROUP", "LIMIT")
            and _word(tokens, j - 1) != "DISTINCT")  # `IS DISTINCT FROM` is an operator
        if end or (depths[j] == depth and tokens[j].text == ","):
            spans.append((start, j))
            start = j + 1
        if end:
            break
    return spans


def _select_items(tokens: list[Token], depths: list[int]) -> list[tuple[int, int]]:
    """(start, end) token spans of every item of every SELECT list."""
    return [span for i, t in enumerate(tokens) if t.upper == "SELECT" for span in _items_of(tokens, depths, i)]


_CONSTANTS = {"NULL", "TRUE", "FALSE", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP"}
_NOT_AN_ALIAS = _CONSTANTS | {"END", "ISNULL", "NOTNULL"}  # the words an expression can end with
_BEFORE_AN_OPERAND = {"AND", "BETWEEN", "CASE", "COLLATE", "ELSE", "ESCAPE", "GLOB", "IN", "IS", "LIKE", "NOT", "OR",
                      "THEN", "WHEN"}


def result_names(sql: str) -> list[str | None]:
    """The names SQLite gives the columns of the statement's outermost SELECT, one per item: the alias as written,
    or an unaliased expression's own text. "" for a column, which Postgres names the same, and None for a `*`.
    Empty for a statement with no such list (VALUES, EXPLAIN)."""
    found = [m for m in _TOKEN.finditer(sql) if m.lastgroup not in ("space", "comment")]
    while found and found[-1].group() == ";":
        found.pop()
    tokens = [Token(m.lastgroup, m.group()) for m in found]
    depths = _depths(tokens)
    select = next((i for i, t in enumerate(tokens) if t.upper == "SELECT" and not depths[i]), None)
    if select is None or tokens[0].upper == "EXPLAIN":
        return []
    names: list[str | None] = []
    for start, end in _items_of(tokens, depths, select):
        item = tokens[start:end]
        if not item:
            names.append("")
            continue
        last, before = item[-1], item[-2] if len(item) > 1 else None
        if last.text == "*" and (before is None or before.text == "."):
            names.append(None)
        elif before and (before.upper == "AS" or (
                last.kind in ("word", "quoted") and last.upper not in _NOT_AN_ALIAS
                and (before.kind in ("number", "string", "quoted") or before.text == ")"
                     or before.kind == "word" and before.upper not in _BEFORE_AN_OPERAND))):
            quote = last.text[0]
            names.append(last.text[1:-1].replace(quote * 2, quote) if quote in "\"'" else last.text)
        elif (len(item) % 2 and last.upper not in _CONSTANTS
              and all(t.text == "." if k % 2 else t.kind in ("word", "quoted") for k, t in enumerate(item))):
            names.append("")
        else:
            names.append(sql[found[start].start():found[end - 1].end()])
    return names


def _numeric(value) -> bool:
    return isinstance(value, (int, float))


def _operand_end(tokens: list[Token], i: int) -> int:
    """The index just past the operand starting at i: a value, name, call, group or CASE, joined by `||`."""
    while True:
        while _word(tokens, i) in ("-", "+", "~"):
            i += 1
        word = _word(tokens, i)
        if word == "(":
            i = _close(tokens, i) + 1
        elif word == "CASE":
            depth = 0
            while i < len(tokens):
                depth += {"CASE": 1, "END": -1}.get(tokens[i].upper, 0)
                i += 1
                if not depth:
                    break
        elif word == ":":
            i += 2
        else:
            i += 1
            while _word(tokens, i) == ".":
                i += 2
            if _word(tokens, i) == "(":
                i = _close(tokens, i) + 1
        if _word(tokens, i) != "||":
            return i
        i += 1


def _is_number(tokens: list[Token], i: int, numbers: set) -> bool:
    if _word(tokens, i) in ("-", "+"):
        i += 1
    return 0 <= i < len(tokens) and (tokens[i].kind == "number" or i in numbers)


def _compared_with_number(tokens: list[Token], start: int, end: int, numbers: set) -> bool:
    """Whether the call spanning start..end is compared with a number on either side."""
    after = end + 2 if _word(tokens, end + 1) == "NOT" else end + 1
    word = _word(tokens, after)
    if word in _COMPARISONS or word == "BETWEEN":
        return _is_number(tokens, after + 1, numbers)
    if word == "IN" and _word(tokens, after + 1) == "(":
        return _is_number(tokens, after + 2, numbers)
    return _word(tokens, start - 1) in _COMPARISONS and _is_number(tokens, start - 2, numbers)


def _qualify_upsert(tokens: list[Token], depths: list[int], out: list[str]) -> None:
    """In `ON CONFLICT DO UPDATE SET`, SQLite reads a bare column as the existing row's; Postgres calls it
    ambiguous with `excluded`'s. Qualify the columns the statement names with the table."""
    words = [t.upper for t in tokens]
    start = next((i + 3 for i in range(len(tokens) - 2) if words[i:i + 3] == ["DO", "UPDATE", "SET"]), None)
    if start is None or "INTO" not in words:
        return
    into = words.index("INTO") + 1
    table = tokens[into].text
    end = next((i for i in range(start, len(tokens)) if words[i] == "RETURNING"), len(tokens))
    targets = {i for i in range(start, end) if _word(tokens, i + 1) == "=" and depths[i] == depths[start]
               and (i == start or tokens[i - 1].text == ",")}
    columns = {words[i] for i in targets}
    if _word(tokens, into + 1) == "(":
        columns |= {words[i] for i in range(into + 2, _close(tokens, into + 1)) if tokens[i].kind == "word"}
    for i in range(start, end):
        if (tokens[i].kind == "word" and i not in targets and words[i] in columns
                and _word(tokens, i - 1) != "." and _word(tokens, i + 1) not in (".", "(")):
            out[i] = f"{table}.{tokens[i].text}"


def _rewrite(tokens: list[Token], number_params: frozenset, escape_percent: bool) -> list[str]:
    depths = _depths(tokens)
    out = [t.text for t in tokens]
    before: dict[int, list[str]] = {}

    def insert(at: int, text: str) -> None:
        before.setdefault(at, []).append(text)

    params = [i for i, t in enumerate(tokens) if t.text == "?"]
    named = {i: tokens[i + 1].text for i, t in enumerate(tokens[:-1]) if t.text == ":" and tokens[i + 1].kind == "word"}
    numbers = {params[n] for n in number_params if isinstance(n, int) and n < len(params)}
    numbers |= {i for i, name in named.items() if name in number_params}
    whole_items = {}  # first token of an item that is one column or one call, optionally aliased
    returning = next((i for i, t in enumerate(tokens) if t.upper == "RETURNING" and not depths[i]), len(tokens))
    # The first tokens of the outermost RETURNING and SELECT items.
    top_items = {i + 1 for i in range(returning, len(tokens)) if not depths[i] and tokens[i].upper in ("RETURNING", ",")}
    for start, end in _select_items(tokens, depths):
        if not depths[start - 1]:
            top_items.add(start)
        last = end
        if last - 2 >= start and _word(tokens, last - 2) == "AS":
            last -= 2
        whole_items[start] = last

    for i, t in enumerate(tokens):
        word = t.upper
        if t.text == "?":
            out[i] = "%s"
        elif i in named:
            out[i], out[i + 1] = f"%({named[i]})s", ""
        elif word == "IN" and _word(tokens, i + 1) == "(" and _word(tokens, i + 2) == ")":
            insert(i + 2, "SELECT NULL WHERE FALSE")  # SQLite takes an empty list
        elif t.text == "==":
            out[i] = "="
        elif t.kind == "word" and word == "ROWID":
            start = i - 2 if _word(tokens, i - 1) == "." else i
            # An inner SELECT keeps the column's own name, so the outer one can still reach it as `q.rowid`.
            named_rowid = start in top_items and _word(tokens, i + 1) in ("", ",", "FROM")
            out[i] = f"{ROWID} AS rowid" if named_rowid else ROWID
        elif word == "IS":
            negated = _word(tokens, i + 1) == "NOT"
            if _word(tokens, i + 1 + negated) not in _NOT_A_VALUE:
                out[i] = "IS DISTINCT FROM" if negated else "IS NOT DISTINCT FROM"
                if negated:
                    out[i + 1] = ""
        elif word == "LIKE":
            out[i] = "ILIKE"  # with the C collation this folds ASCII only, as SQLite's LIKE does
            end = _operand_end(tokens, i + 1)
            if _word(tokens, end) != "ESCAPE":
                # SQLite has no default escape character. First at that index: it belongs to the pattern.
                before.setdefault(end, []).insert(0, "ESCAPE ''")
        elif word == "CAST" and _word(tokens, i + 1) == "(":
            end = _close(tokens, i + 1)
            if _word(tokens, end - 2) == "AS" and _word(tokens, end - 1) in ("INTEGER", "REAL"):
                out[i] = f"to_{_word(tokens, end - 1).lower()}"
                out[end - 2] = out[end - 1] = ""
        elif word == "ORDER" and _word(tokens, i + 1) == "BY":
            depth, start, j = depths[i], i + 2, i + 2
            while True:
                stop = j >= len(tokens) or depths[j] < depth or (depths[j] == depth and (
                    tokens[j].upper in _ORDER_END or tokens[j].text == ";"))
                if stop or (depths[j] == depth and tokens[j].text == ","):
                    if j > start and "NULLS" not in (_word(tokens, k) for k in range(start, j)):
                        # SQLite sorts NULL below every value; Postgres sorts it above.
                        insert(j, "NULLS LAST" if _word(tokens, j - 1) == "DESC" else "NULLS FIRST")
                    start = j + 1
                if stop:
                    break
                j += 1
        elif word == "JSON_VALID" and _word(tokens, i + 1) == "(":
            end = _close(tokens, i + 1)
            opening, closing = i - 1, end + 1
            while _word(tokens, opening) == "(":
                if _word(tokens, closing) == ")":
                    closing += 1
                opening -= 1
            if (_word(tokens, opening) in ("WHEN", "WHERE", "AND", "OR", "NOT", "ON", "HAVING")
                    and _word(tokens, closing) not in _COMPARISONS):
                insert(i, "(")
                insert(end + 1, "<> 0)")  # SQLite takes any number as a truth value
        elif word == "JSON_EXTRACT" and _word(tokens, i + 1) == "(":
            end = _close(tokens, i + 1)
            if _compared_with_number(tokens, i, end, numbers):
                out[i] = "json_extract_number"  # a number in the document compared with a number
            elif whole_items.get(i) == end + 1:
                out[i] = "json_extract_value"  # selected as it is: the caller gets the value's own type

    _qualify_upsert(tokens, depths, out)
    if escape_percent:
        out = [text if text == "%s" or text.startswith("%(") else text.replace("%", "%%") for text in out]
    merged: list[str] = []
    for i, text in enumerate(out):
        merged.extend(before.get(i, ()))
        if text:
            merged.append(text)
    merged.extend(before.get(len(out), ()))
    return merged


def _column_def(tokens: list[Token]) -> tuple[str, str | None]:
    """A column definition for Postgres, and the column's name when it is an INTEGER PRIMARY KEY."""
    words = [t.upper for t in tokens]
    if words[0] in _TABLE_CONSTRAINTS:
        return _join(tokens), None
    out, key = [t.text for t in tokens], None
    if len(tokens) == 1 or words[1] in _COLUMN_CONSTRAINTS:  # SQLite allows a column with no type
        out.insert(1, _TYPES["TEXT"])
    elif words[1] in _TYPES:
        out[1] = _TYPES[words[1]]
        if words[1:4] == ["INTEGER", "PRIMARY", "KEY"]:
            key = tokens[0].text
            if words[4:5] == ["AUTOINCREMENT"]:
                out[1] = "BIGINT GENERATED BY DEFAULT AS IDENTITY"
                out[4] = ""
    return _join([text for text in out if text]), key


def _create_table(tokens: list[Token]) -> tuple[str, str]:
    opening = next(i for i, t in enumerate(tokens) if t.text == "(")
    closing = _close(tokens, opening)
    depths = _depths(tokens)
    columns, start = [], opening + 1
    for i in range(opening + 1, closing + 1):
        if i == closing or (tokens[i].text == "," and depths[i] == depths[opening] + 1):
            columns.append(tokens[start:i])
            start = i + 1
    defs, integer_key = [], None
    for column in columns:
        text, key = _column_def(column)
        defs.append(text)
        integer_key = integer_key or key
    defs.append(f"{ROWID} BIGINT GENERATED ALWAYS AS ({integer_key}) STORED" if integer_key
                else f"{ROWID} BIGINT GENERATED BY DEFAULT AS IDENTITY UNIQUE")
    name = tokens[opening - 1].text
    return f"{_join(tokens[:opening])} ({', '.join(defs)}){_join(tokens[closing + 1:])}", name


_TRIGGER = re.compile(
    r"\s*CREATE\s+TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s+BEFORE\s+(INSERT|UPDATE|DELETE)\s+ON\s+(\w+)\s+"
    r"(?:WHEN\s+(.*?)\s+)?BEGIN\s+SELECT\s+RAISE\s*\(\s*ABORT\s*,\s*'((?:[^']|'')*)'\s*\)\s*;\s*END\s*;?\s*",
    re.I | re.S)


def _create_trigger(sql: str) -> Statement:
    """The one trigger shape the schema uses: refuse a row, always or when a condition holds. The result is a
    function and its trigger; the backend skips both when the trigger exists."""
    match = _TRIGGER.fullmatch(sql)
    if not match:
        raise ValueError(f"no Postgres form for this trigger: {sql.strip()[:120]}")
    name, event, table, condition, message = match.groups()
    condition = _join(_rewrite(tokenize(condition), frozenset(), False)) if condition else "TRUE"
    row = "OLD" if event.upper() == "DELETE" else "NEW"
    return Statement(
        f"CREATE OR REPLACE FUNCTION {SCHEMA}.trigger_{name}() RETURNS trigger LANGUAGE plpgsql "
        f"SET search_path = {SCHEMA} AS $office$ BEGIN IF {condition} THEN "
        f"RAISE EXCEPTION USING ERRCODE = '23000', MESSAGE = '{message}'; END IF; RETURN {row}; END $office$; "
        f"CREATE TRIGGER {name} BEFORE {event.upper()} ON {table} FOR EACH ROW "
        f"EXECUTE FUNCTION {SCHEMA}.trigger_{name}()", "ddl", name=name, exists="trigger")


def number_positions(params) -> frozenset:
    """Which parameters are numbers: positions, or names for a mapping."""
    items = params.items() if isinstance(params, dict) else enumerate(params)
    return frozenset(key for key, value in items if _numeric(value))


@lru_cache(maxsize=1024)
def translate(sql: str, number_params: frozenset = frozenset(), has_params: bool = False) -> Statement:
    """`sql` as Postgres takes it. With `has_params` the result is in the driver's `%s` style."""
    tokens = tokenize(sql)
    while tokens and tokens[-1].text == ";" and "TRIGGER" not in (t.upper for t in tokens[:3]):
        tokens.pop()
    if not tokens:
        return Statement("", "read")
    words = [t.upper for t in tokens]
    if words[:2] == ["CREATE", "TRIGGER"]:
        return _create_trigger(sql)
    if control := _control(tokens, words):
        return control
    if words[:2] == ["CREATE", "TABLE"]:
        text, name = _create_table(tokens)
        return Statement(text, "ddl", name=name, exists="table" if "EXISTS" in words[2:5] else "")
    if words[:1] == ["CREATE"] and "INDEX" in words[1:3]:
        at = words.index("ON")
        return Statement(_join(_rewrite(tokens, frozenset(), False)), "ddl", name=tokens[at - 1].text,
                         exists="index" if "EXISTS" in words[:at] else "")
    if words[:2] == ["ALTER", "TABLE"] and words[3:5] == ["ADD", "COLUMN"]:
        return Statement(f"{_join(tokens[:5])} {_column_def(tokens[5:])[0]}", "ddl", name=tokens[2].text)
    kind = _kind(words)
    name, positional, columns = "", False, ()
    if words[0] == "INSERT" and "INTO" in words[:4]:
        at = words.index("INTO") + 1
        name = tokens[at].text
        positional = _word(tokens, at + 1) == "VALUES"
        if _word(tokens, at + 1) == "(":
            names = (t.text.lower() for t in tokens[at + 2:_close(tokens, at + 1)] if t.kind == "word")
            columns = tuple(ROWID if name == "rowid" else name for name in names)
    text = _join(_rewrite(tokens, number_params, has_params))
    aliases = tuple((t.text.lower(), t.text) for i, t in enumerate(tokens)
                    if t.kind == "word" and i and words[i - 1] == "AS" and not t.text.islower())
    return Statement(text, kind, name=name, positional=positional, returning="RETURNING" in words, columns=columns,
                     aliases=aliases)


# ------------------------------------------------------------------ functions SQLite has and Postgres lacks

# Invalid JSON raises this, and the backend turns it into the OperationalError SQLite raises.
MALFORMED_JSON = "OF001"

_PARSE = f"""
  IF doc IS NULL THEN RETURN NULL; END IF;
  BEGIN value := doc::json;
  EXCEPTION WHEN others THEN RAISE EXCEPTION USING ERRCODE = '{MALFORMED_JSON}', MESSAGE = 'malformed JSON';
  END;"""


def _function(signature: str, returns: str, body: str, *, language: str = "sql") -> str:
    return (f"CREATE OR REPLACE FUNCTION {SCHEMA}.{signature} RETURNS {returns} LANGUAGE {language} IMMUTABLE "
            f"SET search_path = {SCHEMA} AS $office$ {body} $office$")


FUNCTIONS = {
    "json_path": [_function("json_path(path text)", "text[]", r"""
  SELECT ARRAY(SELECT coalesce(m[1], m[2], m[3], '-' || m[4])
               FROM regexp_matches(substr(path, 2), '\."([^"]*)"|\.([^.\[]+)|\[([0-9]+)\]|\[#-([0-9]+)\]', 'g') AS m)""")],
    "json_minify": [_function("json_minify(value json)", "text", """
  BEGIN
    IF json_typeof(value) = 'object' THEN
      RETURN '{' || coalesce((SELECT string_agg(to_json(e.key)::text || ':' || json_minify(e.value), ',')
                              FROM json_each(value) AS e), '') || '}';
    ELSIF json_typeof(value) = 'array' THEN
      RETURN '[' || coalesce((SELECT string_agg(json_minify(e.v), ',') FROM json_array_elements(value) AS e(v)), '')
             || ']';
    END IF;
    RETURN value::text;
  END""", language="plpgsql")],
    "json_text": [_function("json_text(value json)", "text", """
  SELECT CASE json_typeof(value)
           WHEN 'null' THEN NULL
           WHEN 'string' THEN value #>> '{}'
           WHEN 'boolean' THEN CASE value::text WHEN 'true' THEN '1' ELSE '0' END
           WHEN 'number' THEN value::text
           ELSE json_minify(value)
         END""")],
    "json_at": [_function("json_at(doc text, path text)", "json", f"""
  DECLARE value json;
  BEGIN{_PARSE}
    RETURN value #> json_path(path);
  END""", language="plpgsql")],
    "json_extract": [_function("json_extract(doc text, path text)", "text",
                               "SELECT json_text(json_at(doc, path))")],
    "json_extract_number": [_function("json_extract_number(doc text, path text)", "numeric", """
  SELECT CASE json_typeof(v) WHEN 'number' THEN (v::text)::numeric
                             WHEN 'boolean' THEN CASE v::text WHEN 'true' THEN 1 ELSE 0 END END
  FROM (SELECT json_at(doc, path) AS v) AS found""")],
    # jsonb is used for no column, so the backend reads a jsonb result as "a selected JSON value".
    "json_extract_value": [_function("json_extract_value(doc text, path text)", "jsonb", """
  SELECT CASE WHEN json_typeof(v) IN ('object', 'array') THEN to_jsonb(json_minify(v))  -- jsonb would reorder keys
              WHEN json_typeof(v) <> 'null' THEN v::jsonb END
  FROM (SELECT json_at(doc, path) AS v) AS found""")],
    "json_valid": [_function("json_valid(doc text)", "bigint", """
  BEGIN
    IF doc IS NULL THEN RETURN NULL; END IF;
    PERFORM doc::json;
    RETURN 1;
  EXCEPTION WHEN others THEN RETURN 0;
  END""", language="plpgsql")],
    "json_type": [
        _function("json_type_of(value json)", "text", """
  SELECT CASE json_typeof(value)
           WHEN 'string' THEN 'text'
           WHEN 'boolean' THEN value::text
           WHEN 'number' THEN CASE WHEN value::text ~ '[.eE]' THEN 'real' ELSE 'integer' END
           ELSE json_typeof(value)
         END"""),
        _function("json_type(doc text, path text)", "text", "SELECT json_type_of(json_at(doc, path))"),
        _function("json_type(doc text)", "text", "SELECT json_type_of(json_at(doc, '$'))"),
    ],
    "json_each": [
        _function("json_each(doc text, path text)", "TABLE(key text, value text, type text)", """
  DECLARE root json := json_at(doc, path);
  BEGIN
    IF root IS NULL THEN RETURN; END IF;
    IF json_typeof(root) = 'object' THEN
      RETURN QUERY SELECT e.key, json_text(e.value), json_type_of(e.value) FROM json_each(root) AS e;
    ELSIF json_typeof(root) = 'array' THEN
      RETURN QUERY SELECT (e.n - 1)::text, json_text(e.v), json_type_of(e.v)
                   FROM json_array_elements(root) WITH ORDINALITY AS e(v, n);
    ELSE
      RETURN QUERY SELECT NULL::text, json_text(root), json_type_of(root);
    END IF;
  END""", language="plpgsql"),
        _function("json_each(doc text)", "TABLE(key text, value text, type text)",
                  "SELECT * FROM json_each(doc, '$')"),
    ],
    # SQLite casts anything to a number: a condition, text that starts with one, a float (towards zero).
    "to_integer": [
        _function("to_integer(value boolean)", "bigint", "SELECT value::int::bigint"),
        _function("to_integer(value bigint)", "bigint", "SELECT value"),
        _function("to_integer(value numeric)", "bigint", "SELECT trunc(value)::bigint"),
        _function("to_integer(value double precision)", "bigint", "SELECT trunc(value)::bigint"),
        _function("to_integer(value text)", "bigint", r"""
  SELECT CASE WHEN value IS NOT NULL THEN coalesce(substring(value FROM '^\s*([+-]?[0-9]+)'), '0')::bigint END"""),
    ],
    "to_real": [
        _function("to_real(value boolean)", "double precision", "SELECT value::int::double precision"),
        _function("to_real(value double precision)", "double precision", "SELECT value"),
        _function("to_real(value text)", "double precision", r"""
  SELECT CASE WHEN value IS NOT NULL THEN coalesce(
    substring(value FROM '^\s*([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)'), '0')::double precision END"""),
    ],
    "instr": [_function("instr(haystack text, needle text)", "bigint", "SELECT strpos(haystack, needle)::bigint")],
    "group_concat": [
        _function("group_concat_step(state text, value text, separator text)", "text",
                  "SELECT CASE WHEN value IS NULL THEN state WHEN state IS NULL THEN value "
                  "ELSE state || coalesce(separator, '') || value END"),
        _function("group_concat_step(state text, value text)", "text", "SELECT group_concat_step(state, value, ',')"),
        f"CREATE OR REPLACE AGGREGATE {SCHEMA}.group_concat(text, text) "
        f"(SFUNC = {SCHEMA}.group_concat_step, STYPE = text)",
        f"CREATE OR REPLACE AGGREGATE {SCHEMA}.group_concat(text) (SFUNC = {SCHEMA}.group_concat_step, STYPE = text)",
    ],
}
