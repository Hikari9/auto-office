"""Every write transaction names its run and its cross-run rules, and docs/storage-locking.md lists them all.

SQLite ignores the scope, so no SQLite run can fail on a wrong one. These checks read the source instead: the list
matches the code, a path every process runs is never machine-wide, a nested transaction asks for no more than its
caller holds, and SQL that touches state shared by runs sits under that state's rule.
"""
from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from pathlib import Path

import pytest

from office import storage_rules as rules_module
from tests import txn_guard

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "src" / "office"
DOC = ROOT / "docs" / "storage-locking.md"
BUNDLES = ("DISPATCHING", "RUN_END", "TRIAL_EVENTS")
MACHINE, PASSTHROUGH = "machine", "caller's"

# Modules whose every transaction is on a path that must not stall other runs.
NEVER_MACHINE_MODULES = ("submit", "dispatch", "jobs", "gates", "guide", "root_wake", "hooks")

# Writing one of these needs the rule: another run reads or writes the same rows. Any of the rules listed will do.
WRITE_RULES = {
    "route_cooldowns": ("ROUTE_COOLDOWNS",), "route_cooldown_resets": ("ROUTE_COOLDOWNS",),
    "route_probes": ("ROUTE_PROBES",), "route_probe_reservations": ("ROUTE_PROBES",),
    "route_trials": ("TRIAL_LIMITS",), "hydrogen_trial_opportunities": ("TRIAL_LIMITS",),
    "route_discovery_events": ("TRIAL_LIMITS", "ROUTE_PROBES", "ROUTE_LEARNING"),
    "session_bindings": ("SESSION_BINDING",),
    "route_override_claims": ("OVERRIDE_RECEIPTS",), "route_override_uses": ("OVERRIDE_RECEIPTS",),
    "learned_eligibility": ("ROUTE_LEARNING",), "route_attributions": ("ROUTE_LEARNING",),
    "route_audit_retention": ("ROUTE_LEARNING",),
    "sched_items": ("QUEUE",), "sched_state": ("QUEUE",), "commands": ("WEB_COMMANDS",),
    "capability_proofs": ("CAPABILITY_TRUST",), "adapter_trust_acts": ("CAPABILITY_TRUST",),
    # A new dispatch takes room on its route; updating one does not.
    "new dispatches": ("ROUTE_CONCURRENCY",),
}

# A function that decides from other runs' rows: a transaction that reaches it holds the rule before the read.
DECIDING_READS = {
    ("routing", "_concurrency_snapshot"): "ROUTE_CONCURRENCY",
    ("hydrogen_trials", "book"): "TRIAL_LIMITS",
    ("hydrogen_trials", "book_canary"): "TRIAL_LIMITS",
    ("route_probe", "rolling"): "TRIAL_LIMITS",
    ("route_override", "record_use"): "OVERRIDE_RECEIPTS",
    ("discovery", "executor_session_dispatch"): "SESSION_BINDING",
    ("route_learning", "compact_route_audit"): "ROUTE_LEARNING",
    ("routing", "filled_since"): "ROUTE_CONCURRENCY",
    ("dispatch", "note_daily_budget"): "ROUTE_CONCURRENCY",
}

# X9 is about what a function does, which no table implies: each of these starts, settles, lands, closes or prunes a run
# in a repository other runs may share, so one of its transactions holds the repository rule.
REPOSITORY_SITES = (
    ("lifecycle", "start"), ("lifecycle", "resume"), ("lifecycle", "settle"), ("lifecycle", "settle_repository"),
    ("lifecycle", "close"), ("lifecycle", "abandon"), ("lifecycle", "_close_landed_externally"),
    ("land", "_record"), ("land", "_record_deployed"), ("land", "_rebase_locked"), ("prune", "_prune_one"),
)


# Outside office.storage a write transaction starts only through db.transaction, so the inventory sees it. These two
# begin a deferred read snapshot.
RAW_BEGINS_ALLOWED = {("context_snapshot", "snapshot"), ("web.observer", "read_snapshot")}


