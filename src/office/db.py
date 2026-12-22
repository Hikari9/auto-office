"""runs.db: the single transactional lifecycle authority (ADR 0001).

One semantic transition is one `BEGIN IMMEDIATE` transaction. Work that must
happen outside the database after a transition (launching an agent, running a
reviewer, capturing a screenshot) is written to `outbox` in the same
transaction, so a crash can delay that work but never lose it.

The legacy v3 recorder tables are created with their original definitions and
extended only with nullable columns, so a retained v3 runtime keeps writing to
the same file without schema errors.
"""
from __future__ import annotations

import json
import random
import re
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Iterator

from office import db_lock, paths, version

# Bump when SHARED_COLUMNS or the DDL changes. The version is a record, not the
# gate: every open also runs the additive column pass (see `migrate`), so a
# column added without a bump still reaches existing databases.
SCHEMA_VERSION = 22

LEGACY_DDL = """
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, family_id TEXT, created_at TEXT, plugin_commit TEXT, policy_hash TEXT, catalog_hash TEXT, adapter_hash TEXT, config_hash TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS dispatches(id TEXT PRIMARY KEY, run_id TEXT, role TEXT, holder_id TEXT, triple TEXT, invocation_model_id TEXT, selection_reason TEXT, task_shape TEXT, size_class TEXT, started_at TEXT, ended_at TEXT, money_estimate REAL, money_actual REAL, quota_estimate REAL, quota_delta REAL, wall_clock_seconds REAL, attribution TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS findings(id TEXT PRIMARY KEY, dispatch_id TEXT, reviewer_dispatch_id TEXT, status TEXT, severity TEXT, summary TEXT, evidence_hash TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS validations(id TEXT PRIMARY KEY, dispatch_id TEXT, kind TEXT, command TEXT, passed INTEGER, known_bad_proven INTEGER, evidence_hash TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS routing_decisions(id TEXT PRIMARY KEY, run_id TEXT, role TEXT, request_hash TEXT, selected_triple TEXT, decision_hash TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS artifact_versions(id TEXT PRIMARY KEY, run_id TEXT, kind TEXT, version INTEGER, content_hash TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS ownership_events(id TEXT PRIMARY KEY, run_id TEXT, role TEXT, scope TEXT, prior_holder TEXT, new_holder TEXT, event TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS outcome_labels(id TEXT PRIMARY KEY, dispatch_id TEXT, label TEXT, primary_attribution TEXT, contributing_attributions TEXT, labeled_at TEXT, evidence_hash TEXT);
CREATE TABLE IF NOT EXISTS lineage(id TEXT PRIMARY KEY, component_kind TEXT, component_id TEXT, parent_id TEXT, event TEXT, multiplier REAL, created_at TEXT);
CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, role TEXT NOT NULL, scope TEXT NOT NULL, holder_id TEXT NOT NULL, acquired_at TEXT NOT NULL, expires_at TEXT NOT NULL, released_at TEXT, revoked_at TEXT, revoke_reason TEXT);
CREATE TABLE IF NOT EXISTS adapter_trust_acts(id TEXT PRIMARY KEY, triple TEXT NOT NULL, target_state TEXT NOT NULL, actor_id TEXT NOT NULL, reason TEXT NOT NULL, evidence_reference TEXT, recorded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recorded_overrides(override_id TEXT PRIMARY KEY, run_id TEXT, family_id TEXT, task_id TEXT, role TEXT, candidate_id TEXT, bypass_stage INTEGER, rationale TEXT, authorized_by TEXT, authorized_at TEXT, expires_at TEXT);
CREATE TABLE IF NOT EXISTS route_cooldowns(route TEXT PRIMARY KEY, expires_at TEXT NOT NULL, updated_at TEXT NOT NULL);
"""

