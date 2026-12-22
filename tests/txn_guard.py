"""Fail a test when Office starts a process or opens a connection inside a runs.db write transaction (#1698).

Every other Office process waits while one is open, so a slow git call there stalls the whole machine. The guard asks
`db.in_write_transaction` who holds the transaction; it knows nothing about the database engine. It sees this process
only: an `office` command a test starts as a child is not watched.

COLD names the functions that still do it, by the function that opens the transaction. Take a name out when its function
is fixed and never add one: compute first, then open the transaction. HOT paths run on every supervisor tick or status
call and may never be listed. To see every site a test run reaches, listed ones included, set TXN_GUARD_LOG to a file.
"""
from __future__ import annotations

import os
import sys

_EVENTS = frozenset({"subprocess.Popen", "socket.connect"})

COLD: frozenset[str] = frozenset({
    "office.clean_restack.job_restack",
    "office.configcmd.run_set",
    "office.convergence._finish_lane_review",
    "office.dispatch._claim_supervisor",
    "office.dispatch._record_launch",
    "office.dispatch._trial_recovery",
    "office.dispatch.dispatch",
    "office.gates._reprompt_until_valid",
    "office.gates._settle_review",
    "office.gates.job_run_checks",
    "office.lifecycle._close_landed_externally",
    "office.lifecycle.abandon",
    "office.lifecycle.close",
    "office.lifecycle.resume",
    "office.route_probe._reserve",
    "office.self_review_subagents._prepare",
    "office.submit.submit_revision",
    "office.visual._record_reclaim",
})

HOT = frozenset({
    "office.cli._dispatch_command",
    "office.dispatch.reap_orphans",
    "office.guide.status",
    "office.guide.wait",
    "office.jobs.kick",
    "office.jobs.run_pending",
    "office.lifecycle.settle",
    "office.lifecycle.settle_repository",
    "office.watchdog._store",
    "office.root_wake._attach_native",
    "office.root_wake._claim",
    "office.root_wake._expire_claims",
    "office.root_wake._finish",
    "office.root_wake._hold_busy",
    "office.root_wake.attach",
    "office.root_wake.reconcile",
})

violations: list[str] = []
_installed = False


def _watch(event: str, args: tuple) -> None:
    if event not in _EVENTS:
        return
    db = sys.modules.get("office.db")
    owner = db.in_write_transaction() if db is not None and hasattr(db, "in_write_transaction") else None
    if owner is None or not owner.startswith("office."):  # a test may hold its own transaction around a call
        return
    what = f"{owner}: {event} {str(args[1])[:160]}"
    if log := os.environ.get("TXN_GUARD_LOG"):
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(what + "\n")
    if owner not in COLD:
        violations.append(what)


def install() -> None:
    """Start watching. An audit hook cannot be removed, so this happens once per process."""
    global _installed
    if not _installed:
        _installed = True
        sys.addaudithook(_watch)