def _modules() -> dict[str, ast.Module]:
    return {".".join(p.relative_to(SOURCE).with_suffix("").parts): ast.parse(p.read_text(encoding="utf-8"))
            for p in sorted(SOURCE.rglob("*.py"))}


def _called(call: ast.Call) -> str | None:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", None)


def _is_transaction(call: ast.Call) -> bool:
    return _called(call) in ("transaction", "try_transaction")


def _scope(call: ast.Call) -> tuple[str | None, tuple[str, ...]] | None:
    """(the run expression, rule values) of one call; None when it passes its caller's scope on."""
    if any(k.arg is None for k in call.keywords):
        return None
    first = 2 if _called(call) == "try_transaction" else 1
    named = {k.arg: k.value for k in call.keywords}
    run = named.get("run_id") or (call.args[first] if len(call.args) > first else None)
    held = named.get("rules") or (call.args[first + 1] if len(call.args) > first + 1 else None)
    value = () if held is None else eval(compile(ast.Expression(held), "rules", "eval"),  # noqa: S307 - our own source
                                         {"storage_rules": rules_module})
    named_run = run is not None and not (isinstance(run, ast.Constant) and run.value is None)
    return ast.unparse(run) if named_run else None, rules_module.ordered(value)


def _label(scope) -> str:
    if scope is None:
        return PASSTHROUGH
    run, held = scope
    parts, left = ["run"] if run else [], list(held)
    for name in BUNDLES:
        bundle = getattr(rules_module, name)
        if set(bundle) <= set(left):
            parts.append(name)
            left = [r for r in left if r not in bundle]
    return " + ".join(parts + left) or MACHINE


class Code:
    """The transaction call sites of src/office, and which functions each block reaches."""

    def __init__(self):
        self.modules = _modules()
        self.constants = {(module, target.id): node.value.value for module, tree in self.modules.items() for node in tree.body
                          if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                          and isinstance(node.value.value, str) for target in node.targets if isinstance(target, ast.Name)}
        self.functions: dict[tuple[str, str], ast.AST] = {}
        self.sites: list[tuple[str, str, ast.Call, ast.With | None]] = []
        self.aliases = {name: self._aliases(tree) for name, tree in self.modules.items()}
        for module, tree in self.modules.items():
            self._walk(module, tree, [])
        self.blocks = [(m, f, _scope(call), block.body) for m, f, call, block in self.sites
                       if block is not None and _scope(call) is not None] + self._wrapped()

    def _aliases(self, tree) -> dict[str, tuple]:
        out = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "office":
                base = node.module.partition(".")[2]
                for name in node.names:
                    full = f"{base}.{name.name}" if base else name.name
                    out[name.asname or name.name] = ("module", full) if full in self.modules else ("name", (base, name.name))
        return out

    def _wrapped(self) -> list:
        """Blocks opened through a wrapper: a context manager of our own that yields inside its transaction."""
        wrappers = {(m, f): _scope(call) for m, f, call, block in self.sites
                    if block is not None and _scope(call) is not None
                    and any(isinstance(d, ast.Attribute) and d.attr == "contextmanager"
                            for d in self.functions[m, f].decorator_list)}
        out = []
        for (module, function), node in self.functions.items():
            for child in ast.walk(node):
                if isinstance(child, ast.With):
                    for item in child.items:
                        if isinstance(item.context_expr, ast.Call):
                            key = self.resolve(item.context_expr, module, function)
                            if key in wrappers:
                                out.append((module, function, wrappers[key], child.body))
        return out

    def _walk(self, module, node, qual, blocks=None, within=None):
        for child in ast.iter_child_nodes(node):
            inner = qual
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = [*qual, child.name]
                if not isinstance(child, ast.ClassDef):
                    self.functions[module, ".".join(inner)] = child
            if isinstance(child, ast.With):
                within = child
                blocks = {id(item.context_expr): child for item in child.items}
                for extra in ast.walk(child):  # `with a if x else b:` opens its block from either arm
                    for item in child.items:
                        if isinstance(item.context_expr, ast.IfExp):
                            blocks[id(item.context_expr.body)] = blocks[id(item.context_expr.orelse)] = child
                    break
            if isinstance(child, ast.Call) and _is_transaction(child):
                entered = isinstance(node, ast.Call) and _called(node) == "enter_context"  # held to the enclosing `with`'s end
                self.sites.append((module, ".".join(qual), child, within if entered else (blocks or {}).get(id(child))))
            self._walk(module, child, inner, blocks, within)

    def resolve(self, call: ast.Call, module: str, qual: str) -> tuple[str, str] | None:
        func, aliases = call.func, self.aliases[module]
        if isinstance(func, ast.Name):
            parts = qual.split(".")
            for i in range(len(parts), -1, -1):
                if (key := (module, ".".join([*parts[:i], func.id]))) in self.functions:
                    return key
            kind, target = aliases.get(func.id, (None, None))
            return target if kind == "name" and target in self.functions else None
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            kind, target = aliases.get(func.value.id, (None, None))
            if kind == "module" and (target, func.attr) in self.functions:
                return target, func.attr
        return None

    def reached(self, module: str, qual: str, body: list[ast.stmt]) -> tuple[set, list]:
        """The functions a block calls, directly or through them, and every node of the block and of those functions."""
        seen: set[tuple[str, str]] = set()
        nodes, todo = [], [(module, qual, body)]
        while todo:
            owner, where, statements = todo.pop()
            for statement in statements:
                for node in ast.walk(statement):
                    nodes.append((owner, where, node))
                    if isinstance(node, ast.Call) and not _is_transaction(node):
                        key = self.resolve(node, owner, where)
                        if key and key not in seen:
                            seen.add(key)
                            todo.append((*key, self.functions[key].body))
        return seen, nodes