# Nullable 3.1 columns on tables shared with the legacy recorder.
SHARED_COLUMNS = {
    # v9 (#421): the self-review receipt (ledger digest or typed exemption) bound to the revision.
    "revisions": ["self_review_json TEXT"],
    "runs": [
        "office_version TEXT", "repo_root TEXT", "git_common_dir TEXT", "goal TEXT", "phase TEXT",
        "gear TEXT", "playbook TEXT", "base_sha TEXT", "state_dir TEXT",
        "requirements_version INTEGER", "plan_version INTEGER", "routing_version INTEGER",
        "policy_json TEXT", "risk_json TEXT", "gates_json TEXT", "envelope_json TEXT",
        "plan_review_json TEXT", "planner_mode TEXT", "terminal_at TEXT", "terminal_reason TEXT",
        "archive_digest TEXT", "pruned_at TEXT", "prune_status TEXT", "updated_at TEXT",
        "landing_json TEXT", "escalations_used INTEGER", "benchmark_refresh_json TEXT",
    ],
    "dispatches": [
        "invocation_model_id TEXT", "selection_reason TEXT",
        "task_id TEXT", "kind TEXT", "office_version TEXT", "status TEXT", "pid INTEGER",
        "exit_code INTEGER", "signal INTEGER", "terminal_classification TEXT", "worktree TEXT",
        "branch TEXT", "base_commit TEXT", "lease_id TEXT", "packet_hash TEXT", "packet_path TEXT",
        "harness TEXT", "model TEXT", "effort TEXT", "adapter_id TEXT", "applied_plan_version INTEGER",
        "log_path TEXT", "launcher TEXT", "pane_id TEXT", "launched_at TEXT", "last_seen_at TEXT",
        "route_json TEXT", "gate_id TEXT", "override_json TEXT", "descriptor_json TEXT",
        # #200: pane lifecycle (session capture for resume, reclaim on accept).
        "session_id TEXT", "resumed_from TEXT", "keep_pane INTEGER", "pane_closed_at TEXT",
        # v4 (3.2): when an executor's agent was first seen idle, and the pane
        # content then; `office wait` persists them so the stall threshold holds
        # across invocations.
        "idle_since TEXT", "idle_hash TEXT",
        # #253: a Claude usage-limit stop: kind, when it resets (UTC), the pane's
        # own reset text, and a hash of the screen above the limit line.
        "stall_kind TEXT", "resets_at TEXT", "limit_label TEXT", "limit_fingerprint TEXT",
        # v12: the executor dispatch this one replaced (same run, same task).
        "predecessor_dispatch_id TEXT",
        # #939: context-cap handoff state, per executor (never a shared run transcript).
        "context_handoff_json TEXT",
        # #701/#722: passive progress-watchdog state; not lifecycle authority.
        "watchdog_progress_hash TEXT", "watchdog_progress_since TEXT",
        # The pid of the one supervisor process that took this dispatch (a compare-and-set in supervise(), so a
        # late second supervisor, such as one in an hc terminal the launch gave up on, exits without acting).
        "supervisor_claim TEXT",
    ],
    # #723 remediation: action signature is a wake-suppression cursor, not authority.
    "root_wake_bindings": ["last_action_signature TEXT"],
    # Record root activity without confusing it with completion of an event.
    "root_wake_intents": ["root_activity_at TEXT", "root_activity_command TEXT", "root_activity_event_seq INTEGER"],
    # v2 (#185): user-declared model overrides.
    "tasks": [
        "review_override_json TEXT", "pr_json TEXT", "descriptor_json TEXT",
        # v12: the task's first executor dispatch, and the dispatch that produced the accepted revision.
        "first_executor_dispatch_id TEXT", "accepted_producer_dispatch_id TEXT",
    ],
    # v3 (3.2): the route preview shown in the plan diagram; a task's GitHub PR.
    "plans": ["preview_json TEXT"],
    "findings": [
        "run_id TEXT", "task_id TEXT", "gate_id TEXT", "revision_id TEXT", "gate_kind TEXT",
        "code TEXT", "fingerprint TEXT", "location TEXT", "category TEXT", "action TEXT",
        "measurement_json TEXT", "state TEXT", "origin_gate_id TEXT", "updated_at TEXT",
        "evidence TEXT", "level TEXT",
        # v5 (#337): convergence-contract findings. `blocking` is the reviewer's
        # call (independent of severity); `scope` is the lane or shared scope a
        # convergence finding belongs to; `seam` names a hard seam its repair
        # crosses; `disposition` closes a non-blocking finding (fixed |
        # dismissed | follow-up | fix while its repair runs).
        "contract TEXT", "scope TEXT", "blocking INTEGER", "seam TEXT", "root_cause TEXT", "owners TEXT",
        "disposition TEXT", "disposition_note TEXT", "disposition_by TEXT", "disposition_at TEXT",
        # v12: evidence-only attribution (never read by repair routing): how the finding maps to a
        # member task, that task, and the first row of a finding recorded once per repair owner.
        "attribution_basis TEXT", "attributed_task TEXT", "clone_of TEXT",
    ],
    # v5 (#337): the contract a gate row was judged under, the lane or shared
    # scope it reviews, its runtime/evidence status (separate from the verdict),
    # whether the reviewer was independent or the degraded orchestrator
    # fallback, the reviewer dispatch, and the recommended next action.
    "gates": [
        "contract TEXT", "scope TEXT", "review_status TEXT", "independence TEXT", "reviewer_dispatch_id TEXT",
        "next_action TEXT", "cycle INTEGER",
        # v12: the sorted member task ids of a convergence lane or shared scope, frozen when the gate
        # is created. NULL on a gate that predates it: unknown, never backfilled.
        "members_json TEXT",
    ],
    "leases": [
        "task_id TEXT", "fencing INTEGER", "pid INTEGER", "dispatch_id TEXT", "renewed_at TEXT",
    ],
    # v7 (#403, #404): the fencing token of the attempt that owns a claimed job.
    # Every claim writes a new one; a requeue clears it. A row claimed by an
    # older runtime has none and keeps that runtime's pid liveness rule.
    "outbox": ["claim_token TEXT"],
    # #1168: 1 = a counted S canary dispatch, 0 = a canary-path launch over budget, NULL = a trial-path opportunity.
    # 2026-12-20: the gated model (Hydrogen or Helium) a trial or canary row counts against. NULL predates Helium and is Hydrogen's.
    "hydrogen_trial_opportunities": ["canary INTEGER", "model TEXT"],
}

