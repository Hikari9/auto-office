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


def _select_items(tokens: list[Token], depths: list[int]) -> list[tuple[int, int]]:
    """(start, end) token spans of every item of every SELECT list."""
    spans = []
    for i, t in enumerate(tokens):
        if t.upper != "SELECT":
            continue
        depth, start = depths[i], i + 1
        if _word(tokens, start) in ("DISTINCT", "ALL"):
            start += 1
        for j in range(start, len(tokens) + 1):
            end = j == len(tokens) or depths[j] < depth or (depths[j] == depth and tokens[j].upper in (
                "FROM", "WHERE", "UNION", "EXCEPT", "INTERSECT", "ORDER", "GROUP", "LIMIT"))
            if end or (depths[j] == depth and tokens[j].text == ","):
                spans.append((start, j))
                start = j + 1
            if end:
                break
    return spans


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


# -- what a JSON value is compared with
#
# A JSON value reaches Postgres as text, and SQLite compares it by its own type. So each comparison picks the form of
# the JSON side from the other side: a number, a string, or a numeric column (SQLite then reads number-like text as a
# number). A side that cannot be classified is left alone. A wrong or missing classification puts numeric against
# text, which Postgres refuses, so it is an error and never a different answer.

# What may stand right before or after a column for it to be a whole operand: `n + 1` is not a column.
_BEFORE_COLUMN = {"", "(", ",", "WHERE", "AND", "OR", "NOT", "ON", "HAVING", "WHEN", "THEN", "ELSE", "SELECT",
                  "DISTINCT", "BY"}
_AFTER_COLUMN = {"", ")", ",", ";", "AND", "OR", "THEN", "ELSE", "END", "WHEN", "GROUP", "ORDER", "LIMIT", "OFFSET",
                 "WHERE", "JOIN", "LEFT", "INNER", "CROSS", "ON", "UNION", "EXCEPT", "INTERSECT", "HAVING", "AS",
                 "FROM", "WINDOW", "RETURNING"}
_NOT_AN_ALIAS = _AFTER_COLUMN | {"SET", "VALUES", "SELECT", "OUTER", "NATURAL", "USING", "INDEXED", "NOT", "DO"}
_EQUALITY = {"=", "==", "!=", "<>", "IS", "IN"}
_EACH = ("each", "")


class Operand(NamedTuple):
    kind: str = ""   # number | string | numcol | textcol | json | each
    calls: tuple = ()  # json: the (name, closing parenthesis) token spans of its json_extract calls
    at: tuple = ()     # each: the (first, last) tokens of the `value` reference