@functools.cache
def code() -> Code:
    return Code()


def _sql(owner: str, node) -> str:
    if isinstance(node, ast.Name):
        return code().constants.get((owner, node.id), "")
    return _text(node)


def _listed() -> Counter:
    rows = Counter()
    table = DOC.read_text(encoding="utf-8").split("<!-- inventory -->")[1]
    for line in table.splitlines():
        cells = [c.strip().strip("`") for c in line.split("|")[1:-1]]
        if len(cells) == 5 and cells[4].isdigit():
            rows[cells[0], cells[1], cells[2], cells[3]] += int(cells[4])
    return rows


def _actual() -> Counter:
    return Counter((module, function, (_scope(call) or (None,))[0] or "-", _label(_scope(call)))
                   for module, function, call, _ in code().sites)


def test_the_document_lists_every_transaction_site_with_its_scope():
    listed, actual = _listed(), _actual()
    missing, gone = actual - listed, listed - actual
    assert not missing and not gone, (f"docs/storage-locking.md is out of date.\n  in the code only: {sorted(missing.items())}"
                                      f"\n  in the document only: {sorted(gone.items())}")


def _raw_begins(modules: dict[str, ast.Module]) -> set[tuple[str, str]]:
    """Where a module outside office.storage runs BEGIN itself. BEGIN IMMEDIATE and BEGIN EXCLUSIVE are always
    reported: only a deferred BEGIN may be on the allowed list."""
    found = set()

    def walk(module, node, qual):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call) and _called(child) in ("execute", "executescript") and child.args:
                for verb in re.findall(r"(?i)(?:^|;)\s*BEGIN\b\s*(IMMEDIATE|EXCLUSIVE)?", _sql(module, child.args[0])):
                    where = ".".join(qual)
                    if verb or (module, where) not in RAW_BEGINS_ALLOWED:
                        found.add((module, where))
            named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            walk(module, child, [*qual, child.name] if named else qual)

    for module, tree in modules.items():
        if not module.startswith("storage."):
            walk(module, tree, [])
    return found


def test_no_module_starts_its_own_transaction():
    assert _raw_begins(code().modules) == set()


