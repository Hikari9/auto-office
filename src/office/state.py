"""Row-level access to the runs.db authority.

Every mutating function here expects to run inside `db.transaction` and never
opens its own. Semantic operations (office.lifecycle and friends) compose
these inside one transaction.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

from office import paths, version
from office.util import atomic_write_json, dumps, loads, now_iso, sha256_obj

TERMINAL_PHASES = ("closed", "abandoned")
TASK_TERMINAL = ("accepted", "cancelled")


class OfficeError(Exception):
    """A refused operation with a category, scope, preserved work and next step."""

    exit_code = 1

    def __init__(self, category: str, message: str, *, next_step: str | None = None,
                 scope: str | None = None, preserved: str | None = None, exit_code: int | None = None,
                 data: dict | None = None):
        super().__init__(message)
        self.category = category
        self.message = message
        self.next_step = next_step
        self.scope = scope
        self.preserved = preserved
        self.data = data or {}
        if exit_code is not None:
            self.exit_code = exit_code


class Refused(OfficeError):
    exit_code = 4


class NoRun(OfficeError):
    exit_code = 3


class Usage(OfficeError):
    exit_code = 2


# ---------------------------------------------------------------- runs

def get_run(con: sqlite3.Connection, run_id: str) -> dict | None:
    row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    return _run(row)


def find_run(con: sqlite3.Connection, prefix: str) -> dict | None:
    rows = con.execute("SELECT * FROM runs WHERE id=? OR id LIKE ?", (prefix, prefix + "%")).fetchall()
    if len(rows) > 1:
        exact = [r for r in rows if r["id"] == prefix]
        if exact:
            return _run(exact[0])
        raise Usage("ambiguous-run-id", f"run id prefix {prefix!r} matches {len(rows)} runs",
                    next_step="office list, then use a longer id")
    return _run(rows[0]) if rows else None


def _run(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for key in ("policy_json", "risk_json", "gates_json", "envelope_json", "plan_review_json", "landing_json",
                "benchmark_refresh_json"):
        d[key[:-5]] = loads(d.get(key), {} if key != "envelope_json" else [])
    return d


def update_run(con: sqlite3.Connection, run_id: str, **fields) -> None:
    fields["updated_at"] = now_iso()
    for key in ("policy", "risk", "gates", "envelope", "plan_review", "landing", "benchmark_refresh"):
        if key in fields:
            fields[key + "_json"] = dumps(fields.pop(key))
    if "phase" in fields:
        fields["status"] = fields["phase"]
    cols = ", ".join(f"{k}=?" for k in fields)
    con.execute(f"UPDATE runs SET {cols} WHERE id=?", (*fields.values(), run_id))


def is_terminal(run: dict) -> bool:
    return run.get("phase") in TERMINAL_PHASES


def pinned_config(run: dict) -> dict:
    return run.get("policy") or {}


# ---------------------------------------------------------------- tasks

TASK_JSON = ("scope_json", "depends_json", "interfaces_json", "accept_json", "checks_json", "visual_json",
             "review_override_json", "pr_json", "descriptor_json")


_task_writes = 0  # counts `update_task` calls, the only writer of a task's row, for TaskRows


def _task(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for key in TASK_JSON:
        d[key[:-5]] = loads(d.get(key), None if key in ("visual_json", "review_override_json", "pr_json") else {} if key == "descriptor_json" else [])
    return d


def get_task(con: sqlite3.Connection, run_id: str, task_id: str) -> dict | None:
    return _task(con.execute("SELECT * FROM tasks WHERE run_id=? AND id=?", (run_id, task_id)).fetchone())


def tasks(con: sqlite3.Connection, run_id: str, *, include_planner: bool = False) -> list[dict]:
    rows = con.execute("SELECT * FROM tasks WHERE run_id=? ORDER BY created_at, id", (run_id,)).fetchall()
    out = [_task(r) for r in rows]
    if not include_planner:
        out = [t for t in out if t["role"] != "planner"]
    return out


EXECUTION_OUTCOMES = ("accepted", "changes_required", "cancelled", "superseded")


def _note_execution_outcome(con: sqlite3.Connection, run_id: str, task_id: str, fields: dict) -> None:
    """#809: a task's recorded execution mode (owner, reason, estimated savings) gains the outcome of that
    attempt when the task is accepted, sent back, cancelled or superseded. The record is rewritten by the
    next dispatch, so an outcome always belongs to the attempt that made it."""
    row = con.execute("SELECT route_json FROM tasks WHERE run_id=? AND id=?", (run_id, task_id)).fetchone()
    route = loads(row["route_json"], {}) if row and row["route_json"] else {}
    mode = route.get("execution_mode") if isinstance(route, dict) else None
    if isinstance(mode, dict) and mode.get("mode"):
        mode["outcome"] = {"status": fields["status"], "at": fields["updated_at"]}
        fields["route_json"] = dumps(route)


class TaskRows:
    """A run's task rows, read once inside a write transaction and reused until `update_task` writes a task;
    the next read then goes to the database. Never keep one past its transaction."""

    def __init__(self, con: sqlite3.Connection, run_id: str):
        self.con, self.run_id, self._writes = con, run_id, _task_writes
        self.first = tasks(con, run_id, include_planner=True)  # as read on entry
        self._rows = {t["id"]: t for t in self.first}

    def get(self, task_id: str) -> dict | None:
        if self._writes != _task_writes:
            self._writes, self._rows = _task_writes, {}
        if task_id not in self._rows:
            self._rows[task_id] = get_task(self.con, self.run_id, task_id)
        return self._rows[task_id]


def read_task(con: sqlite3.Connection, run_id: str, task_id: str, rows: TaskRows | None) -> dict | None:
    """`get_task`, through the caller's `rows` when it has them."""
    return rows.get(task_id) if rows is not None else get_task(con, run_id, task_id)


