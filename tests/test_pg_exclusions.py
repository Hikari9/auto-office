"""The list of tests the Postgres run leaves out (tests/pg_exclusions.py): what it lets through and what fails."""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import pg_exclusions

ROOT = Path(__file__).resolve().parents[1]

_CONFTEST = """
from pathlib import Path
from tests import pg_exclusions

def pytest_configure(config):
    entries = pg_exclusions.load(Path(__file__).with_name("list.txt"))
    config.pluginmanager.register(pg_exclusions.Exclusions(config, entries), "pg-exclusions")
"""

_TESTS = """
import pytest

def test_fails():
    raise AssertionError

def test_passes():
    pass

@pytest.mark.skip(reason="no such tool here")
def test_skips():
    pass
"""


def run(tmp_path: Path, listed: str, select: str) -> subprocess.CompletedProcess:
    (tmp_path / "conftest.py").write_text(_CONFTEST, encoding="utf-8")
    (tmp_path / "test_sample.py").write_text(_TESTS, encoding="utf-8")
    (tmp_path / "list.txt").write_text(listed, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(tmp_path),
                           str(tmp_path / "test_sample.py"), "-k", select],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("listed,select,passes,says", [
    ("test_sample.py::test_fails | it cannot work here\n", "test_fails", True, "1 xfailed"),
    ("test_sample.py::test_passes | stale\n", "test_passes", False, "XPASS"),
    ("test_sample.py::test_skips | the tool is missing\n", "test_skips", True, "1 skipped"),
    ("", "test_skips", False, "not in tests/postgres_excluded.txt"),
    ("test_sample.py | the whole module\n", "test_passes", False, "XPASS"),
    ("", "test_passes", True, "1 passed"),
    ("test_sample.py::test_skips | host: needs Windows\n", "test_skips", True, "1 skipped"),
    ("test_sample.py::test_passes | host: needs Windows\n", "test_passes", True, "1 passed"),
    ("test_sample.py::test_fails | host: needs Windows\n", "test_fails", False, "1 failed"),
    ("test_sample.py::test_skips | opt-in: --some-option\n", "test_skips", True, "1 skipped"),
    ("test_sample.py::test_passes | opt-in: --some-option\n", "test_passes", True, "1 passed"),
])
def test_a_listed_test_must_fail_or_skip_and_an_unlisted_skip_fails(tmp_path, listed, select, passes, says):
    proc = run(tmp_path, listed, select)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    assert says in proc.stdout, proc.stdout


def test_an_entry_needs_a_reason_and_appears_once(tmp_path):
    path = tmp_path / "list.txt"
    for text in ("a::b\n", "a::b | \n", "a::b | x\na::b | y\n"):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(pytest.UsageError):
            pg_exclusions.load(path)
    path.write_text("# c\n\na::b[x | y] | why\n", encoding="utf-8")
    assert pg_exclusions.load(path) == {"a::b[x | y]": "why"}


@pytest.mark.parametrize("which", ["oldest", "newest"])
def test_a_host_with_one_postgres_major_leaves_no_unlisted_skip(which):
    """The two-major backup test skips itself there, and an unlisted skip fails the Postgres run."""
    node = f"tests/storage/test_backup.py::test_a_real_dump_verifies_with_another_major_searched_first[{which}]"
    reason = pg_exclusions.reason_for(node, pg_exclusions.load())
    assert reason and reason.startswith(pg_exclusions.HOST)


def test_every_listed_test_exists():
    missing = []
    for node_id in pg_exclusions.load():
        parts = node_id.split("[", 1)[0].split("::")
        path = ROOT / parts[0]
        if not path.is_file():
            missing.append(node_id)
            continue
        names = {node.name for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        if not set(parts[1:]) <= names:
            missing.append(node_id)
    assert missing == []


@pytest.mark.integration
@pytest.mark.parametrize("option", [(), ("--load-test",)])
def test_the_load_test_runs_only_when_asked_for_and_is_listed_otherwise(option):
    proc = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--all", "--setup-plan", "-rs", *option,
                           "tests/postgres/test_load.py", "-k", "test_no_wait"],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    if option:
        assert "3 deselected" not in proc.stdout and "SKIPPED" not in proc.stdout, proc.stdout
        assert "SETUP    S cluster" in proc.stdout, proc.stdout
    else:
        assert "3 skipped" in proc.stdout and "runs only with --load-test" in proc.stdout, proc.stdout
    node = "tests/postgres/test_load.py::test_no_wait_for_another_run_or_a_machine_wide_transaction_passes_a_second[2]"
    assert pg_exclusions.reason_for(node, pg_exclusions.load()).startswith(pg_exclusions.OPT_IN)
