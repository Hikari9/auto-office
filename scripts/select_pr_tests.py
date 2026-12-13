#!/usr/bin/env python3
"""Select named safety-smoke and change-relevant tests for the local PR gate.

This is a deliberately scoped regression check, NOT a proof that every test
has run. It is tied to the merge base and refuses to guess when base
information is missing. The full suite remains scripts/validate.sh.
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from functools import cache
from pathlib import Path

# Named safety-smoke checks accompany the mandatory tests/contracts suite.
SAFETY_SMOKE = (
    "tests/test_version_single_source.py",
    "tests/v31/test_verification_coverage.py",
    "tests/v31/test_issue_563_artifact_integrity.py",
    "tests/test_pr_test_selection.py",
)
SPECIAL = {
    "catalog/": ("tests/test_schemas.py", "tests/test_alias_resolution.py",
                 "tests/v31/test_intelligence_floor.py", "tests/test_shipped_catalog_tables.py"),
    "config/": ("tests/v31/test_config_command.py", "tests/v31/test_config_sandbox.py",
                "tests/v31/test_intelligence_floor.py"),
    "adapters/": ("tests/test_adapters.py", "tests/v31/test_harness_model_cli.py"),
    "schemas/": ("tests/test_schemas.py",),
    "skills/": ("tests/test_skills.py",),
    "src/office/web/": ("tests/web/test_server.py",),
    "src/office/_resources/": ("tests/test_resource_bundle.py",),
    ".githooks/": ("tests/test_pre_push_hook.py",),
    "scripts/select_pr_tests.py": ("tests/test_pr_test_selection.py",),
    # New plugin distribution builder has direct contract coverage, despite a different module basename.
    "scripts/build_plugin_distribution.py": ("tests/contracts/test_plugin_distribution.py",),
    "pyproject.toml": ("tests/v31/test_verification_coverage.py",),
    "src/office/integration.py": ("tests/v31/test_run_checks.py", "tests/v31/test_verification_coverage.py"),
    "src/office/land.py": ("tests/v31/test_land.py", "tests/v31/test_land_recovery.py"),
    "src/office/briefs.py": ("tests/v31/test_preflight.py",),
}


class SelectionError(RuntimeError):
    pass


def _run(root: Path, *args: str) -> str:
    # Bytes, not text=True: text mode turns a carriage return in a path into a newline.
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if proc.returncode:
        raise SelectionError(f"git {' '.join(args)}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout.decode("utf-8", errors="surrogateescape")


# A path crosses to the shell one per line, and the printed scope is UTF-8. A name with a
# line break, or undecodable bytes (surrogate escapes), cannot survive either.
_UNSAFE_NAME = re.compile(r"[\r\n\udc80-\udcff]")


def _check_names(paths: set[str] | list[str], what: str) -> None:
    broken = sorted(p for p in paths if _UNSAFE_NAME.search(p))
    if broken:
        raise SelectionError(f"{what} contains a line break or non-UTF-8 bytes: " + ", ".join(map(repr, broken)))


def git(root: Path, *args: str) -> str:
    return _run(root, *args).strip()


def git_paths(root: Path, *args: str) -> list[str]:
    """Paths from a `-z` listing; newline output quotes non-ASCII names and breaks matching."""
    return [p for p in _run(root, *args).split("\0") if p]


def _office_from_imports(source: str) -> set[str]:
    """Return the original names in absolute `from office import ...` statements."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # A malformed unrelated test must not abort selection. Dotted references,
        # direct filenames and explicit mappings can still select it for pytest.
        return set()
    return {alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "office" and node.level == 0
            for alias in node.names}