OFFICE_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS requirements(run_id TEXT NOT NULL, version INTEGER NOT NULL, frozen_json TEXT NOT NULL, source TEXT NOT NULL, quote TEXT, created_at TEXT NOT NULL, PRIMARY KEY(run_id, version));
CREATE TABLE IF NOT EXISTS authorizations(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT, requirements_version INTEGER, envelope_json TEXT, authorized_by TEXT NOT NULL, quote TEXT NOT NULL, created_at TEXT NOT NULL, revoked_at TEXT, revoke_reason TEXT);
CREATE TABLE IF NOT EXISTS plans(run_id TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, tasks_json TEXT NOT NULL, requirements_json TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL, content_hash TEXT NOT NULL, parent_version INTEGER, amendment_id TEXT, PRIMARY KEY(run_id, version));
CREATE TABLE IF NOT EXISTS tasks(run_id TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, role TEXT NOT NULL, scope_json TEXT NOT NULL, depends_json TEXT NOT NULL, interfaces_json TEXT, accept_json TEXT NOT NULL, checks_json TEXT NOT NULL, visual_json TEXT, status TEXT NOT NULL, pause_reason TEXT, introduced_plan_version INTEGER NOT NULL, contract_version INTEGER NOT NULL, acceptance_version INTEGER NOT NULL, current_dispatch_id TEXT, current_revision_id TEXT, accepted_revision_id TEXT, escalations_used INTEGER NOT NULL DEFAULT 0, stack_after TEXT, route_json TEXT, review_override_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(run_id, id));
CREATE TABLE IF NOT EXISTS revisions(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, task_id TEXT NOT NULL, seq INTEGER NOT NULL, dispatch_id TEXT, lease_id TEXT, fencing INTEGER, commit_sha TEXT NOT NULL, tree_sha TEXT NOT NULL, base_commit TEXT, requirements_version INTEGER NOT NULL, plan_version INTEGER NOT NULL, applied_version INTEGER NOT NULL, env_fingerprint TEXT NOT NULL, refs_json TEXT, operation_id TEXT NOT NULL UNIQUE, status TEXT NOT NULL, supersedes TEXT, changed_json TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gates(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, subject TEXT NOT NULL, task_id TEXT, revision_id TEXT, plan_version INTEGER, kind TEXT NOT NULL, input_key TEXT NOT NULL, status TEXT NOT NULL, verdict TEXT, evidence_status TEXT, route TEXT, route_json TEXT, job_id TEXT, round INTEGER NOT NULL DEFAULT 1, attempt INTEGER NOT NULL DEFAULT 1, env_failures INTEGER NOT NULL DEFAULT 0, recaptures INTEGER NOT NULL DEFAULT 0, escalated INTEGER NOT NULL DEFAULT 0, summary TEXT, stale_reason TEXT, fallback TEXT, reused_from TEXT, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT);
CREATE INDEX IF NOT EXISTS gates_subject ON gates(run_id, subject, kind);
CREATE TABLE IF NOT EXISTS amendments(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, seq INTEGER NOT NULL, class TEXT NOT NULL, scope_json TEXT NOT NULL, delta TEXT NOT NULL, structured_json TEXT, from_plan_version INTEGER, to_plan_version INTEGER, requested_by TEXT NOT NULL, status TEXT NOT NULL, reject_reason TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, amendment_id TEXT NOT NULL, task_id TEXT NOT NULL, dispatch_id TEXT, target_version INTEGER NOT NULL, status TEXT NOT NULL, content TEXT NOT NULL, delivered_at TEXT, delivered_count INTEGER NOT NULL DEFAULT 0, applied_at TEXT, superseded_by TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, kind TEXT NOT NULL, audience TEXT NOT NULL, task_id TEXT, dispatch_id TEXT, summary TEXT NOT NULL, payload_json TEXT, office_version TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, audience, seq);
CREATE TABLE IF NOT EXISTS cursors(run_id TEXT NOT NULL, consumer TEXT NOT NULL, last_seq INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(run_id, consumer));
CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT NOT NULL, dedup_key TEXT NOT NULL UNIQUE, payload_json TEXT NOT NULL, office_version TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3, not_before TEXT, claimed_by TEXT, claimed_pid INTEGER, claimed_at TEXT, kicked_at TEXT, finished_at TEXT, result_json TEXT, error TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS outbox_run ON outbox(run_id, status);
-- The self_improve_* tables are inert: nothing reads or writes them any more. They stay
-- unchanged so older runtimes sharing this runs.db keep working.
CREATE TABLE IF NOT EXISTS self_improve_runs(run_id TEXT PRIMARY KEY, armed INTEGER NOT NULL DEFAULT 0, cursor INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS self_improve_incidents(fingerprint TEXT PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT NOT NULL, summary TEXT NOT NULL, origin TEXT NOT NULL, occurrences INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL, report_json TEXT, issue_url TEXT, attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT, last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS self_improve_incidents_pending ON self_improve_incidents(status,next_retry_at);
CREATE TABLE IF NOT EXISTS self_improve_seen_sources(run_id TEXT NOT NULL, origin TEXT NOT NULL, PRIMARY KEY(run_id,origin));
CREATE TABLE IF NOT EXISTS self_improve_attempts(id TEXT PRIMARY KEY, run_id TEXT, command TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS evidence(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, task_id TEXT, revision_id TEXT, gate_id TEXT, kind TEXT NOT NULL, path TEXT, sha256 TEXT, bytes INTEGER, meta_json TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS session_bindings(harness TEXT NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL, bound_at TEXT NOT NULL, bound_by TEXT NOT NULL, ended_at TEXT, PRIMARY KEY(harness, session_id));
-- #723: wake delivery receipts only. The lifecycle/event ledger remains the authority.
CREATE TABLE IF NOT EXISTS root_wake_bindings(run_id TEXT PRIMARY KEY, harness TEXT NOT NULL, session_id TEXT NOT NULL, pane_id TEXT NOT NULL, agent_name TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, generation INTEGER NOT NULL DEFAULT 1, registered_at TEXT NOT NULL, last_event_seq INTEGER NOT NULL DEFAULT 0, supervisor_pid INTEGER, last_action_signature TEXT);
CREATE TABLE IF NOT EXISTS root_wake_intents(run_id TEXT NOT NULL, event_seq INTEGER NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, token TEXT, lease_until TEXT, not_before TEXT, created_at TEXT NOT NULL, delivered_at TEXT, observed_at TEXT, acted_at TEXT, root_activity_at TEXT, root_activity_command TEXT, root_activity_event_seq INTEGER, last_error TEXT, PRIMARY KEY(run_id, event_seq));
CREATE INDEX IF NOT EXISTS root_wake_pending ON root_wake_intents(run_id, state, not_before);
CREATE TABLE IF NOT EXISTS root_wake_stall_state(run_id TEXT PRIMARY KEY, fingerprint TEXT, last_alert_at TEXT);

CREATE TABLE IF NOT EXISTS capability_proofs(key TEXT PRIMARY KEY, harness TEXT NOT NULL, harness_version TEXT, model TEXT NOT NULL, effort TEXT, adapter_hash TEXT, capability TEXT NOT NULL, result TEXT NOT NULL, evidence_hash TEXT, details TEXT, proved_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS compat_calls(id TEXT PRIMARY KEY, at TEXT NOT NULL, office_version TEXT NOT NULL, run_id TEXT, command TEXT NOT NULL, argv_json TEXT NOT NULL, caller TEXT, outcome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS visual_refs(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL, approved_by TEXT NOT NULL, provenance TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deviations(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, task_id TEXT, reference_id TEXT, description TEXT NOT NULL, reason TEXT NOT NULL, authorized_by TEXT NOT NULL, scope_json TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT, payload_json TEXT NOT NULL, payload_hash TEXT NOT NULL, origin TEXT, status TEXT NOT NULL, pid INTEGER, result_json TEXT, error TEXT, accepted_at TEXT NOT NULL, started_at TEXT, finished_at TEXT);
CREATE TABLE IF NOT EXISTS sched_items(id TEXT PRIMARY KEY, kind TEXT NOT NULL, run_id TEXT, task_id TEXT, ref TEXT, title TEXT, priority TEXT NOT NULL DEFAULT 'normal', paused INTEGER NOT NULL DEFAULT 0, pause_reason TEXT, paused_at TEXT, demoted_seq INTEGER, enqueued_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sched_state(scope TEXT PRIMARY KEY, auto_mode TEXT NOT NULL, reason TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS startup_prompts(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, dispatch_id TEXT NOT NULL, pane_id TEXT NOT NULL, agent TEXT NOT NULL, harness TEXT, screen TEXT NOT NULL, fingerprint TEXT NOT NULL, options_json TEXT, snapshot_path TEXT, state TEXT NOT NULL, round INTEGER NOT NULL DEFAULT 1, launcher_pid INTEGER, launcher_identity TEXT, answer TEXT, reported INTEGER NOT NULL DEFAULT 0, resolution TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS startup_prompts_dispatch ON startup_prompts(dispatch_id, state);
CREATE TABLE IF NOT EXISTS route_probes(key TEXT PRIMARY KEY, harness TEXT, harness_version TEXT, adapter_hash TEXT, profile TEXT, invocation_model_id TEXT, effort TEXT, result TEXT CHECK(result IN ('pass','fail','pending')), reason_class TEXT CHECK(reason_class IN ('unsupported-model-effort','auth-quota-blocked','transient','isolation-missing','conformance-failed')), detail TEXT, probed_at TEXT, run_id TEXT, dispatch_id TEXT, attempt_id TEXT);
CREATE TABLE IF NOT EXISTS route_probe_reservations(id TEXT PRIMARY KEY, run_id TEXT, probe_key TEXT, dispatch_id TEXT, task_id TEXT, status TEXT CHECK(status IN ('reserved','completed','failed','abandoned','expired')), claim_token TEXT, reserved_at TEXT, finished_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS route_probe_inflight ON route_probe_reservations(probe_key) WHERE status='reserved';
CREATE INDEX IF NOT EXISTS route_probe_run ON route_probe_reservations(run_id);
CREATE TABLE IF NOT EXISTS route_trials(id TEXT PRIMARY KEY, run_id TEXT, task_id TEXT, dispatch_id TEXT, role TEXT, route TEXT, probe_key TEXT, fallback_route TEXT, policy_digest TEXT, reason TEXT, status TEXT CHECK(status IN ('reserved','launched','launch-failed','fell-back','submitted','accepted','rejected','abandoned')), outcome TEXT, created_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS route_trial_run ON route_trials(run_id, role);
CREATE TABLE IF NOT EXISTS hydrogen_trial_opportunities(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, run_id TEXT NOT NULL, task_id TEXT NOT NULL, selected_route TEXT NOT NULL, experimental INTEGER NOT NULL CHECK(experimental IN (0,1)), created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS hydrogen_trial_run ON hydrogen_trial_opportunities(run_id,experimental);
CREATE INDEX IF NOT EXISTS hydrogen_trial_window ON hydrogen_trial_opportunities(seq);
CREATE TABLE IF NOT EXISTS cleanup_runs(run_id TEXT PRIMARY KEY, status TEXT NOT NULL, receipt_json TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS route_discovery_events(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, attempt_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('probe-reserved','probe-result','probe-cache-hit','probe-refused','probe-expired','probe-abandoned','dispatch-linked','trial-reserved','trial-launched','trial-launch-failed','trial-fell-back','trial-submitted','trial-accepted','trial-rejected','trial-abandoned')), origin TEXT NOT NULL CHECK(origin IN ('preflight','manual','dispatch','recovery','job')), run_id TEXT, plan_version INTEGER, task_id TEXT, dispatch_id TEXT, role TEXT, policy_digest TEXT NOT NULL, policy_version TEXT NOT NULL, probe_key TEXT NOT NULL, fingerprint_json TEXT NOT NULL, candidate_route TEXT NOT NULL, primary_route TEXT, fallback_route TEXT, reason TEXT NOT NULL, probe_freshness TEXT NOT NULL CHECK(probe_freshness IN ('fresh-run','cached-fresh','stale','none')), source_attempt_id TEXT, allocation_json TEXT NOT NULL, outcome TEXT, reason_class TEXT, detail TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS route_discovery_attempt ON route_discovery_events(attempt_id,seq);
CREATE INDEX IF NOT EXISTS route_discovery_run ON route_discovery_events(run_id,seq);
CREATE INDEX IF NOT EXISTS route_discovery_probe ON route_discovery_events(probe_key,seq);
CREATE UNIQUE INDEX IF NOT EXISTS route_discovery_trial_terminal ON route_discovery_events(attempt_id) WHERE kind IN ('trial-accepted','trial-rejected');
"""

# #131 F6: a 3.1 finding must name a recorded dispatch. Scoped to 3.1 rows
# (run_id set) so retained v3 writers keep their original behaviour.
TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS findings_dispatch_fk BEFORE INSERT ON findings
WHEN NEW.run_id IS NOT NULL AND NEW.dispatch_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM dispatches WHERE id = NEW.dispatch_id)
BEGIN SELECT RAISE(ABORT, 'finding references an unrecorded dispatch'); END;
"""

HYDROGEN_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS hydrogen_opportunity_no_update BEFORE UPDATE ON hydrogen_trial_opportunities BEGIN SELECT RAISE(ABORT, 'hydrogen trial opportunities are append-only'); END;",
    "CREATE TRIGGER IF NOT EXISTS hydrogen_opportunity_no_delete BEFORE DELETE ON hydrogen_trial_opportunities BEGIN SELECT RAISE(ABORT, 'hydrogen trial opportunities are append-only'); END;",
)

DISCOVERY_TRIGGERS = ("""
CREATE TRIGGER IF NOT EXISTS route_discovery_no_update BEFORE UPDATE ON route_discovery_events
BEGIN SELECT RAISE(ABORT, 'route discovery events are append-only'); END;
""", """CREATE TRIGGER IF NOT EXISTS route_discovery_no_delete BEFORE DELETE ON route_discovery_events
BEGIN SELECT RAISE(ABORT, 'route discovery events are append-only'); END;
""", """CREATE TRIGGER IF NOT EXISTS route_discovery_no_replace BEFORE INSERT ON route_discovery_events
WHEN EXISTS (SELECT 1 FROM route_discovery_events WHERE id=NEW.id OR seq=NEW.seq
 OR (attempt_id=NEW.attempt_id AND kind IN ('trial-accepted','trial-rejected')
     AND NEW.kind IN ('trial-accepted','trial-rejected')))
BEGIN SELECT RAISE(ABORT, 'route discovery events are append-only'); END;
""")


def _enter_wal(con: sqlite3.Connection, attempts: int = 40, deadline: float | None = None) -> None:
    """Put the database in WAL mode, once.

    Switching the journal mode needs a lock SQLite can refuse with `database is
    locked` without consulting the busy timeout while another connection is
    creating the file or converting it, so concurrent first opens could crash here.
    A file already in WAL mode needs no switch, so that is read first. Otherwise
    the switch is retried with jittered backoff, bounded by `attempts` and by `deadline`
    (a time.monotonic() value) when one is given; any other error raises."""
    delay = 0.02
    for attempt in range(attempts):
        try:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            if attempt == attempts - 1 or (deadline is not None and time.monotonic() >= deadline):
                raise RuntimeError(f"runs.db could not enter WAL mode (still locked after {attempt + 1} tries)") from exc
            time.sleep(delay * (0.5 + random.random()))
            delay = min(delay * 2, 0.5)
            continue
        if str(mode).lower() != "wal":  # pragma: no cover - platform specific
            raise RuntimeError(f"runs.db could not enter WAL mode ({mode})")
        return


DEFAULT_BUSY_TIMEOUT = 30.0


class _Connection(sqlite3.Connection):
    """A connection that may carry a wall-clock budget for every lock wait it makes."""
    lock_deadline: float | None = None  # time.monotonic() value; None means the default 30 s waits
    lock_record: Path | None = None  # where transaction records the write-lock holder (db_lock)


def connect(path: Path | None = None, *, busy_timeout: float | None = None) -> sqlite3.Connection:
    """Open runs.db. `busy_timeout` (seconds) is a *total* budget for lock waits through this connection:
    once spent, a locked database raises `sqlite3.OperationalError`. A hook that must answer within its host's
    timeout passes one; None keeps SQLite's own 30 s wait.

    A budgeted connection does its waiting in `transaction`, with sleeps clipped to the budget, and leaves
    SQLite's busy handler at 0: that handler sleeps in coarse steps on some builds (a 1 s timeout was measured
    to block for 4.6 s), so it cannot honor a small budget."""
    db_path = Path(path) if path else paths.runs_db()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = None if busy_timeout is None else time.monotonic() + max(0.0, busy_timeout)
    wait = DEFAULT_BUSY_TIMEOUT if busy_timeout is None else 0.0
    con = sqlite3.connect(str(db_path), timeout=wait, isolation_level=None, factory=_Connection)
    con.lock_deadline = deadline
    con.lock_record = db_lock.attach(db_path)
    con.row_factory = sqlite3.Row
    con.execute(f"PRAGMA busy_timeout={int(wait * 1000)}")
    _enter_wal(con, deadline=deadline)
    con.execute("PRAGMA foreign_keys=ON")
    migrate(con)
    # One-time route_audit index build: autocommit, outside any caller transaction (see route_learning); a
    # budgeted connection skips it, as it skips the migration's slow path.
    from office import route_learning
    route_learning.ensure_audit_indexes(con)
    return con


def migrate(con: sqlite3.Connection) -> None:
    # The version alone is not enough: #200 added columns without a bump, so
    # every runs.db already at v2 skipped them (#211). A missing table or
    # column re-runs the idempotent migration whatever the stored version says.
    # The fast path is read-only; the slow path re-checks under BEGIN IMMEDIATE.
    if _schema_version(con) >= SCHEMA_VERSION and not _drifted(con):
        return
    if getattr(con, "lock_deadline", None) is not None:
        return  # a budgeted connection (a hook's) never takes the migration's write lock: the next unbudgeted open does
    with transaction(con):
        if _schema_version(con) >= SCHEMA_VERSION and not _drifted(con):
            return
        for stmt in _statements(LEGACY_DDL + OFFICE_DDL):
            con.execute(stmt)
        for table, columns in SHARED_COLUMNS.items():
            have = _columns(con, table)
            for col in columns:
                if col.split()[0] not in have:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
        con.execute(TRIGGERS)
        for trigger in DISCOVERY_TRIGGERS + HYDROGEN_TRIGGERS:
            con.execute(trigger)
        con.execute("CREATE INDEX IF NOT EXISTS runs_repo ON runs(git_common_dir, phase)")
        con.execute("CREATE INDEX IF NOT EXISTS findings_task ON findings(run_id, task_id, state)")
        con.execute("CREATE INDEX IF NOT EXISTS dispatches_run ON dispatches(run_id, task_id)")
        con.execute("CREATE INDEX IF NOT EXISTS dispatches_route_concurrency ON dispatches(harness, model, status, ended_at)")
        _repair_historical_plan_review_routes(con)
        # Never lower a stamp a newer runtime wrote; drift repair runs below it.
        con.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES('office_schema', ?)",
                    (str(max(SCHEMA_VERSION, _schema_version(con))),))



def _repair_historical_plan_review_routes(con: sqlite3.Connection) -> tuple[int, int]:
    """Recover original route evidence only; unknown values stay NULL."""
    repaired = 0
    for row in con.execute("SELECT id, model, effort, route_json FROM dispatches "
                           "WHERE role='plan_reviewer' AND (model IS NULL OR model='' "
                           "OR effort IS NULL OR effort='')"):
        try:
            payload = json.loads(row["route_json"] or "{}")
        except (ValueError, TypeError):
            payload = {}
        candidate = payload.get("candidate") if isinstance(payload, dict) else None
        if not isinstance(candidate, dict):
            continue
        model = row["model"] or candidate.get("invocation_model_id")
        effort = row["effort"] or candidate.get("effort")
        if not isinstance(model, str) or not model.strip() or not isinstance(effort, str) or not effort.strip():
            continue
        con.execute("UPDATE dispatches SET model=?, effort=? WHERE id=?", (model, effort, row["id"]))
        repaired += 1
    unknown = con.execute("SELECT COUNT(*) FROM dispatches WHERE role='plan_reviewer' "
                          "AND (model IS NULL OR model='' OR effort IS NULL OR effort='')").fetchone()[0]
    return repaired, unknown


def missing_columns(con: sqlite3.Connection) -> list[str]:
    """`table.column` for every SHARED_COLUMNS entry the database lacks."""
    out = []
    for table, columns in SHARED_COLUMNS.items():
        have = _columns(con, table)
        out.extend(f"{table}.{c.split()[0]}" for c in columns if c.split()[0] not in have)
    return out


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def _schema_version(con: sqlite3.Connection) -> int:
    try:
        row = con.execute("SELECT value FROM schema_meta WHERE key='office_schema'").fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row[0]) if row else 0


_TABLES = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", LEGACY_DDL + OFFICE_DDL)
_ROUTE_INDEXES = {"route_probe_inflight", "route_probe_run", "route_trial_run", "route_discovery_attempt",
                  "route_discovery_run", "route_discovery_probe", "route_discovery_trial_terminal",
                  "dispatches_route_concurrency"}
_ROUTE_TRIGGERS = {"route_discovery_no_update", "route_discovery_no_delete", "route_discovery_no_replace",
                   "hydrogen_opportunity_no_update", "hydrogen_opportunity_no_delete"}


def _drifted(con: sqlite3.Connection) -> bool:
    """True when a table or shared column this version expects is absent."""
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not have.issuperset(_TABLES):
        return True
    indexes = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    if not indexes.issuperset(_ROUTE_INDEXES):
        return True
    triggers = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    if not triggers.issuperset(_ROUTE_TRIGGERS):
        return True
    for table, columns in SHARED_COLUMNS.items():
        cols = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        if any(col.split()[0] not in cols for col in columns):
            return True
    return False


def _statements(ddl: str):
    for stmt in ddl.split(";"):
        if stmt.strip():
            yield stmt


# The function that opened this thread's outermost write transaction, while one is open. It follows `transaction`, not
# the database handle, so it means the same under any engine.
_WRITER = threading.local()


def in_write_transaction() -> str | None:
    """`module.function` that holds this thread's open write transaction, else None. Every other writer waits while
    one is open, so no subprocess, network or pane call belongs inside it (#1698)."""
    return getattr(_WRITER, "owner", None)


@contextmanager
def _owned_by(frame) -> Iterator[None]:
    while frame.f_back is not None and (frame.f_globals.get("__name__") == "contextlib"
                                        or frame.f_code is _TRY_TRANSACTION_CODE):
        frame = frame.f_back  # past the context manager plumbing, to the function that opened the transaction
    _WRITER.owner = f"{frame.f_globals.get('__name__', '?')}.{frame.f_code.co_qualname}"
    try:
        yield
    finally:
        _WRITER.owner = None


class LockBusy(sqlite3.OperationalError):
    """Another writer held the database for the whole wait a caller allowed; nothing was written."""


@contextmanager
def _bounded(con: sqlite3.Connection, wait: float) -> Iterator[None]:
    """Give the connection a lock budget of `wait` seconds, or less when it already has a tighter one."""
    held, ends = con.lock_deadline, time.monotonic() + wait
    timeout = con.execute("PRAGMA busy_timeout").fetchone()[0]
    con.lock_deadline = ends if held is None else min(held, ends)
    con.execute("PRAGMA busy_timeout=0")  # `transaction` does the waiting, clipped to the budget (see `connect`)
    try:
        yield
    finally:
        con.lock_deadline = held
        con.execute(f"PRAGMA busy_timeout={int(timeout)}")


@contextmanager
def try_transaction(con: sqlite3.Connection, wait: float) -> Iterator[sqlite3.Connection]:
    """`transaction` for a write the caller can do without: raises `LockBusy` when no write lock is free in `wait` seconds."""
    if con.in_transaction:
        yield con
        return
    with _bounded(con, wait), transaction(con):
        yield con


_TRY_TRANSACTION_CODE = try_transaction.__wrapped__.__code__


@contextmanager
def transaction(con: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One semantic transition. BEGIN IMMEDIATE serializes writers up front,
    so preconditions read inside the block cannot change before commit.
    Compute anything slow (git, a pane, the network) before entering it."""
    if con.in_transaction:
        # Nested call inside an outer transition: the outer block commits.
        yield con
        return
    with suppress(ImportError, OSError, RuntimeError):  # an event that names the version reports the failure itself
        version.current()  # every event names it, and a source checkout asks git the first time: never under the lock
    delay = 0.05
    deadline = getattr(con, "lock_deadline", None)
    for attempt in range(40 if deadline is None else 10_000):
        try:
            con.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise LockBusy("runs.db stayed locked past this connection's lock budget") from exc
                time.sleep(min(delay, left))
                delay = min(delay * 2, 0.25)
                continue
            time.sleep(delay)
            delay = min(delay * 2, 1.0)
    else:  # pragma: no cover - only under pathological contention
        raise sqlite3.OperationalError("runs.db stayed locked")
    record = getattr(con, "lock_record", None)
    db_lock.begin(record)  # one small write, now that BEGIN IMMEDIATE has succeeded
    try:
        _check_fence(con)
        with _owned_by(sys._getframe(1)):
            yield con
    except BaseException:
        db_lock.end(record)
        con.execute("ROLLBACK")
        raise
    else:
        db_lock.end(record)  # cleared while the lock is still held, so before COMMIT
        try:
            con.execute("COMMIT")
        except BaseException:
            db_lock.begin(record)  # COMMIT refused: the transaction may still hold the lock
            raise


class StaleAttempt(Exception):
    """A job attempt lost ownership of its job (it was reclaimed, retried or
    revoked): nothing it computed may be written (#403)."""


# The (job id, claim token) of the job attempt this process is running, innermost
# last (inline mode nests jobs). While one is set, every transaction on any
# connection first proves, under the write lock, that the attempt still owns its
# claim, so an attempt that lost it can never commit a verdict, finding, task
# status or job result, however late it finishes.
_FENCES: list[tuple[str, str]] = []


@contextmanager
def fenced(job_id: str, token: str) -> Iterator[None]:
    _FENCES.append((job_id, token))
    try:
        yield
    finally:
        _FENCES.remove((job_id, token))


@contextmanager
def unfenced() -> Iterator[None]:
    """Audit writes a stale attempt may still make (its own rejection)."""
    saved = _FENCES[:]
    _FENCES.clear()
    try:
        yield
    finally:
        _FENCES[:] = saved


def _check_fence(con: sqlite3.Connection) -> None:
    if not _FENCES:
        return
    job_id, token = _FENCES[-1]
    row = con.execute("SELECT status, claim_token FROM outbox WHERE id=?", (job_id,)).fetchone()
    if row is None or row[0] != "claimed" or row[1] != token:
        held = f"{row[0]}, claim {row[1] or 'none'}" if row is not None else "gone"
        raise StaleAttempt(f"job {job_id} attempt {token} no longer owns its claim ({held})")


def row_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None
