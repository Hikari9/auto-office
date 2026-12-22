"""The SQL both engines run, and the SQLite wording the Postgres backend still has to translate.

A statement outside `office.storage` is written once. It is either SQL that SQLite and Postgres both accept, or it
uses a construct listed here. `tests/test_storage_dialect.py` reads these lists and fails on anything else, so a
new SQLite-only construct needs either portable SQL or a row here and a translation in the backend.
"""
from __future__ import annotations

#: Constructs the backend rewrites or provides, with what "the same as SQLite" means for each.
TRANSLATED = {
    "?": "positional placeholder; `:name` is the named form, and a literal % in the text stays a literal",
    "IS ?": "null-safe equality with a bound value, also as `IS NOT ?`",
    "LIKE": "case-insensitive for ASCII",
    "json_extract": "the value with its own type, NULL for a missing path",
    "json_valid": "true or false for any text, never an error",
    "json_each": "one row per array element or object member, with `value` and `type`",
    "instr": "1-based position of the second argument in the first, 0 when absent",
    "group_concat": "values joined with ',' or the given separator, NULLs skipped",
    "rowid": "insertion order, on the tables in ROWID_TABLES",
    "AUTOINCREMENT": "in the call-site CREATE TABLE statements: an id that is never reused; their INTEGER is 64-bit "
                     "and their REAL is double precision",
}

#: Tables a statement reads `rowid` from, the web observer's tables included.
ROWID_TABLES = (
    "adapter_trust_acts", "authorizations", "commands", "dispatches", "evidence", "findings", "gates",
    "learned_eligibility", "outbox", "requirements", "route_audit", "runs", "session_bindings", "tasks",
)

# Beyond the statement text, the backend owes SQLite's results: SUM and AVG of integers come back as int and
# float (not Decimal), and text sorts and compares byte by byte.

#: Modules whose statements never reach runs.db through the backend, so they keep SQLite's wording.
OTHER_DATABASES = {
    "src/office/transcripts.py": "reads the harnesses' own transcript databases",
    "scripts/coverage_compare.py": "reads coverage.py data files",
}

#: SQLite-only constructs allowed in one file, and why.
SQLITE_ONLY = {
    "scripts/routing_evidence_report.py": (
        "an offline report over a runs.db file that it hashes; its SQL is printed in docs/routing-evidence-report.md",
        frozenset({"julianday", "typeof", "GLOB", "char", "json_type", "IS column", "boolean aggregate",
                   "boolean context", "ungrouped column"}),
    ),
}
