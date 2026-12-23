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


# -- what a JSON value is compared with
#
# A JSON value reaches Postgres as text, and SQLite compares it by its own type. So each comparison picks the form of
# the JSON side from the other side: a number, a string, or a numeric column (SQLite then reads number-like text as a
# number). This fails closed: a comparison whose other side cannot be classified, or that hands the value on through
# a function or a CASE that is not translated, raises instead of comparing two texts.

# What ends one side of a comparison, outside any parenthesis or CASE of its own.
_SIDE_ENDS = _COMPARISONS | {"", ",", ";", "AND", "OR", "NOT", "IS", "IN", "BETWEEN", "LIKE", "GLOB", "WHERE", "ON",
                             "WHEN", "THEN", "ELSE", "SELECT", "DISTINCT", "BY", "SET", "VALUES", "FROM", "JOIN",
                             "LEFT", "INNER", "CROSS", "GROUP", "ORDER", "LIMIT", "OFFSET", "HAVING", "AS", "UNION",
                             "EXCEPT", "INTERSECT", "WINDOW", "RETURNING", "EXISTS", "ASC", "DESC"}
_NOT_AN_ALIAS = _SIDE_ENDS | {"OUTER", "NATURAL", "USING", "INDEXED", "DO", "END", ")"}
_EQUALITY = {"=", "==", "!=", "<>", "IS", "IN"}
_EACH = ("each", "")
# Functions whose result is one of their arguments, so a JSON value goes through them with its type.
_HANDS_ON = {"COALESCE", "IFNULL", "NULLIF", "IIF", "MIN", "MAX", "LIKELY", "UNLIKELY"}
_TEXT_RESULT = {"LOWER", "UPPER", "SUBSTR", "SUBSTRING", "TRIM", "LTRIM", "RTRIM", "REPLACE", "PRINTF", "FORMAT",
                "STRFTIME", "DATE", "TIME", "DATETIME", "GROUP_CONCAT", "CURRENT_TIMESTAMP", "CURRENT_DATE",
                "CURRENT_TIME"}
_NUMBER_RESULT = {"LENGTH", "INSTR", "COUNT", "SUM", "AVG", "TOTAL", "ABS", "ROUND", "UNICODE", "JULIANDAY",
                  "UNIXEPOCH"}


class Operand(NamedTuple):
    # number | string (not empty) | anytext | null | numcol | textcol | json | each | wrapped | listed (an IN list
    # holding a JSON value) | "" (unknown)
    kind: str = ""
    calls: tuple = ()  # json, wrapped: the (name, closing parenthesis) token spans of its json_extract calls
    at: tuple = ()     # each, wrapped: the (first, last) tokens of each `value` reference
    spans: tuple = ()  # the (first, last) tokens of the expressions that are this side of a comparison


