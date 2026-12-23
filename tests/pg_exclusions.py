"""Tests the Postgres run leaves out, and the check that nothing else is left out.

tests/postgres_excluded.txt is the one list: `<node id> | <why>` a line. A node id may name one test, every case of
a parametrized test (no `[...]`), or a whole module. Under --backend postgres a listed test still runs, as a
strict xfail: one that passes fails the run, so an entry cannot outlive its reason. A skip that is not listed fails
the run too.

An entry whose reason starts with `host:` is for a test this host cannot run at all, whatever the backend: its own
skip condition keeps it out. One that starts with `opt-in:` is for a test a pytest option turns on. Neither is made
an xfail, so both run as usual where they can.
"""
from __future__ import annotations

from pathlib import Path

import pytest

LIST = Path(__file__).resolve().parent / "postgres_excluded.txt"
HOST = "host:"
OPT_IN = "opt-in:"


def load(path: Path = LIST) -> dict[str, str]:
    """Node id to reason. Blank lines and `#` comments are skipped."""
    entries: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        node, separator, reason = line.rpartition(" | ")
        if not separator or not reason.strip():
            raise pytest.UsageError(f"{path.name}:{number}: expected '<node id> | <why>', got {line!r}")
        if node.strip() in entries:
            raise pytest.UsageError(f"{path.name}:{number}: {node.strip()} is listed twice")
        entries[node.strip()] = reason.strip()
    return entries


def reason_for(node_id: str, entries: dict[str, str]) -> str | None:
    for key in (node_id, node_id.split("[", 1)[0], node_id.split("::", 1)[0]):
        if key in entries:
            return entries[key]
    return None


class Exclusions:
    """The plugin one --backend postgres session registers."""

    def __init__(self, config, entries: dict[str, str]):
        self.entries = entries
        self.unlisted: dict[str, str] = {}
        self.controller = not hasattr(config, "workerinput")  # xdist forwards every report to the controller

    def pytest_collection_modifyitems(self, items):
        for item in items:
            reason = reason_for(item.nodeid, self.entries)
            if reason and not reason.startswith((HOST, OPT_IN)):
                item.add_marker(pytest.mark.xfail(reason=f"--backend postgres: {reason}", strict=True))

    def _note(self, report) -> None:
        if self.controller and report.skipped and not hasattr(report, "wasxfail") \
                and reason_for(report.nodeid, self.entries) is None:
            detail = report.longrepr[-1] if isinstance(report.longrepr, tuple) else report.longrepr
            self.unlisted[report.nodeid] = str(detail)

    def pytest_runtest_logreport(self, report):
        self._note(report)

    def pytest_collectreport(self, report):  # a whole module skipped while it was imported
        self._note(report)

    def pytest_sessionfinish(self, session, exitstatus):
        if self.unlisted and exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(self, terminalreporter):
        if self.unlisted:
            terminalreporter.section("skipped on postgres but not in tests/postgres_excluded.txt", red=True)
            for node_id, detail in sorted(self.unlisted.items()):
                terminalreporter.write_line(f"{node_id}: {detail}")