class _Comparisons:
    def __init__(self, tokens, numbers: set, strings: set, columns: tuple):
        self.tokens, self.numbers, self.strings = tokens, numbers, strings
        self.columns: dict[str, dict[str, bool]] = {}
        for table, column, numeric in columns:
            self.columns.setdefault(table, {})[column] = numeric
        self.sources = self._sources()
        self.aliases = {tokens[i + 1].text.lower() for i, t in enumerate(tokens[:-1]) if t.upper == "AS"}

    def _sources(self) -> dict[str, set]:
        """Every name a column may be qualified with, and what it stands for anywhere in the statement."""
        tokens, found = self.tokens, {}
        ctes = {tokens[i].upper for i in range(1, len(tokens))
                if _word(tokens, i + 1) == "AS" and _word(tokens, i + 2) == "(" and
                _word(tokens, i - 1) in ("WITH", "RECURSIVE", ",")}
        for i, t in enumerate(tokens):
            if t.upper not in ("FROM", "JOIN", "UPDATE", "INTO") or _word(tokens, i - 1) == "DISTINCT":
                continue
            j = i + 1
            while j < len(tokens):
                name, source = "", ("other", "")
                if _word(tokens, j) == "(":
                    end = _close(tokens, j) + 1
                elif tokens[j].kind == "word" and _word(tokens, j) not in _NOT_AN_ALIAS:
                    name, end = tokens[j].text.lower(), j + 1
                    if _word(tokens, end) == ".":
                        name, end = tokens[end + 1].text.lower(), end + 2
                    if _word(tokens, end) == "(" and t.upper != "INTO":
                        source = _EACH if name == "json_each" else source
                        end = _close(tokens, end) + 1
                    elif name.upper() not in ctes:
                        source = ("table", name)
                else:
                    break
                end += _word(tokens, end) == "AS"
                if end < len(tokens) and tokens[end].kind == "word" and _word(tokens, end) not in _NOT_AN_ALIAS:
                    name, end = tokens[end].text.lower(), end + 1
                if name:
                    found.setdefault(name, set()).add(source)
                if t.upper != "FROM" or _word(tokens, end) != ",":
                    break
                j = end + 1
        return found

    def _column(self, first: int, last: int) -> Operand:
        tokens = self.tokens
        if _word(tokens, first - 1) not in _BEFORE_COLUMN | _COMPARISONS | {"IN", "IS", "BETWEEN"} \
                or _word(tokens, last + 1) not in _AFTER_COLUMN | _COMPARISONS | {"IN", "IS", "NOT", "BETWEEN"}:
            return Operand()
        column = tokens[last].text.lower()
        column = ROWID if column == "rowid" else column
        if first != last:
            entries = self.sources.get(tokens[first].text.lower(), set())
            if column == "value" and entries == {_EACH}:
                return Operand("each", at=(first, last))
            owners = [name for kind, name in entries] if all(kind == "table" for kind, _ in entries) else []
        else:
            if column in self.aliases:
                return Operand()
            named = [name for entries in self.sources.values() for kind, name in entries if kind == "table"]
            owners = [name for name in named if column in self.columns.get(name, {})]
            if not owners and column == "value" and any(_EACH in entries for entries in self.sources.values()):
                return Operand("each", at=(first, last))
        kinds = {self.columns.get(name, {}).get(column) for name in owners}
        return Operand("numcol" if kinds == {True} else "textcol" if kinds == {False} else "")

    def _value(self, i: int) -> str:
        """number | string | "" for the literal or parameter at token i."""
        if not 0 <= i < len(self.tokens):
            return ""
        if self.tokens[i].kind == "number" or i in self.numbers:
            return "number"
        return "string" if self.tokens[i].kind == "string" or i in self.strings else ""

    def _case(self, first: int, last: int) -> Operand:
        """A CASE whose every result is a json_extract or NULL is a JSON value."""
        tokens, calls, depth = self.tokens, [], 0
        for i in range(first + 1, last):
            word = _word(tokens, i)
            depth += {"CASE": 1, "END": -1, "(": 1, ")": -1}.get(word, 0)
            if depth or word not in ("THEN", "ELSE"):
                continue
            end = i + 1
            if _word(tokens, i + 1) == "JSON_EXTRACT" and _word(tokens, i + 2) == "(":
                end = _close(tokens, i + 2)
                calls.append((i + 1, end))
            elif _word(tokens, i + 1) != "NULL":
                return Operand()
            if _word(tokens, end + 1) not in ("WHEN", "ELSE", "END"):
                return Operand()
        return Operand("json", calls=tuple(calls)) if calls else Operand()

    def starting(self, i: int) -> tuple[Operand, int]:
        """The operand that starts at token i, and its last token."""
        tokens = self.tokens
        sign = _word(tokens, i) in ("-", "+")
        i += sign
        word = _word(tokens, i)
        if kind := self._value(i):
            return Operand(kind), i
        if i >= len(tokens) or sign:
            return Operand(), i
        if word == ":":
            return Operand(), i + 1
        if word == "(":
            close = _close(tokens, i)
            operand, end = self.starting(i + 1)
            return (operand if end == close - 1 else Operand()), close
        if word == "CASE":
            depth, end = 0, i
            while end < len(tokens) - 1:
                depth += {"CASE": 1, "END": -1}.get(_word(tokens, end), 0)
                if not depth:
                    break
                end += 1
            return self._case(i, end), end
        if _word(tokens, i + 1) == "(":
            end = _close(tokens, i + 1)
            return (Operand("json", calls=((i, end),)) if word == "JSON_EXTRACT" else Operand()), end
        end = i + 2 if _word(tokens, i + 1) == "." else i
        return self._column(i, end), end

    def ending(self, i: int) -> Operand:
        """The operand whose last token is i."""
        tokens = self.tokens
        if i < 0:
            return Operand()
        if tokens[i].text == ")":
            depth, opening = 0, i
            while opening >= 0:
                depth += {")": 1, "(": -1}.get(tokens[opening].text, 0)
                if not depth:
                    break
                opening -= 1
            if _word(tokens, opening - 1) == "JSON_EXTRACT":
                return Operand("json", calls=((opening - 1, i),))
            if opening and tokens[opening - 1].kind == "word" and _word(tokens, opening - 1) not in _BEFORE_COLUMN:
                return Operand()  # another function's result
            operand, end = self.starting(opening + 1)
            return operand if end == i - 1 else Operand()
        if _word(tokens, i) == "END":
            depth, first = 0, i
            while first >= 0:
                depth += {"END": 1, "CASE": -1}.get(_word(tokens, first), 0)
                if not depth:
                    break
                first -= 1
            return self._case(first, i)
        if kind := self._value(i) or (_word(tokens, i - 1) == ":" and self._value(i - 1)):
            return Operand(kind)
        if tokens[i].kind != "word":
            return Operand()
        return self._column(i - 2 if _word(tokens, i - 1) == "." else i, i)

    def _listed(self, opening: int) -> Operand:
        """The right side of IN: the column or value a subquery selects, or a list that is all numbers or all
        strings."""
        tokens = self.tokens
        if _word(tokens, opening + 1) == "SELECT":
            first = opening + 2 + (_word(tokens, opening + 2) in ("DISTINCT", "ALL"))
            operand, end = self.starting(first)
            return operand if _word(tokens, end + 1) in ("FROM", ")", "AS") else Operand()
        kinds, i, close = set(), opening + 1, _close(tokens, opening)
        while i < close:
            operand, end = self.starting(i)
            if _word(tokens, i) != "NULL":
                kinds.add(operand.kind)
            i = end + 2
        return Operand(kinds.pop()) if len(kinds) == 1 and kinds <= {"number", "string"} else Operand()

    def pairs(self):
        """(operator, left operand, right operand) of every comparison."""
        tokens = self.tokens
        for i, t in enumerate(tokens):
            word = t.upper
            if word in _COMPARISONS:
                yield word, self.ending(i - 1), self.starting(i + 1)[0]
            elif word == "IS" and _word(tokens, i + 1 + (_word(tokens, i + 1) == "NOT")) not in _NOT_A_VALUE:
                yield word, self.ending(i - 1), self.starting(i + 1 + (_word(tokens, i + 1) == "NOT"))[0]
            elif word == "IN" and _word(tokens, i + 1) == "(":
                yield word, self.ending(i - 1 - (_word(tokens, i - 1) == "NOT")), self._listed(i + 1)
            elif word == "BETWEEN":
                left = self.ending(i - 1 - (_word(tokens, i - 1) == "NOT"))
                low, end = self.starting(i + 1)
                high = self.starting(end + 2)[0] if _word(tokens, end + 1) == "AND" else Operand()
                if left.kind in ("json", "each") and _form(left, low, word) != _form(left, high, word):
                    yield "MIXED", left, low  # SQLite converts for each bound on its own; one call cannot
                else:
                    yield word, left, low

    def forms(self):
        """(JSON operand, form) for each side that needs one: number | string | affinity | refused."""
        for operator, left, right in self.pairs():
            if operator == "MIXED":
                yield left, "refused"
                continue
            for side, other in ((left, right), (right, left)):
                if side.kind not in ("json", "each"):
                    continue
                if side is right and other.kind in ("json", "each") and operator not in _EQUALITY:
                    continue  # refusing one side of an order between two JSON values is enough
                if form := _form(side, other, operator):
                    yield side, form