def update_task(con: sqlite3.Connection, run_id: str, task_id: str, **fields) -> None:
    global _task_writes
    _task_writes += 1
    fields["updated_at"] = now_iso()
    if fields.get("status") in EXECUTION_OUTCOMES and "route_json" not in fields:
        _note_execution_outcome(con, run_id, task_id, fields)
    for key in ("scope", "depends", "interfaces", "accept", "checks", "visual", "review_override", "pr", "descriptor"):
        if key in fields:
            fields[key + "_json"] = dumps(fields.pop(key))
    cols = ", ".join(f"{k}=?" for k in fields)
    con.execute(f"UPDATE tasks SET {cols} WHERE run_id=? AND id=?", (*fields.values(), run_id, task_id))


# ---------------------------------------------------------------- dispatches

def get_dispatch(con: sqlite3.Connection, dispatch_id: str) -> dict | None:
    row = con.execute("SELECT * FROM dispatches WHERE id=?", (dispatch_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["route"] = loads(d.get("route_json"), {})
    return d


def task_dispatches(con: sqlite3.Connection, run_id: str, task_id: str) -> list[dict]:
    rows = con.execute("SELECT * FROM dispatches WHERE run_id=? AND task_id=? ORDER BY started_at NULLS FIRST",
                       (run_id, task_id)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- events

def emit(con: sqlite3.Connection, run: dict, kind: str, summary: str, *, audience: str = "orchestrator",
         task_id: str | None = None, dispatch_id: str | None = None, payload: dict | None = None) -> int:
    """Append one event. The sequence is allocated inside the caller's
    transaction, so concurrent writers can neither collide nor skip."""
    cur = con.execute(
        "INSERT INTO events(run_id, kind, audience, task_id, dispatch_id, summary, payload_json, office_version, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (run["id"], kind, audience, task_id, dispatch_id, summary, dumps(payload or {}),
         version.current(), now_iso()))
    return cur.lastrowid


def record_route_change(con: sqlite3.Connection, run: dict, task_id: str, before: str | None, after: str, *,
                        kind: str, reason: str, actor: str, dispatch_id: str | None = None,
                        stage: str = "executor", extra: dict | None = None) -> int:
    """One `route.changed` event (#426): old and new route, why, who, when, and
    the task/stage it affects. Every swap of a recorded route goes through here,
    so none is silent. Caller holds the transaction."""
    payload = {"before": before, "after": after, "kind": kind, "reason": reason, "actor": actor, "task_id": task_id,
               "stage": stage, "at": now_iso(), "dispatch_id": dispatch_id, **(extra or {})}
    return emit(con, run, "route.changed", f"{task_id} {stage} route {before or 'unrecorded'} -> {after} "
                f"({kind} by {actor}: {reason[:100]})", task_id=task_id, dispatch_id=dispatch_id, payload=payload)


def route_changes(con: sqlite3.Connection, run_id: str, task_id: str) -> list[dict]:
    rows = con.execute("SELECT payload_json, created_at FROM events WHERE run_id=? AND task_id=? AND kind='route.changed' "
                       "ORDER BY seq", (run_id, task_id)).fetchall()
    return [{"recorded_at": r["created_at"], **loads(r["payload_json"], {})} for r in rows]


def recorded_route(task: dict) -> dict:
    """The task's recorded effective route (`candidate`, `declared`, `route_source`), or {}."""
    route = loads(task.get("route_json"), {})
    return route if isinstance(route, dict) and route.get("candidate") else {}


def returned_to_automatic(task: dict) -> bool:
    """`amend route --auto` dropped a stale reroute the parent dispatch carried (#1106): the next rerun routes from the plan."""
    route = loads(task.get("route_json"), {})
    return isinstance(route, dict) and "returned_to_automatic" in route


def last_ended_executor(con: sqlite3.Connection, run: dict, tid: str) -> dict | None:
    row = con.execute("SELECT id FROM dispatches WHERE run_id=? AND task_id=? AND role='executor' AND ended_at IS NOT NULL "
                      "ORDER BY ended_at DESC NULLS LAST, started_at DESC NULLS LAST LIMIT 1", (run["id"], tid)).fetchone()
    return get_dispatch(con, row["id"]) if row else None


SIGNAL_KIND = "worker.signal"
SIGNAL_REPEAT_S = 600  # the same reason from the same dispatch is news again after this long
SIGNAL_CONSUMER = "orchestrator-signal"  # its own cursor: a signal is a stall whatever else is unread
SIGNAL_CLEARED_KIND = "worker.signal_cleared"  # a later preflight passed: earlier preflight stops are answered


def signal_orchestrator(con: sqlite3.Connection, run: dict, *, source: str, task_id: str | None,
                        dispatch_id: str | None, reason: str, next_step: str) -> int | None:
    """Tell the orchestrator a worker is stopped for a reason only it can resolve (a preflight
    stop, a refused submit). `office wait` returns for it as a stall instead of after the idle
    threshold. One event per distinct (dispatch, source, reason): repeating the same command does
    not repeat the signal while the orchestrator has yet to read it or for SIGNAL_REPEAT_S after it
    was recorded, A new distinct reason is
    always recorded. Caller holds the transaction; returns the event seq, or None when it repeats one."""
    from office.util import parse_iso
    reason = " ".join("".join(c if c.isprintable() else " " for c in reason).split())[:300]
    summary = f"{task_id or 'run'} {dispatch_id or ''} {source}: {reason}".replace("  ", " ")
    rows = con.execute("SELECT seq, run_id, dispatch_id, payload_json, summary, created_at FROM events WHERE run_id=? AND kind=? AND dispatch_id IS ? "
                       "AND summary=? AND seq>?", (run["id"], SIGNAL_KIND, dispatch_id, summary,
                                                  _cleared_through(con, run["id"], dispatch_id))).fetchall()
    cur = con.execute("SELECT last_seq FROM cursors WHERE run_id=? AND consumer='orchestrator'", (run["id"],)).fetchone()
    read = cur[0] if cur else 0
    now = parse_iso(now_iso())
    for r in rows:
        if preflight_stall_resolved(con, dict(r)):
            continue  # answered since: the same stop again is news
        if r["seq"] > read or (now - parse_iso(r["created_at"])).total_seconds() < SIGNAL_REPEAT_S:
            return None
    return emit(con, run, SIGNAL_KIND, summary, task_id=task_id, dispatch_id=dispatch_id,
                payload={"source": source, "reason": reason, "next": next_step})


def _cleared_through(con: sqlite3.Connection, run_id: str, dispatch_id: str | None) -> int:
    """The newest point at which this dispatch's preflight passed; 0 when it never did."""
    row = con.execute("SELECT MAX(seq) FROM events WHERE run_id=? AND kind=? AND dispatch_id IS ?",
                      (run_id, SIGNAL_CLEARED_KIND, dispatch_id)).fetchone()
    return row[0] or 0


def preflight_stall_resolved(con: sqlite3.Connection, signal: dict) -> bool:
    """True for a preflight stop that a later passing preflight, or a later submission by the same dispatch,
    has answered (#1344). Other worker signals are never resolved this way."""
    source = json.loads(signal.get("payload_json") or "{}").get("source") or ""
    if not source.startswith("preflight "):
        return False
    if _cleared_through(con, signal["run_id"], signal["dispatch_id"]) > signal["seq"]:
        return True
    return con.execute("SELECT 1 FROM revisions WHERE dispatch_id=? AND created_at>=?",
                       (signal["dispatch_id"], signal["created_at"])).fetchone() is not None


def clear_preflight_stalls(con: sqlite3.Connection, run: dict, *, task_id: str | None, dispatch_id: str) -> None:
    """Record that this dispatch's preflight passed, when it has a stop still standing. Caller holds the tx."""
    rows = con.execute("SELECT * FROM events WHERE run_id=? AND kind=? AND dispatch_id=? AND seq>?",
                       (run["id"], SIGNAL_KIND, dispatch_id, _cleared_through(con, run["id"], dispatch_id))).fetchall()
    if any(not preflight_stall_resolved(con, dict(r)) for r in rows):
        emit(con, run, SIGNAL_CLEARED_KIND, f"{task_id} {dispatch_id} preflight passed", task_id=task_id,
             dispatch_id=dispatch_id, audience="runtime")


def unread_signals(con: sqlite3.Connection, run_id: str) -> list[dict]:
    """Every orchestrator-audience worker signal not yet reported by `office wait` or shown by `status`,
    wherever it sits among the other unread events. A run that never had a signal cursor starts from
    the orchestrator cursor, so signals it already read are not news."""
    row = con.execute("SELECT last_seq FROM cursors WHERE run_id=? AND consumer=?", (run_id, SIGNAL_CONSUMER)).fetchone()
    if row is None:
        row = con.execute("SELECT last_seq FROM cursors WHERE run_id=? AND consumer='orchestrator'", (run_id,)).fetchone()
    rows = [dict(r) for r in con.execute("SELECT * FROM events WHERE run_id=? AND seq>? AND kind=? AND audience='orchestrator' "
                                         "ORDER BY seq", (run_id, row[0] if row else 0, SIGNAL_KIND)).fetchall()]
    return [r for r in rows if not preflight_stall_resolved(con, r)]


def consume_events(con: sqlite3.Connection, run_id: str, events: list[dict]) -> None:
    """Mark shown events read: the orchestrator cursor, and the signal cursor for any signal among them.
    Caller holds the transaction."""
    if not events:
        return
    advance_cursor(con, run_id, "orchestrator", events[-1]["seq"])
    signals = [e["seq"] for e in events if e["kind"] == SIGNAL_KIND]
    if signals:
        advance_cursor(con, run_id, SIGNAL_CONSUMER, max(signals))


def unread_events(con: sqlite3.Connection, run_id: str, consumer: str, audiences: tuple[str, ...],
                  limit: int | None = 20) -> list[dict]:
    row = con.execute("SELECT last_seq FROM cursors WHERE run_id=? AND consumer=?", (run_id, consumer)).fetchone()
    last = row[0] if row else 0
    marks = ",".join("?" * len(audiences))
    # `limit=None` scans every unread event (no LIMIT clause). Passing NULL into
    # `LIMIT ?` raises "datatype mismatch" on SQLite >=3.53, so the branch is
    # selected here rather than bound. Callers that cap a display window pass an int.
    if limit is None:
        query = f"SELECT * FROM events WHERE run_id=? AND seq>? AND audience IN ({marks}) ORDER BY seq"
        params: tuple = (run_id, last, *audiences)
    else:
        query = f"SELECT * FROM events WHERE run_id=? AND seq>? AND audience IN ({marks}) ORDER BY seq LIMIT ?"
        params = (run_id, last, *audiences, limit)
    rows = [dict(r) for r in con.execute(query, params).fetchall()]
    return [r for r in rows if not (r["kind"] == SIGNAL_KIND and preflight_stall_resolved(con, r))]


def advance_cursor(con: sqlite3.Connection, run_id: str, consumer: str, seq: int) -> None:
    con.execute(
        "INSERT INTO cursors(run_id, consumer, last_seq, updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(run_id, consumer) DO UPDATE SET updated_at=excluded.updated_at, last_seq=CASE "
        "WHEN excluded.last_seq > cursors.last_seq THEN excluded.last_seq ELSE cursors.last_seq END",
        (run_id, consumer, seq, now_iso()))


# ---------------------------------------------------------------- outbox

# The jobs that build or check a composed tree: a paused run starts none of them (#800, #1710).
PAUSE_HELD_JOBS = ("integrate", "converge")


def enqueue(con: sqlite3.Connection, run: dict, kind: str, payload: dict, *, dedup_key: str,
            max_attempts: int = 3, not_before: str | None = None) -> str | None:
    """Queue external work in the caller's transaction. Returns the job id, or
    None when an identical job (same dedup key) already exists."""
    job_id = "J" + uuid.uuid4().hex[:10]
    payload = dict(payload)
    payload.setdefault("office_version", version.current())
    if not version.serves(run["office_version"], payload["office_version"]):
        raise ValueError("job payload office_version must be compatible with the run's release line")
    if kind in PAUSE_HELD_JOBS:
        from office import queuecmd
        not_before = queuecmd.integration_hold(con, run["id"]) or not_before
    cur = con.execute(
        "INSERT INTO outbox(id, run_id, kind, dedup_key, payload_json, office_version, status, attempts, "
        "max_attempts, not_before, created_at) VALUES(?,?,?,?,?,?,'queued',0,?,?,?) ON CONFLICT DO NOTHING",
        (job_id, run["id"], kind, dedup_key, dumps(payload), payload["office_version"], max_attempts, not_before, now_iso()))
    return job_id if cur.rowcount else None


def get_job(con: sqlite3.Connection, job_id: str) -> dict | None:
    row = con.execute("SELECT * FROM outbox WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["payload"] = loads(d["payload_json"], {})
    d["result"] = loads(d.get("result_json"), None)
    return d


def pending_jobs(con: sqlite3.Connection, run_id: str) -> list[dict]:
    rows = con.execute("SELECT * FROM outbox WHERE run_id=? AND status IN ('queued','claimed') ORDER BY created_at",
                       (run_id,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- evidence

def record_evidence(con: sqlite3.Connection, run_id: str, kind: str, path: Path | None, *,
                    task_id: str | None = None, revision_id: str | None = None, gate_id: str | None = None,
                    meta: dict | None = None, digest: str | None = None) -> str:
    from office.util import sha256_file
    ev_id = "E" + uuid.uuid4().hex[:10]
    size = None
    if path is not None and Path(path).is_file():
        digest = digest or sha256_file(Path(path))
        size = Path(path).stat().st_size
    con.execute(
        "INSERT INTO evidence(id, run_id, task_id, revision_id, gate_id, kind, path, sha256, bytes, meta_json, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (ev_id, run_id, task_id, revision_id, gate_id, kind, str(path) if path else None, digest, size,
         dumps(meta or {}), now_iso()))
    return ev_id


# ---------------------------------------------------------------- versions / plans

def current_plan(con: sqlite3.Connection, run_id: str) -> dict | None:
    row = con.execute("SELECT * FROM plans WHERE run_id=? ORDER BY version DESC LIMIT 1", (run_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["tasks"] = loads(d["tasks_json"], [])
    d["requirements"] = loads(d.get("requirements_json"), {})
    return d


def get_plan(con: sqlite3.Connection, run_id: str, plan_version: int) -> dict | None:
    row = con.execute("SELECT * FROM plans WHERE run_id=? AND version=?", (run_id, plan_version)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["tasks"] = loads(d["tasks_json"], [])
    d["requirements"] = loads(d.get("requirements_json"), {})
    return d


def current_requirements(con: sqlite3.Connection, run_id: str) -> dict:
    row = con.execute("SELECT * FROM requirements WHERE run_id=? ORDER BY version DESC LIMIT 1", (run_id,)).fetchone()
    d = dict(row)
    d["frozen"] = loads(d["frozen_json"], {})
    return d


def active_authorization(con: sqlite3.Connection, run: dict, kind: str = "plan", target: str | None = None) -> dict | None:
    q = ("SELECT * FROM authorizations WHERE run_id=? AND kind=? AND revoked_at IS NULL "
         + ("AND target=? " if target is not None else "")
         + "ORDER BY created_at DESC LIMIT 1")
    args = (run["id"], kind) + ((target,) if target is not None else ())
    row = con.execute(q, args).fetchone()
    if row is None:
        return None
    d = dict(row)
    if kind == "plan" and d.get("requirements_version") != run.get("requirements_version"):
        return None
    return d


# ---------------------------------------------------------------- projections

def write_projection(con: sqlite3.Connection, run_id: str) -> None:
    """Regenerate the read-only JSON view. It is never read back as truth."""
    run = get_run(con, run_id)
    if run is None or not run.get("state_dir"):
        return
    view = {
        "_authority": "runs.db",
        "_note": "Generated read-only view. Editing this file has no effect; use office commands.",
        "run_id": run["id"],
        "office_version": run["office_version"],
        "phase": run["phase"],
        "goal": run["goal"],
        "gear": run["gear"],
        "requirements_version": run["requirements_version"],
        "plan_version": run["plan_version"],
        "routing_version": run["routing_version"],
        "tasks": [
            {"id": t["id"], "status": t["status"], "revision": t["current_revision_id"],
             "accepted_revision": t["accepted_revision_id"]}
            for t in tasks(con, run_id)
        ],
        "updated_at": run["updated_at"],
    }
    try:
        atomic_write_json(Path(run["state_dir"]) / "view.json", view)
    except OSError:
        pass
    # Stat-only index the hook fast path reads instead of opening runs.db.
    if run.get("git_common_dir"):
        active = paths.primary_checkout(Path(run["git_common_dir"])) / ".office" / "active" / run["id"]
        try:
            if is_terminal(run):
                active.unlink(missing_ok=True)
            else:
                from office.util import atomic_write_text
                atomic_write_text(active, f"{run['phase']}\t{(run['goal'] or '')[:80]}\n")
        except OSError:
            pass


def packet_envelope(run: dict, kind: str, body: dict) -> dict:
    """Every runtime-owned packet carries the exact runtime that wrote it; its
    release line must be the run's."""
    packet = {
        "packet_kind": kind,
        "packet_schema": 1,
        "office_version": version.current(),
        "run_id": run["id"],
        "created_at": now_iso(),
        **body,
    }
    packet["packet_hash"] = sha256_obj({k: v for k, v in packet.items() if k not in ("created_at",)})
    return packet


# The size helpers live in task_descriptors, which imports nothing from office: route_learning reads them, and
# scripts/routing_evidence_report.py imports route_learning without site-packages (no yaml for paths.py).
from office.task_descriptors import TASK_SIZES, UNSIZED, largest_size, recorded_size, task_size  # noqa: E402,F401


def size_record(run: dict, sizes: dict[str, str]) -> dict:
    """The size fields every dispatch packet carries (#1363): the size of the task, or the largest size of the
    tasks a lane review covers, the per-task sizes, the run's pinned gear and whether fastlane leads it.
    The run's intake size_class is recorded beside it, never substituted for a missing task size."""
    from office import fastlane
    return {"task_size": largest_size(sizes.values()), "task_sizes": dict(sorted(sizes.items())),
            "run_gear": run.get("gear"), "run_size_class": (run.get("risk") or {}).get("size_class"),
            "fastlane": fastlane.gate(run) is not None}


def check_packet(run: dict, packet: dict) -> None:
    """Reject a packet whose Office version is not the run's pinned version,
    and refuse to process any packet under a different runtime."""
    pv = packet.get("office_version")
    if not version.serves(run["office_version"], pv):
        raise Refused("packet-version-mismatch",
                      f"packet office_version {pv!r} does not match run {run['id'][:8]} pinned {run['office_version']!r}",
                      next_step="this packet cannot be used; the runtime regenerates packets for the pinned version")
    if not version.serves(run["office_version"], version.current()):
        raise Refused("runtime-version-mismatch",
                      f"runtime {version.current()} may not process packets for a run pinned to {run['office_version']}",
                      next_step="invoke the pinned runtime through the office front door", exit_code=5)


def state_dir_for(run_id: str) -> Path:
    return paths.run_dir(run_id)


def json_or(text, default):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default