class _Comparisons:
    def __init__(self, tokens, numbers: set, strings: set, nulls: set, empties: set, columns: tuple):
        self.tokens, self.numbers, self.strings = tokens, numbers, strings
        self.nulls, self.empties = nulls, empties
        self.columns: dict[str, dict[str, bool]] = {}
        for table, column, numeric in columns:
            self.columns.setdefault(table, {})[column] = numeric
        self.sources = self._sources()
        self.aliases = {tokens[i + 1].text.lower() for i, t in enumerate(tokens[:-1]) if t.upper == "AS"}
        self.carried: set = set()  # names a JSON value is selected as, and so reachable through a subquery
        self.carried = self._carried()

    def _carried(self) -> set:
        tokens, found = self.tokens, set()
        for i, t in enumerate(tokens):
            if t.upper not in ("JSON_EXTRACT", "CASE", "VALUE"):
                continue
            first = i - 2 if t.upper == "VALUE" and _word(tokens, i - 1) == "." else i
            if _word(tokens, first - 1) in ("AS", "."):
                continue
            end = self._primary_end(first)
            if self.handed_on(first, end).kind:
                if t.upper == "VALUE":
                    found.add("value")
                name = end + 1 + (_word(tokens, end + 1) == "AS")
                if name < len(tokens) and tokens[name].kind == "word" and _word(tokens, name) not in _NOT_AN_ALIAS:
                    found.add(tokens[name].text.lower())
        return found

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
        column = tokens[last].text.lower()
        column = ROWID if column == "rowid" else column
        if first != last:
            entries = self.sources.get(tokens[first].text.lower(), set())
            if column == "value" and entries == {_EACH}:
                return Operand("each", at=((first, last),))
            if column in self.carried and ("other", "") in entries:
                return Operand("wrapped", at=((first, last),))  # through a subquery its type is lost
            owners = [name for kind, name in entries] if all(kind == "table" for kind, _ in entries) else []
        else:
            named = [name for entries in self.sources.values() for kind, name in entries if kind == "table"]
            owners = [name for name in named if column in self.columns.get(name, {})]
            if not owners and column == "value" and any(_EACH in entries for entries in self.sources.values()):
                return Operand("each", at=((first, last),))
            if not owners and column in self.carried:
                return Operand("wrapped", at=((first, last),))
            if column in self.aliases:
                return Operand()
        kinds = {self.columns.get(name, {}).get(column) for name in owners}
        return Operand("numcol" if kinds == {True} else "textcol" if kinds == {False} else "")

    def _value(self, i: int) -> str:
        """number | string | anytext | null | "" for the literal or parameter at token i."""
        if not 0 <= i < len(self.tokens):
            return ""
        token = self.tokens[i]
        if token.kind == "number" or i in self.numbers:
            return "number"
        if token.upper == "NULL" or i in self.nulls:
            return "null"
        if i in self.empties or (token.kind == "string" and token.text == "''"):
            return "anytext"
        return "string" if token.kind == "string" or i in self.strings else ""

    # -- the extent of an expression

    def _side(self, i: int, step: int) -> int:
        """The far end of the side of a comparison that starts at i and runs in direction `step`."""
        opening, closing = ({"(", "CASE"}, {")", "END"}) if step == 1 else ({")", "END"}, {"(", "CASE"})
        depth, j = 0, i
        while 0 <= j < len(self.tokens):
            word = _word(self.tokens, j)
            if word in opening:
                depth += 1
            elif word in closing:
                if not depth:
                    break
                depth -= 1
            elif not depth and word in _SIDE_ENDS:
                break
            j += step
        return j - step

    def left_of(self, i: int) -> Operand:
        """The side of a comparison that ends just before token i."""
        first = self._side(i - 1, -1)
        return self.classify(first, i - 1)._replace(spans=((first, i - 1),))

    def right_of(self, i: int) -> tuple[Operand, int]:
        """The side of a comparison that starts at token i, and its last token."""
        end = self._side(i, 1)
        return self.classify(i, end)._replace(spans=((i, end),)), end

    def _primary_end(self, i: int) -> int:
        """The last token of the literal, parameter, name, call, parenthesis or CASE that starts at i."""
        tokens = self.tokens
        word = _word(tokens, i)
        if word == ":":
            return i + 1
        if word == "(":
            return _close(tokens, i)
        if word == "CASE":
            depth, end = 0, i
            while end < len(tokens) - 1:
                depth += {"CASE": 1, "END": -1}.get(_word(tokens, end), 0)
                if not depth:
                    break
                end += 1
            return end
        if _word(tokens, i + 1) == "(":
            return _close(tokens, i + 1)
        return i + 2 if _word(tokens, i + 1) == "." else i

    def _arguments(self, opening: int, closing: int) -> list[tuple[int, int]]:
        found, start, depth = [], opening + 1, 0
        for i in range(opening + 1, closing):
            word = _word(self.tokens, i)
            depth += {"(": 1, ")": -1, "CASE": 1, "END": -1}.get(word, 0)
            if word == "," and not depth:
                found.append((start, i - 1))
                start = i + 1
        return found + [(start, closing - 1)]

    def _results(self, first: int, last: int) -> list[tuple[int, int]]:
        """The result expressions of the CASE spanning first..last."""
        found, start, depth = [], None, 0
        for i in range(first + 1, last + 1):
            word = _word(self.tokens, i)
            if not depth and word in ("WHEN", "ELSE", "END") and start is not None:
                found.append((start, i - 1))
                start = None
            if not depth and word in ("THEN", "ELSE"):
                start = i + 1
            depth += {"CASE": 1, "END": -1, "(": 1, ")": -1}.get(word, 0)
        return found

    def _arms(self, opening: int, closing: int) -> list[int]:
        """Where the first item of each arm of the SELECT in these parentheses starts."""
        tokens, depths = self.tokens, _depths(self.tokens)
        return [i + 1 + (_word(tokens, i + 1) in ("DISTINCT", "ALL")) for i in range(opening + 1, closing)
                if _word(tokens, i) == "SELECT" and depths[i] == depths[opening + 1]]

    def handed_on(self, first: int, last: int) -> Operand:
        """The JSON values that are, with their type, a possible result of the expression first..last."""
        tokens, parts = self.tokens, []
        if first > last:
            return Operand()
        word = _word(tokens, first)
        end = self._primary_end(first)
        if word == "+":
            return self.handed_on(first + 1, last)
        if end != last:
            return Operand()  # an operator's result has a type of its own
        if word == "JSON_EXTRACT" and _word(tokens, first + 1) == "(":
            return Operand("json", calls=((first, last),))
        if word == "CASE":
            parts = self._results(first, last)
        elif word == "(":
            if _word(tokens, first + 1) == "SELECT":
                parts = [(start, self._side(start, 1)) for start in self._arms(first, last)]
            else:
                parts = [(first + 1, last - 1)]
        elif _word(tokens, first + 1) == "(":
            if word not in _HANDS_ON:
                return Operand()
            parts = self._arguments(first + 1, last)
        elif tokens[first].kind == "word" and word != ":":
            found = self._column(first, last)
            return found if found.kind in ("each", "wrapped") else Operand()
        calls, at = [], []
        for a, b in parts:
            inner = self.handed_on(a, b)
            calls.extend(inner.calls)
            at.extend(inner.at)
        return Operand("wrapped", tuple(calls), tuple(at)) if calls or at else Operand()

    def _case(self, first: int, last: int) -> Operand:
        """A searched CASE whose every result is a json_extract or NULL is itself a JSON value."""
        results = self._results(first, last)
        calls = [(a, b) for a, b in results
                 if _word(self.tokens, a) == "JSON_EXTRACT" and self._primary_end(a) == b]
        if _word(self.tokens, first + 1) == "WHEN" and calls \
                and len(calls) + sum(a == b and _word(self.tokens, a) == "NULL" for a, b in results) == len(results):
            return Operand("json", calls=tuple(calls))
        return self.handed_on(first, last)

    def classify(self, first: int, last: int) -> Operand:
        """What the expression spanning first..last is, to the comparison it is one side of."""
        tokens = self.tokens
        if not 0 <= first <= last < len(tokens):
            return Operand()
        word = _word(tokens, first)
        if word in ("+", "-") and first < last:
            inner = self.classify(first + 1, last)
            if word == "-":
                return inner if inner.kind == "number" else Operand()
            # SQLite's unary plus keeps the value and drops the column's affinity
            kind = {"numcol": "number", "textcol": "anytext"}.get(inner.kind, inner.kind)
            return inner._replace(kind=kind)
        end = self._primary_end(first)
        if end != last:  # operators: concatenation gives text, arithmetic a number
            words, i = set(), end + 1
            while i <= last:
                words.add(_word(tokens, i))
                i = self._primary_end(i + 1) + 1 if i < last else i + 1
            if words & {"||", "|"}:
                return Operand("anytext")
            return Operand("number") if words and words <= {"+", "-", "*", "/", "%"} else Operand()
        if kind := self._value(first):
            return Operand(kind)
        if word == ":":
            return Operand()
        if word == "CASE":
            return self._case(first, last)
        if word == "(":
            if _word(tokens, first + 1) == "SELECT":
                return self.handed_on(first, last)
            return self.classify(first + 1, last - 1)
        if _word(tokens, first + 1) == "(":
            if word == "JSON_EXTRACT":
                return Operand("json", calls=((first, last),))
            if word == "CAST":
                cast_to = _word(tokens, last - 1)
                return Operand("numcol" if cast_to in ("INTEGER", "INT", "REAL", "NUMERIC") else
                               "textcol" if cast_to == "TEXT" else "")
            found = self.handed_on(first, last)
            if found.kind:
                return found
            return Operand("anytext" if word in _TEXT_RESULT else "number" if word in _NUMBER_RESULT else "")
        if word in _TEXT_RESULT:
            return Operand("anytext")
        return self._column(first, last) if tokens[first].kind == "word" else Operand()

    def _listed(self, opening: int) -> Operand:
        """The right side of IN: the column or value a subquery selects, or a list that is all numbers or all
        strings."""
        tokens, close = self.tokens, _close(self.tokens, opening)
        if _word(tokens, opening + 1) == "SELECT":
            arms = [self.right_of(start)[0] for start in self._arms(opening, close)]
            if len(arms) == 1:
                return arms[0]
            # A compound select has one form for all its arms, which nothing here translates.
            calls = tuple(call for arm in arms for call in arm.calls)
            at = tuple(ref for arm in arms for ref in arm.at)
            return Operand("wrapped", calls, at) if calls or at else Operand()
        spans = self._arguments(opening, close)
        if _word(tokens, opening + 1) == "VALUES":  # each item is a row of one value
            spans = [(a + (_word(tokens, a) == "VALUES") + 1, b - 1) for a, b in spans]
        items = [(span, self.classify(*span)) for span in spans]
        calls = tuple(call for _, item in items for call in item.calls)
        at = tuple(ref for _, item in items for ref in item.at)
        if calls or at:
            return Operand("listed", calls, at)
        kinds = {item.kind for _, item in items} - {"null"}
        if not kinds:
            return Operand("null")
        if kinds == {"number"}:
            return Operand("number")
        if not kinds <= {"string", "anytext"}:
            return Operand()
        return Operand("anytext" if "anytext" in kinds else "string",
                       spans=tuple(span for span, item in items if item.kind != "null"))

    def _assigns(self, i: int) -> bool:
        """Whether the `=` at i sets a column (UPDATE ... SET) and compares nothing."""
        tokens = self.tokens
        j = i - 2
        if _word(tokens, j) == ".":
            j -= 2
        if _word(tokens, j) not in ("SET", ","):
            return False
        depth = 0
        while j >= 0:
            word = _word(tokens, j)
            depth += {")": 1, "END": 1, "(": -1, "CASE": -1}.get(word, 0)
            if depth < 0 or (not depth and word in ("WHERE", "SELECT", "HAVING", "VALUES")):
                return False
            if not depth and word == "SET":
                return True
            j -= 1
        return False

    def pairs(self):
        """Every comparison as (operator, left operand, right operand, the other bound of a BETWEEN or None)."""
        tokens = self.tokens
        for i, t in enumerate(tokens):
            word = t.upper
            negated = _word(tokens, i - 1) == "NOT"
            if word in _COMPARISONS:
                if word != "=" or not self._assigns(i):
                    yield word, self.left_of(i), self.right_of(i + 1)[0], None
            elif word == "IS":
                start = i + 1 + (_word(tokens, i + 1) == "NOT")
                if _word(tokens, start) == "DISTINCT" and _word(tokens, start + 1) == "FROM":
                    start += 2
                if _word(tokens, start) not in _NOT_A_VALUE:
                    yield word, self.left_of(i), self.right_of(start)[0], None
            elif word == "IN" and _word(tokens, i + 1) == "(":
                yield word, self.left_of(i - negated), self._listed(i + 1), None
            elif word == "BETWEEN":
                left = self.left_of(i - negated)
                low, end = self.right_of(i + 1)
                high = self.right_of(end + 2)[0] if _word(tokens, end + 1) == "AND" else Operand()
                forms = {_form(left, bound, word) for bound in (low, high) if bound.kind != "null"}
                if left.kind in ("json", "each") and len(forms) > 1:
                    yield "MIXED", left, low, high  # SQLite converts for each bound on its own; one call cannot
                else:
                    yield word, left, low, high
                    yield word, left, high, low
            elif word == "CASE" and _word(tokens, i + 1) != "WHEN":  # CASE x WHEN y compares x with each y
                end = self._primary_end(i)
                operand = self.handed_on(i + 1, self._side(i + 1, 1))
                others = [self.right_of(j + 1)[0] for j in range(i + 1, end) if _word(tokens, j) == "WHEN"]
                for found in [operand] + [o for o in others if o.kind in ("json", "each", "wrapped")]:
                    if found.kind:
                        yield "CASE", found._replace(kind="wrapped"), Operand(), None

    def forms(self):
        """(operand, form) for each side that needs one. A JSON side takes number | string | affinity | refused;
        the text it is compared with in the string form takes "peer"."""
        for operator, left, right, bound in self.pairs():
            if operator == "MIXED":
                yield left, "refused"
                continue
            for side, other in ((left, right), (right, left)):
                # SQLite gives the items of an IN list the type of a column on the left, and of nothing else.
                if side.kind == "wrapped" or (side.kind == "listed" and other.kind != "textcol"):
                    yield side, "refused"
                if side.kind not in ("json", "each") or other.kind == "wrapped":
                    continue
                if side is right and other.kind in ("json", "each") and operator not in _EQUALITY:
                    continue  # refusing one side of an order between two JSON values is enough
                if form := _form(side, other, operator):
                    yield side, form
                    if form == "string":  # the text beside it, and a BETWEEN's other bound, take the same escape
                        for peer in (other, bound):
                            if peer and peer.kind in ("string", "anytext", "textcol"):
                                yield peer, "peer"
                        if bound and bound.kind not in ("string", "anytext", "textcol", "json", "each", "null"):
                            yield side, "refused"  # a bound that cannot be escaped