def selection(root: Path, base_ref: str = "refs/remotes/origin/main", *,
              reasons: dict[str, set[str]] | None = None) -> tuple[str, list[str], list[str]]:
    """Return (merge base, changed files, relevant existing test modules)."""
    root = root.resolve()
    # Require a real local base; never turn a missing origin into an empty diff.
    git(root, "rev-parse", "--verify", base_ref + "^{commit}")
    base = git(root, "merge-base", "HEAD", base_ref)
    changed = set(git_paths(root, "diff", "-z", "--no-renames", "--name-only", "--diff-filter=ACDMRT", base, "HEAD"))
    changed.update(git_paths(root, "diff", "-z", "--no-renames", "--name-only", "--diff-filter=ACDMRT", "HEAD"))
    if not changed:
        raise SelectionError("No changed files versus PR base; refusing an empty PR-test attestation")
    _check_names(changed, "Changed path")
    if changed.intersection({"conftest.py", "pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg"}):
        raise SelectionError("Test configuration changed: run full validation explicitly")
    if any(p.startswith("tests/") and not (root / p).is_file() for p in changed):
        raise SelectionError("A test file was deleted/renamed: review coverage and run full validation explicitly")

    tests = sorted(p for p in git_paths(root, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", "tests")
                   if Path(p).name.startswith("test_") and p.endswith(".py"))
    if any(p.startswith("tests/") and p not in tests for p in changed):
        raise SelectionError("Test infrastructure changed: run full validation explicitly")
    selected: set[str] = set()

    def include(test: str, reason: str) -> None:
        # A selector can name an exact pytest node as well as a module.
        if test in tests or ("::" in test and test.split("::", 1)[0] in tests):
            selected.add(test)
            if reasons is not None:
                reasons.setdefault(test, set()).add(reason)

    missing_smoke = sorted(name for name in SAFETY_SMOKE if name not in tests)
    if missing_smoke:
        raise SelectionError("Safety-smoke test modules are missing: " + ", ".join(missing_smoke))
    for name in SAFETY_SMOKE:
        include(name, "named safety smoke")
    # Direct module references in tests, including both import forms. This
    # deliberately adds affected test modules but cannot discover every indirect
    # dependency. See the printed scope disclosure and PR review requirements.
    relevant = [p for p in sorted(changed) if p.startswith(("src/", "scripts/")) and p.endswith(".py")]
    for path in sorted(changed):
        if path.startswith("tests/") and path in tests:
            include(path, "modified test")
        for prefix, targets in SPECIAL.items():
            if path == prefix or path.startswith(prefix):
                for test in targets:
                    include(test, f"explicit mapping: {prefix}")
        if path.endswith((".js", ".css", ".html")) and "web/" in path:
            for test in tests:
                if test.startswith("tests/web/") and ("browser" not in test or "test_workbench" in test):
                    include(test, f"web asset: {path}")
    @cache
    def references(test: str) -> tuple[str, set[str]]:
        text = (root / test).read_text(encoding="utf-8", errors="replace")
        return text, _office_from_imports(text)

    for source in relevant:
        # Hyphenated scripts (agy-usage.py) cannot be imported, so their tests use underscores.
        stem = Path(source).stem.replace("-", "_")
        if stem in ("__init__", "_version"):
            continue
        pattern = re.compile(r"\boffice\." + re.escape(stem) + r"\b")
        direct = [test for test in tests if Path(test).stem == f"test_{stem}"
                  or Path(test).stem.startswith(f"test_{stem}_")]
        for test in direct:
            include(test, f"direct test: {source}")
        # Unrelated imports must not turn a PR gate back into a nearly full
        # suite. Keep one cross-module test if there is direct/mapped coverage,
        # or two fallback importers if this module has no explicit tests.
        mapped = any((source == prefix or source.startswith(prefix))
                     and any(t in tests for t in targets)
                     for prefix, targets in SPECIAL.items())
        indirect = [test for test in tests if test not in direct
                    and (stem in references(test)[1] or pattern.search(references(test)[0]))]
        indirect.sort(key=lambda test: (stem not in Path(test).stem, test))
        for test in indirect[:1 if (direct or mapped) else 2]:
            include(test, f"bounded import dependency: {source}")
        if not direct and not indirect and not mapped:
            raise SelectionError(
                f"No tests mapped to changed runtime module {source}; "
                "add an explicit test or a selector mapping before landing")
    if not selected:
        raise SelectionError("No test modules selected; fail closed")
    # The selection crosses to the shell as one path per line; a line break would split a name.
    _check_names(selected, "Selected test path")
    return base, sorted(changed), sorted(selected)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="refs/remotes/origin/main")
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    root = Path(__file__).resolve().parents[1]
    reasons: dict[str, set[str]] = {}
    try:
        base, changed, tests = selection(root, args.base, reasons=reasons)
    except SelectionError as exc:
        print(f"[PR GATE] BLOCKED: {exc}", file=sys.stderr)
        return 2
    args.output.write_text("\n".join(tests) + "\n", newline="\n")  # validate.sh reads it with bash
    print(f"[PR GATE] HEAD {git(root, 'rev-parse', 'HEAD')}; merge base {base}")
    print(f"[PR GATE] {len(changed)} changed files: {', '.join(changed)}")
    print(f"[PR GATE] named safety-smoke set: {', '.join(SAFETY_SMOKE)}")
    print(f"[PR GATE] {len(tests)} selected test modules (scoped, not full-suite):")
    for name in tests:
        print(f"  {name} — {'; '.join(sorted(reasons.get(name) or {'unclassified'}))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