def _form(side: Operand, other: Operand, operator: str) -> str:
    """The form the JSON `side` takes against `other`; "" keeps it as the text it is."""
    if other.kind in ("number", "string"):
        return other.kind
    if other.kind == "numcol":
        return "affinity"
    if other.kind == "textcol":
        # SQLite turns a json_extract result into text for a TEXT column, but leaves json_each's `value` its type.
        return "string" if side.kind == "each" else ""
    if other.kind in ("json", "each"):
        return "string" if operator in _EQUALITY else "refused"
    return ""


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


def _rewrite(tokens: list[Token], number_params: frozenset, escape_percent: bool,
             text_params: frozenset = frozenset(), types: tuple = ()) -> list[str]:
    depths = _depths(tokens)
    out = [t.text for t in tokens]
    before: dict[int, list[str]] = {}

    def insert(at: int, text: str) -> None:
        before.setdefault(at, []).append(text)

    params = [i for i, t in enumerate(tokens) if t.text == "?"]
    named = {i: tokens[i + 1].text for i, t in enumerate(tokens[:-1]) if t.text == ":" and tokens[i + 1].kind == "word"}
    def positions(keys: frozenset) -> set:
        found = {params[n] for n in keys if isinstance(n, int) and n < len(params)}
        return found | {i for i, name in named.items() if name in keys}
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
            if whole_items.get(i) == _close(tokens, i + 1) + 1:
                out[i] = "json_extract_value"  # selected as it is: the caller gets the value's own type

    def wrap(first: int, last: int, function: str, more: str = "") -> None:
        before.setdefault(first, []).extend((function, "("))
        before.setdefault(last + 1, []).insert(0, f"{more})")

    def byte_order(last: int) -> None:  # a function's text result takes the database's collation, not SQLite's
        before.setdefault(last + 1, []).append('COLLATE "C"')

    if any(t.upper in ("JSON_EXTRACT", "JSON_EACH") for t in tokens):
        done = set()
        for operand, form in _Comparisons(tokens, positions(number_params), positions(text_params), types).forms():
            for start, end in operand.calls:
                if start not in done:
                    done.add(start)
                    if form == "affinity":
                        out[start] = "json_extract"
                        wrap(start, end, "json_affinity")
                    else:
                        out[start] = "json_needs_cast" if form == "refused" else f"json_extract_{form}"
                        if form == "string":
                            byte_order(end)
            if operand.at and operand.at not in done:
                done.add(operand.at)
                first, last = operand.at
                if form == "affinity":
                    wrap(first, last, "json_affinity")
                elif form == "refused":
                    wrap(first, last, "json_needs_cast")
                else:
                    qualifier = f"{tokens[first].text}." if first != last else ""
                    wrap(first, last, f"json_each_{form}", f", {qualifier}type")
                    if form == "string":
                        byte_order(last)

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