@pytest.mark.parametrize("module, statement, reported", [
    ("scoring", "BEGIN IMMEDIATE", True),
    ("web.observer", "begin exclusive", True),
    ("scoring", "BEGIN", True),
    ("scoring", "PRAGMA foreign_keys=ON; BEGIN IMMEDIATE;", True),
    ("storage.sqlite", "BEGIN IMMEDIATE", False),
])
def test_a_raw_begin_outside_storage_fails_the_inventory_check(module, statement, reported):
    tree = ast.parse(f"def write(con):\n    con.execute({statement!r})\n")
    assert _raw_begins({module: tree}) == ({(module, "write")} if reported else set())


def test_every_machine_wide_site_has_a_reason_and_a_measured_hold_time():
    section = DOC.read_text(encoding="utf-8").split("## Machine-wide sites")[1].split("\n## ")[0]
    rows = [[c.strip().strip("`") for c in line.split("|")[1:-1]] for line in section.splitlines() if line.startswith("| `")]
    wanted = {(m, f) for m, f, _, label in _actual() if label == MACHINE}
    assert {(r[0], r[1]) for r in rows} == wanted
    assert all(len(r) == 4 and r[2] and re.search(r"\d+(\.\d+)? ?ms\b", r[3]) for r in rows), rows


def test_no_path_every_process_runs_is_machine_wide():
    every_run = {name.removeprefix("office.") for name in txn_guard.HOT | txn_guard.COLD}
    wide = [f"{m}.{f}" for m, f, _, label in _actual()
            if label == MACHINE and (m in NEVER_MACHINE_MODULES or f"{m}.{f}" in every_run)]
    assert wide == []


def test_a_nested_transaction_asks_for_no_more_than_its_caller_holds():
    sites = {}
    for module, function, call, _ in code().sites:
        sites.setdefault((module, function), []).append((call, _scope(call)))
    uncovered = []
    for module, function, outer, body in code().blocks:
        if _label(outer) == MACHINE:
            continue
        reached, nodes = code().reached(module, function, body)
        inner = [(f"{m}.{f}", scope) for m, f in reached for _, scope in sites.get((m, f), [])]
        inner += [(f"{m}.{f}", _scope(n)) for m, f, n in nodes if isinstance(n, ast.Call) and _is_transaction(n)]
        for where, scope in inner:
            if scope is not None and (_label(scope) == MACHINE or not set(scope[1]) <= set(outer[1])):
                uncovered.append(f"{module}.{function} ({_label(outer)}) reaches {where} ({_label(scope)})")
    assert sorted(set(uncovered)) == []


_WRITE = re.compile(r"\b(?:INSERT(?: OR \w+)? INTO|UPDATE|DELETE FROM)\s+(\w+)")


def _text(node) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_text(v) or "{}" for v in node.values)
    return ""


def test_state_shared_by_runs_is_touched_only_under_its_rule():
    missing = set()
    for module, function, scope, body in code().blocks:
        if _label(scope) == MACHINE:
            continue
        held = set(scope[1])
        reached, nodes = code().reached(module, function, body)
        for owner, where, node in nodes:
            sql = _sql(owner, node)
            for table in _WRITE.findall(sql) + (["new dispatches"] if "INSERT INTO dispatches" in sql else []):
                need = WRITE_RULES.get(table, ())
                if need and not held & {getattr(rules_module, n) for n in need}:
                    missing.add(f"{module}.{function} writes {table} ({owner}.{where}) without {need[0]}")
        for key, rule in DECIDING_READS.items():
            if key in reached and getattr(rules_module, rule) not in held:
                missing.add(f"{module}.{function} decides through {'.'.join(key)} without {rule}")
    assert sorted(missing) == []


def test_starting_settling_landing_closing_and_pruning_hold_the_repository_rule():
    held = {(m, f) for m, f, call, _ in code().sites
            if (scope := _scope(call)) and rules_module.REPOSITORY in scope[1]}
    assert [k for k in REPOSITORY_SITES if k not in held] == []


def test_every_function_the_tables_name_still_exists():
    assert [k for k in [*DECIDING_READS, *REPOSITORY_SITES] if k not in code().functions] == []