def _form(side: Operand, other: Operand, operator: str) -> str:
    """The form the JSON `side` takes against `other`; "" keeps it as the text it is."""
    ordering = operator not in _EQUALITY
    if other.kind in ("number", "null"):
        return "number" if other.kind == "number" else ""
    if other.kind == "numcol":
        return "affinity"
    if other.kind == "textcol" and side.kind == "json":
        return ""  # SQLite turns a json_extract result into text for a TEXT column
    # A number in the string form sorts above the empty string and below every other, so an order against a string
    # that may be empty has no translation. SQLite leaves json_each's `value` its type against a TEXT column.
    if other.kind == "string" or (not ordering and other.kind in ("anytext", "textcol", "json", "each")):
        return "string"
    return "refused"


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
             text_params: frozenset = frozenset(), types: tuple = (), null_params: frozenset = frozenset(),
             empty_params: frozenset = frozenset()) -> list[str]:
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

    def wrap(first: int, last: int, function: str, more: str = "") -> None:
        before.setdefault(first, []).extend((function, "("))
        before.setdefault(last + 1, []).insert(0, f"{more})")

    def each(first: int, last: int, form: str) -> None:
        """A json_each `value` reference read by its type, which sits beside it."""
        qualifier = f"{tokens[first].text}." if first != last else ""
        wrap(first, last, f"json_each_{form}", f", {qualifier}type")

    reader = None
    if any(t.upper in ("JSON_EXTRACT", "JSON_EACH") for t in tokens):
        reader = _Comparisons(tokens, positions(number_params), positions(text_params), positions(null_params),
                              positions(empty_params), types)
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

    def byte_order(first: int, last: int) -> None:
        """A function's text result takes the database's collation, not SQLite's. The parentheses are for the low
        bound of a BETWEEN, where Postgres takes no COLLATE. Call it before wrapping the same span."""
        before.setdefault(first, []).append("(")
        before.setdefault(last + 1, [])[:0] = ['COLLATE "C"', ")"]

    def json_order(found: Operand, first: int, last: int, stop: int) -> None:
        """Sort a plain json_extract or json_each value as SQLite does: by number, then strings by their bytes.
        Anything else raises, because as text 10 would sort before 9."""
        if found.kind == "json" and found.calls == ((first, last),):
            arguments = tokens[first + 1:last + 1]
            # The arguments are written twice, which neither a parameter nor a rewritten expression survives.
            plain = all((t.kind in ("word", "string", "number") or t.text in (".", ",")) and "%" not in t.text
                        for t in arguments[1:-1])  # no parameter, no call
            written, number = _join(arguments), "json_extract_number"
        elif found.kind == "each" and found.at == ((first, last),):
            kind_of = f"{tokens[first].text}.type" if first != last else "type"
            plain, number = True, "json_each_number"
            written = f"({_join(tokens[first:last + 1])}, {kind_of})"
        else:
            plain = False
        if not plain:
            wrap(first, last, "json_needs_cast")
            return
        order = [_word(tokens, k) for k in range(last + 1, stop)]
        if "NULLS" not in order:
            order += ["NULLS", "LAST" if "DESC" in order else "FIRST"]
        insert(first, f"{number} {written} {' '.join(order)},")
        byte_order(first, last)
        if found.kind == "json":
            out[first] = "json_extract_string"
        else:
            each(first, last, "string")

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
                if reader is not None and _word(tokens, end - 1) == "INTEGER":
                    # a JSON number is cast as a number: as text, 1.0e-05 would read as 1
                    inner = reader.handed_on(i + 2, end - 3)
                    for first, _ in inner.calls:
                        out[first] = "json_extract_integer"
                    for first, last in inner.at:
                        each(first, last, "integer")
        elif word in ("MIN", "MAX") and reader is not None and _word(tokens, i + 1) == "(" \
                and reader.handed_on(i, _close(tokens, i + 1)).kind:
            wrap(i, _close(tokens, i + 1), "json_needs_cast")  # it would compare numbers as text
        elif word == "ORDER" and _word(tokens, i + 1) == "BY":
            depth, start, j = depths[i], i + 2, i + 2
            while True:
                stop = j >= len(tokens) or depths[j] < depth or (depths[j] == depth and (
                    tokens[j].upper in _ORDER_END or tokens[j].text == ";"))
                if stop or (depths[j] == depth and tokens[j].text == ","):
                    if reader is not None and j > start:
                        end = j - 1
                        while end > start and _word(tokens, end) in ("ASC", "DESC", "NULLS", "FIRST", "LAST"):
                            end -= 1
                        # A selected item's own alias stays: that column keeps the value's type.
                        alias = end == start and tokens[start].text.lower() in reader.aliases
                        if not alias and (found := reader.handed_on(start, end)).kind:
                            json_order(found, start, end, j)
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

    if reader is not None:
        found: dict = {}  # a call or a reference -> the forms its comparisons ask for
        for operand, form in reader.forms():
            if form == "peer":
                for span in operand.spans:
                    found[("peer", span)] = {form}
                continue
            for span in operand.calls:
                found.setdefault(("call", span), set()).add(form)
            for span in operand.at:
                found.setdefault(("value", span), set()).add(form)
        for (what, (first, last)), forms in found.items():
            form = forms.pop() if len(forms) == 1 else "refused"  # one expression cannot take two forms
            if what == "peer":
                byte_order(first, last)
                wrap(first, last, "json_each_string", ", 'text'")
            elif what == "call":
                if form == "affinity":
                    out[first] = "json_extract"
                    wrap(first, last, "json_affinity")
                else:
                    out[first] = "json_needs_cast" if form == "refused" else f"json_extract_{form}"
                    if form == "string":
                        byte_order(first, last)
            elif form == "affinity":
                wrap(first, last, "json_affinity")
            elif form == "refused":
                wrap(first, last, "json_needs_cast")
            else:
                if form == "string":
                    byte_order(first, last)
                each(first, last, form)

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
    """Which parameters are strings that are not empty."""
    items = params.items() if isinstance(params, dict) else enumerate(params)
    return frozenset(key for key, value in items if isinstance(value, str) and value)


