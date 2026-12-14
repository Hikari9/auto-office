#!/usr/bin/env python3
"""Regenerate tests/slow_tests.txt from the per-test durations in a junit XML.

    python3 -m pytest tests/ -n 8 --dist worksteal --all --slow --junitxml=junit.xml
    python3 scripts/slow_test_manifest.py junit.xml            # rewrite tests/slow_tests.txt
    python3 scripts/slow_test_manifest.py junit.xml --check    # exit 1 when the file would change

A test whose recorded time (setup, call and teardown) reaches --threshold seconds is listed. tests/conftest.py
reads the file at collection and marks each listed node id `slow`, or `e2e` when the test drives a full
lifecycle through the CLI. `--all` leaves both markers out; `--slow` adds them back.

End-to-end is decided from the test's own source: it starts a run (`office start`, `start_inline`,
`approved_run`, or an `approved`/`dispatched` marker) and takes it to a later stage (dispatch, rerun,
review, submit, land). A listed test that is not that is `slow`.

Several junit files merge: a node id measured twice keeps its longest time.
"""
from __future__ import annotations

import argparse
import ast
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tests" / "slow_tests.txt"
DEFAULT_THRESHOLD = 0.7

HEADER = """\
# Tests left out of `pytest --all`, from measured per-test durations (setup + call + teardown).
# Format: <slow|e2e> <seconds> <node id>. Add `--slow` to run them: `pytest --all --slow` or
# `VALIDATE_SLOW=1 scripts/validate.sh --full`. Regenerate with scripts/slow_test_manifest.py; see docs/validation.md.
"""

_START = ("start_inline", "approved_run", "pytest.mark.approved", "pytest.mark.dispatched", '"start"', "'start'")
_LATER = ('"dispatch"', '"rerun"', '"land"', '"review"', '"submit"', "'dispatch'", "'rerun'", "'land'",
          "'review'", "'submit'")


def resolve_module(classname: str, root: Path) -> tuple[str, list[str]] | None:
    """Split a junit classname into (module file, class path): the longest prefix that is a file."""
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        rel = "/".join(parts[:end]) + ".py"
        if (root / rel).is_file():
            return rel, parts[end:]
    return None


def read_durations(xml_paths: list[Path], root: Path = ROOT) -> dict[str, float]:
    """Node id to seconds; a test seen in several files keeps its longest time."""
    seen: dict[str, float] = {}
    for xml_path in xml_paths:
        for case in ET.parse(xml_path).getroot().iter("testcase"):
            resolved = resolve_module(case.get("classname", ""), root)
            if resolved is None:
                continue
            module, classes = resolved
            nodeid = "::".join([module, *classes, case.get("name", "")])
            seen[nodeid] = max(seen.get(nodeid, 0.0), float(case.get("time") or 0.0))
    return seen


def _function_sources(path: Path) -> dict[str, str]:
    """Function name to source text (decorators included) for one test module."""
    text = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    lines = text.splitlines()
    sources: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            sources[node.name] = "\n".join(lines[first - 1:node.end_lineno])
    return sources


def is_end_to_end(source: str) -> bool:
    return any(token in source for token in _START) and any(token in source for token in _LATER)


def classify(nodeid: str, root: Path = ROOT, _cache: dict[str, dict[str, str]] | None = None) -> str:
    module, _, rest = nodeid.partition("::")
    name = rest.rsplit("::", 1)[-1].split("[", 1)[0]
    cache = _cache if _cache is not None else {}
    if module not in cache:
        cache[module] = _function_sources(root / module)
    return "e2e" if is_end_to_end(cache[module].get(name, "")) else "slow"


def build(durations: dict[str, float], threshold: float, root: Path = ROOT) -> str:
    cache: dict[str, dict[str, str]] = {}
    rows = sorted((nodeid, secs) for nodeid, secs in durations.items() if secs >= threshold)
    body = "".join(f"{classify(nodeid, root, cache)} {secs:.1f} {nodeid}\n" for nodeid, secs in rows)
    return HEADER + body


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("junit", nargs="+", type=Path, help="junit XML from a --all --slow run")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                    help=f"seconds a test needs to be listed (default {DEFAULT_THRESHOLD:g})")
    ap.add_argument("--output", type=Path, default=MANIFEST)
    ap.add_argument("--check", action="store_true", help="exit 1 instead of writing when the file would change")
    args = ap.parse_args(argv)
    text = build(read_durations(args.junit, ROOT), args.threshold, ROOT)
    if args.check:
        if not args.output.is_file() or args.output.read_text(encoding="utf-8") != text:
            print(f"{args.output} is out of date", file=sys.stderr)
            return 1
        return 0
    args.output.write_text(text, encoding="utf-8", newline="\n")
    listed = text.count("\n") - HEADER.count("\n")
    print(f"{args.output}: {listed} tests at or above {args.threshold:g} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