def text_positions(params) -> frozenset:
    items = params.items() if isinstance(params, dict) else enumerate(params)
    return frozenset(key for key, value in items if isinstance(value, str))


@lru_cache(maxsize=1024)
def translate(sql: str, number_params: frozenset = frozenset(), has_params: bool = False,
              text_params: frozenset = frozenset(), types: tuple = ()) -> Statement:
    """`sql` as Postgres takes it. With `has_params` the result is in the driver's `%s` style. `types` is
    (table, column, is numeric) for the columns a statement reading JSON may compare with."""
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
    text = _join(_rewrite(tokens, number_params, has_params, text_params, types))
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
           -- SQLite reads 1e3 as the real number 1000.0, so its text is not the document's
           WHEN 'number' THEN CASE WHEN value::text !~ '[eE]' THEN value::text
                WHEN strpos((value::text)::numeric::text, '.') = 0 THEN (value::text)::numeric::text || '.0'
                ELSE (value::text)::numeric::text END
           ELSE json_minify(value)
         END""")],
    "json_at": [_function("json_at(doc text, path text)", "json", f"""
  DECLARE value json;
  BEGIN{_PARSE}
    RETURN value #> json_path(path);
  END""", language="plpgsql")],
    "json_extract": [_function("json_extract(doc text, path text)", "text",
                               "SELECT json_text(json_at(doc, path))")],
    # Against a number: SQLite orders every string above every number, and never calls them equal.
    "json_extract_number": [_function("json_extract_number(doc text, path text)", "numeric", """
  SELECT CASE json_typeof(v) WHEN 'number' THEN (v::text)::numeric
                             WHEN 'boolean' THEN CASE v::text WHEN 'true' THEN 1 ELSE 0 END
                             WHEN 'null' THEN NULL
                             ELSE CASE WHEN v IS NOT NULL THEN 'Infinity'::numeric END END
  FROM (SELECT json_at(doc, path) AS v) AS found""")],
    # Against a string: a number is never equal to one, and sorts below it. chr(1) marks it.
    "json_extract_string": [_function("json_extract_string(doc text, path text)", "text", """
  SELECT CASE WHEN json_typeof(v) IN ('number', 'boolean') THEN chr(1) || trim_scale(json_text(v)::numeric)::text
              ELSE json_text(v) END
  FROM (SELECT json_at(doc, path) AS v) AS found""")],
    # Against a numeric column: SQLite reads number-like text as a number first.
    "json_affinity": [_function("json_affinity(value text)", "numeric", r"""
  SELECT CASE WHEN value IS NULL THEN NULL
              WHEN value ~ '^\s*[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?\s*$' THEN value::numeric
              ELSE 'Infinity'::numeric END""")],
    "json_each_number": [_function("json_each_number(value text, type text)", "numeric", """
  SELECT CASE WHEN type IN ('integer', 'real', 'true', 'false') THEN value::numeric
              WHEN value IS NOT NULL THEN 'Infinity'::numeric END""")],
    "json_each_string": [_function("json_each_string(value text, type text)", "text", """
  SELECT CASE WHEN type IN ('integer', 'real', 'true', 'false') THEN chr(1) || trim_scale(value::numeric)::text
              ELSE value END""")],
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