def null_positions(params) -> frozenset:
    items = params.items() if isinstance(params, dict) else enumerate(params)
    return frozenset(key for key, value in items if value is None)


def empty_positions(params) -> frozenset:
    items = params.items() if isinstance(params, dict) else enumerate(params)
    return frozenset(key for key, value in items if value == "")


@lru_cache(maxsize=1024)
def translate(sql: str, number_params: frozenset = frozenset(), has_params: bool = False,
              text_params: frozenset = frozenset(), types: tuple = (), null_params: frozenset = frozenset(),
              empty_params: frozenset = frozenset()) -> Statement:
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
    text = _join(_rewrite(tokens, number_params, has_params, text_params, types, null_params, empty_params))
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
    # SQLite's text of a REAL (%!.15g): 15 significant digits, always a point, an exponent below -4 and from 15 up.
    "json_real_text": [_function("json_real_text(value double precision)", "text", r"""
  SELECT CASE
           WHEN value = 0 THEN '0.0'
           WHEN exponent < -4 OR exponent >= 15 THEN
             regexp_replace(mantissa, '([0-9])0+$', '\1') || 'e' || CASE WHEN exponent < 0 THEN '-' ELSE '+' END
             || CASE WHEN abs(exponent) < 10 THEN '0' ELSE '' END || abs(exponent)::text
           ELSE regexp_replace(trim_scale(round(mantissa::numeric * power(10::numeric, exponent),
                                                greatest(14 - exponent, 0)))::text, '^(-?[0-9]+)$', '\1.0')
         END
  FROM (SELECT split_part(written, 'e', 1) AS mantissa, split_part(written, 'e', 2)::int AS exponent
        FROM (SELECT ltrim(to_char(value, '9.99999999999999EEEE')) AS written) AS w) AS parts""")],
    "json_text": [_function("json_text(value json)", "text", """
  SELECT CASE json_typeof(value)
           WHEN 'null' THEN NULL
           WHEN 'string' THEN value #>> '{}'
           WHEN 'boolean' THEN CASE value::text WHEN 'true' THEN '1' ELSE '0' END
           -- SQLite reads 1.50 and 1e3 as real numbers, so their text is not the document's
           WHEN 'number' THEN CASE WHEN value::text !~ '[.eE]' THEN value::text
                                   ELSE json_real_text(value::text::double precision) END
           ELSE json_minify(value)
         END""")],
    "json_at": [_function("json_at(doc text, path text)", "json", f"""
  DECLARE value json;
  BEGIN{_PARSE}
    RETURN value #> json_path(path);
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
    "json_extract": [_function("json_extract(doc text, path text)", "text",
                               "SELECT json_text(json_at(doc, path))")],
    # Against a number: SQLite orders every string above every number, and never calls them equal.
    "json_extract_number": [_function("json_extract_number(doc text, path text)", "numeric", """
  SELECT CASE json_typeof(v) WHEN 'number' THEN (v::text)::numeric
                             WHEN 'boolean' THEN CASE v::text WHEN 'true' THEN 1 ELSE 0 END
                             WHEN 'null' THEN NULL
                             ELSE CASE WHEN v IS NOT NULL THEN 'Infinity'::numeric END END
  FROM (SELECT json_at(doc, path) AS v) AS found""")],
    # Against a string or another JSON value: a number is never equal to a string, and sorts below it. chr(1) ||
    # chr(1) marks it, and a string that starts with chr(1) takes chr(1) || chr(2) first, so none reads as a number and
    # the strings keep their order. The text such a value is compared with goes through json_each_string too.
    "json_each_string": [_function("json_each_string(value text, type text)", "text", """
  SELECT CASE WHEN type IN ('integer', 'real', 'true', 'false') THEN chr(1) || chr(1) || trim_scale(value::numeric)::text
              WHEN starts_with(value, chr(1)) THEN chr(1) || chr(2) || value
              ELSE value END""")],
    "json_extract_string": [_function("json_extract_string(doc text, path text)", "text", """
  SELECT json_each_string(json_text(v), json_type_of(v)) FROM (SELECT json_at(doc, path) AS v) AS found""")],
    # Against a numeric column: SQLite reads number-like text as a number first.
    "json_affinity": [_function("json_affinity(value text)", "numeric", r"""
  SELECT CASE WHEN value IS NULL THEN NULL
              WHEN value ~ '^\s*[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?\s*$' THEN value::numeric
              ELSE 'Infinity'::numeric END""")],
    "json_each_number": [_function("json_each_number(value text, type text)", "numeric", """
  SELECT CASE WHEN type IN ('integer', 'real', 'true', 'false') THEN value::numeric
              WHEN value IS NOT NULL THEN 'Infinity'::numeric END""")],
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
    # CAST(.. AS INTEGER): a number towards zero, within a bigint; anything else by its leading digits.
    "json_extract_integer": [_function("json_extract_integer(doc text, path text)", "bigint", """
  SELECT CASE json_typeof(v) WHEN 'number' THEN trunc(greatest(least((v::text)::numeric, 9223372036854775807),
                                                             -9223372036854775808))::bigint
                             ELSE to_integer(json_text(v)) END
  FROM (SELECT json_at(doc, path) AS v) AS found""")],
    "json_each_integer": [_function("json_each_integer(value text, type text)", "bigint", """
  SELECT CASE WHEN type = 'real' THEN trunc(greatest(least(value::numeric, 9223372036854775807),
                                                     -9223372036854775808))::bigint
              ELSE to_integer(value) END""")],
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
