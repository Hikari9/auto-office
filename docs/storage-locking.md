# Storage locking

Every write transaction on the Office database says which run it writes and which cross-run rules it relies on:

```python
with db.transaction(con, run["id"], rules=(storage_rules.ROUTE_COOLDOWNS,)):
    ...
```

SQLite has one writer for the whole file, so it ignores the scope. A backend that serves writers in parallel locks by it, which makes a wrong scope invisible to any SQLite run. `tests/test_transaction_scopes.py` therefore reads the source and checks it against this document.

## Scopes

| Scope in the inventory | Lock held |
|---|---|
| `run` | The machine lock shared, then this run's lock exclusive. |
| `run + rules` | The same, then each named rule's lock, in the order of `storage_rules.ORDER`. |
| rules only | The machine lock shared, then the rules' locks. No run lock: the transaction writes rows that no run owns. |
| `machine` | The machine lock exclusive. Every other writer waits. |
| `caller's` | A wrapper that passes on the scope it was given. |

## Cross-run rules

Runs share the rows below, so a run's own lock does not protect them. A transaction that reads them and then writes names the rule, which is then held from before the read.

| Id | Rule | What it protects |
|---|---|---|
| X1 | `route-cooldowns` | Route cooldowns and their resets. |
| X2 | `route-concurrency` | The count of live dispatches per route and the daily budget. Route selection counts outside any lock, so the launch transaction counts again (`routing.filled_since`) before it records the dispatch. |
| X3 | `route-probes` | One probe in flight per key. |
| X4 | `trial-limits` | Hydrogen and Helium trial and canary limits. |
| X5 | `session-binding` | A harness session or pane belongs to one run, and so does a root wake binding. |
| X6 | `override-receipts` | A route override receipt is used once. |
| X7 | `route-learning` | Route audit compaction, learned eligibility, attributions and trial events. |
| X8 | `queue` | Queue-wide state and issue items. |
| X9 | `repository` | Runs that share a repository: start, settle, land, close and prune. |
| X10 | `capability-trust` | Capability proofs and adapter trust acts. |
| X11 | `web-commands` | Web command receipts. |
| X12 | machine lock | Schema migration and the backend move. |

No rule beyond X1 to X12 was needed. `storage_rules.py` adds three combinations that several sites share:

| Name | Rules | Used when a transaction |
|---|---|---|
| `DISPATCHING` | X1, X2, X4, X5, X6, X7 | may pick a route and record a dispatch, or record the harness session of one |
| `TRIAL_EVENTS` | X4, X7 | moves a launch trial on and appends its trial event |
| `RUN_END` | X4, X5, X7, X9 | ends a run |

## Conventions

- A nested transaction runs inside its caller's. The outer scope must cover it: the same run, and every rule it asks for. Widen the outer scope when it does not.
- The inventory names a site by module, function and scope, not by line, so moving code does not change it.
- Claims of outbox jobs need no rule. A claim is a compare-and-set under the job's run lock.
- Ids that are unique across runs need no rule.
- `route_learning.compact_route_audit_all` rewrites old `route_audit` rows of every run under `route-learning` alone. A run only appends new rows.
- `lifecycle.start` records `run.successor` on the earlier run in a second transaction, under that run's lock.
- A run expression can be empty at run time: a probe reservation without a run, or a queue item with no run. Such a transaction holds only its rules.
- `economics.ingest` can update a `usage_events` row another run recorded. It is one upsert keyed on harness, session, turn and event, so the row lock is enough.
- Events are followed per run. The run lock keeps their sequence numbers in commit order within a run. Across runs a lower number can commit after a higher one, so a reader of several runs must not ask only for numbers above the highest it has seen: the web poller rebuilds when `data_version` moves, which the late commit does.
- Outside `office.storage`, `BEGIN` only starts a deferred read snapshot (`context_snapshot.snapshot`, `web.observer.read_snapshot`). A write starts with `db.transaction`.
- No run owns an adapter trust act, so `scoring.record_trust_acts` holds `capability-trust` alone. A caller with a transaction already open holds that rule itself; no caller in `src/office` does today. Hold on SQLite: 0.36 ms median, 1.42 ms worst of 20 two-act batches, timed from the lock to the end of the block (2026-12-23, load average 15).
- Check slots, job locks, the quota cache and the landing lock are file locks, not database locks.

## Postgres

Transactions are READ COMMITTED and take advisory locks: the machine lock, then the run's lock, then each rule's lock. `BEGIN` and the locks go to the server as one message, and the locks in it share one wait limit. A transaction that shares the database reads each kind of catalog name once, and every table's shape in one query. A machine-wide one reads the names each time, because a move changes the schema inside its own transaction. A machine-wide request stays queued for at most 500 ms, holding back new writers, then steps out and tries again until its wait limit (30 s by default), where it stops with nothing written.

`OFFICE_PG_SERIALIZABLE=1` is a test mode: the locks are taken for the session before a SERIALIZABLE transaction begins, so a serialization failure points at two transactions that did not share a lock. It is not proof of a missing one: Postgres tracks what a serializable transaction read by page and by table, not by row, so runs that write at the same moment can cancel each other while touching only their own rows. Two tests therefore run in the default mode. `tests/postgres/test_load.py` keeps 12 runs writing at once, where the job claim, the launch and the task update were cancelled this way. Each of those reads and writes is keyed by its own run or row id. `tests/postgres/test_rule_races.py` runs its no-lock cases there because SERIALIZABLE would refuse the second writer before the damage the case is there to show.

### JSON values

SQLite compares and sorts a `json_extract` or `json_each` value by its own type, which Postgres cannot do on text. Office translates each comparison from what is on the other side, using the column types in the catalog. Where it cannot know the answer, it raises an error instead of returning a different one. The error usually names `json_needs_cast` (`function json_needs_cast(...) does not exist`). Some forms fail with Postgres's own type error instead, such as `ORDER BY coalesce(json_extract(j, '$.n'), 0)` (`COALESCE types text and integer cannot be matched`) and arithmetic on a `json_extract` value (`operator does not exist: text + integer`). The remedy for all of these is the same cast. These are the forms that raise:

- A comparison with an expression whose type cannot be told from its form or its column, such as `coalesce(?, '5')` or a scalar subquery.
- A JSON value in an `IN` list whose left side is not a TEXT column, such as `'5' IN (json_extract(j, '$.n'))`.
- A JSON value handed on by `coalesce`, `ifnull`, `nullif`, `iif`, a `CASE` or a subquery column and then compared, and the `CASE value WHEN ...` form.
- `<`, `<=`, `>`, `>=` or `BETWEEN` between two JSON values, against an empty string, or against text the statement computes.
- `BETWEEN` when the two bounds need different conversions.
- A `UNION`, `INTERSECT` or `EXCEPT` subquery after `IN` with a JSON value in one of its arms.
- `MIN` and `MAX` over a JSON value, and `ORDER BY` one that is not a plain `json_extract` or `json_each` value (or whose arguments hold a parameter or a call). The plain forms sort as on SQLite: numbers by value, then strings by their bytes.

Two forms raise a Postgres error of their own rather than naming `json_needs_cast`. SQLite accepts both, and no statement in `src/office` uses either:

- `CAST(... AS INTEGER)` of a `coalesce`, `nullif` or `CASE` that mixes a JSON value with text, as in `CAST(coalesce(json_extract(j, '$.n'), '') AS INTEGER)`.
- `GROUP BY` or `DISTINCT` on a `json_extract` or `json_each` value together with an `ORDER BY` or `HAVING` on it.

Write the JSON value as `CAST(... AS TEXT)` in them. Ordering that text follows the database's collation.

A TEXT column compared with a `json_each` value is escaped, so Postgres cannot use that column's index for the comparison. No statement in `src/office` looks up an indexed column this way.

Write a cast, which means the same on both: `CAST(json_extract(j, '$.n') AS INTEGER) BETWEEN 1 AND 10`, `ORDER BY CAST(json_extract(j, '$.n') AS REAL)`.

Two differences do not raise. Ordering by the alias or position of a selected `json_extract` sorts numbers by value, but puts strings below numbers and sorts them by the database's collation. `GROUP BY` a `json_extract` that is not selected groups by its text, so `1` and `"1"` fall together. No statement in `src/office` does either.

## Lock waits under load

`scripts/storage_bench.py` runs N runs at once in a throwaway home: each submits and approves a plan, dispatches three tasks, and repeats `status`, `context` and `queue` commands for 30 s. With `--machine-wide`, one more process keeps taking the machine-wide lock from the start until the last run has ended. A wait is put down to the transaction that held a conflicting lock. No command failed and no transaction gave up in any row below. Measured 2026-12-23 on an Apple M5 Pro (18 cores) with other agents working, load average 11 to 28 for SQLite and 28 to 41 for the Postgres table (the ten rounds below list their own), so the figures are an upper view of an idle machine's. The SQLite table was measured on the tree committed as `97ba97f6`, the Postgres table on the tree committed as `bac8d1ae`.

SQLite (one writer for the file, so every other run is in the way):

| Runs | Commands | Write transactions | Waits on another run | Median | Worst |
|---|---|---|---|---|---|
| 4 | 3674 | 2662 | 479 | 9 ms | 212 ms |
| 8 | 7649 | 5539 | 1492 | 9 ms | 628 ms |
| 12 | 8194 | 5966 | 2166 | 14 ms | 1092 ms |
| 16 | 4189 | 3143 | 1124 | 21 ms | 993 ms |

The load changed while these ran (the 16-run row did half the work of the 12-run row), so read the trend from the waits, not the throughput.

Postgres, with machine-wide transactions until the last run ends:

| Runs | Commands | Write transactions | Worst wait on another run | Worst wait on a machine-wide transaction | Worst wait of a machine-wide transaction |
|---|---|---|---|---|---|
| 4 | 1084 | 907 | 110 ms | 252 ms | 161 ms |
| 8 | 1916 | 1516 | 196 ms | 303 ms | 111 ms |
| 12 | 2237 | 1781 | 193 ms | 379 ms | 171 ms |
| 16 | 2446 | 1992 | 322 ms | 405 ms | 151 ms |

The queue limit of a machine-wide request was 200 ms at first. At 12 runs, on the tree committed as `97ba97f6`, three 30 s rounds each gave a worst machine-wide wait of 541 to 637 ms at 200 ms and 302 to 385 ms at 500 ms, with no worse wait for the runs. One earlier 200 ms round reached 1008 ms. In these rounds the machine-wide process stopped after the 30 s.

### What held the dispatch locks

At 12 runs the long waits are queues: runs waiting one after another for the cross-run rule locks that the dispatch transaction takes. With other work already on the host (load average 22 to 31 on 18 cores), `tests/postgres/test_load.py` recorded waits of 1.023 s at `aa74b46e` and 1.448 s at `af0d61d1`, over its 1 s limit. A trace of each holder found no git, no child process and a commit under 1 ms. Most of the time was round trips to Postgres, and each one also waits for a CPU on a loaded host:

- `CREATE TABLE IF NOT EXISTS` and "does this table exist" each read the whole catalog, at 3 ms a read. `dispatch.dispatch` did that 5 times and `plans.show_diagram` 15 times.
- Each table written was described by two queries, 14 in `dispatch.dispatch`.
- `BEGIN` and the locks were one message each, ten for a dispatch transaction, sent while the earlier locks were already held.

Those three are fixed in `storage.postgres`. Which locks a transaction holds, their order and when it takes them did not change, and SQLite is untouched.

| Holder | Rule locks | Statements under the locks, before | After | Mean hold after | Worst hold after |
|---|---|---|---|---|---|
| `dispatch.dispatch` | 6 | 50 | 33 | 51 ms | 150 ms |
| `plans.submit_plan` | 6 | 34 | 27 | 22 ms | 62 ms |
| `plans.show_diagram` | 1 | 25 | 9 | 17 ms | 32 ms |
| `jobs.kick` | 6 | 10 | 10 | 12 ms | 67 ms |
| `lifecycle.start` | 7 | 15 | 8 | 57 ms | 161 ms |

The hold times are from one 5 s round at load average 32, in which the machine-wide process stopped after the 5 s. The statements before were traced at `967df407`, the statements after and the hold times at `6b46279b`. The trace before the change ran at a lower load, so only the statement counts compare.

Ten rounds of 12 runs, on the tree committed as `bac8d1ae`, as `tests/postgres/test_load.py` runs them (5 s, machine-wide transactions until the last run ends), with busy processes adding load. No command failed and no transaction gave up. An earlier before and after comparison of this change stopped the machine-wide process after 5 s, so its figures are not repeated.

| Round | Load before | Waits on a machine-wide transaction | Worst of them | Worst wait on another run | Worst wait of any kind |
|---|---|---|---|---|---|
| 1 | 21 | 71 | 306 ms | 262 ms | 306 ms |
| 2 | 28 | 80 | 364 ms | 200 ms | 364 ms |
| 3 | 38 | 105 | 394 ms | 239 ms | 394 ms |
| 4 | 47 | 80 | 335 ms | 329 ms | 335 ms |
| 5 | 46 | 91 | 297 ms | 271 ms | 297 ms |
| 6 | 46 | 103 | 420 ms | 279 ms | 420 ms |
| 7 | 45 | 90 | 308 ms | 171 ms | 308 ms |
| 8 | 39 | 97 | 367 ms | 250 ms | 367 ms |
| 9 | 39 | 85 | 283 ms | 188 ms | 283 ms |
| 10 | 45 | 84 | 334 ms | 177 ms | 334 ms |

### The 1.22 s wait

On `45621065` the load test, run beside the rest of the suite, recorded one machine-wide wait of 1.22 s against its 1.0 s limit. The holders of that wait were not recorded, so its cause is not proven. The limit and the 12 runs are unchanged.

Measured afterwards on the same commit, 2026-12-23:

- 26 further rounds were all under 1 s. The worst wait was 0.774 s, at load average 20 to 46.
- In the 25 longest waits nearly all of the time was a queue of 9 to 16 transactions holding all six `DISPATCHING` locks (mean hold 31 ms, p90 78 ms, max 251 ms), plus one machine-wide hold of about 0.16 s.
- A queued machine-wide request added little, so the 500 ms queue limit of a machine-wide request is unchanged.
- In one round, plain reads that need no lock took 0.39 s at the same moment a lock was free and not yet taken up. That points to the host stalling.

Three changes followed:

- `dispatch.dispatch` builds the launch instructions it prints after its transaction has committed.
- It reads the run row once, and the task rows once through `state.TaskRows`. `state.update_task` is the only writer of a task's row, and after any call of it the next read goes to the database again. No row read before the locks is used by a check under them. The locks, their order and the checks are unchanged.
- Routing records and the route plan are read from the stored diagram without also reading every task.

| Statements `dispatch.dispatch` runs under its locks, a run's first and second dispatch | Before (`45621065`) | After (`b1b2e07d`) |
|---|---|---|
| Postgres | 33 | 27 |
| SQLite | 36 | 30 |

A third dispatch runs one more statement on either engine, before and after. A task row is still read again where the transaction has written a task since the last read.

The load test now runs alone ([validation.md](validation.md#the-load-test)), so other tests no longer add to the waits it times. When it fails it prints the longest wait with each conflicting holder, any queued machine-wide request, the statements over 0.2 s near it and the host load. One run of it on `b1b2e07d`, three rounds at load average 15 to 17, passed. That load is lower than in the rounds above, so it says nothing about the size of the gain.

Left as they are:

- `lifecycle.start` writes files while it holds its locks. It runs once for a run.
- No site was given fewer rules.

The latest full Postgres run is in [validation.md](validation.md#both-storage-backends).

If waits pass 1 s again, start from what the failed test prints.

## Notes for a parallel backend

- `economics`, `route_learning` and `route_override` create their tables on first use, sometimes inside a run-scoped transaction. Two runs creating a table for the first time can collide on a server backend.
- `prune._prune_one` runs git inside its transaction, so it holds the repository rule for that long.

## Machine-wide sites

| Module | Function | Why it needs every writer to wait | Hold time on SQLite |
|---|---|---|---|
| `storage.sqlite` | `SqliteBackend.migrate` | X12: it changes the schema every run reads and writes. It takes the lock only when the schema is behind. | 110 ms median, 437 ms worst of 20 opens of a new database, timed around the whole connect (2026-12-22, load average 32) |
| `storage.commands` | `_verify` | It reads every table and has to see one state. | SQLite 129 to 180 ms median, 215 ms worst; Postgres 209 to 265 ms median, 365 ms worst (on 100,000 events (15 MB), two series of 5, 2026-12-23, load average 18 to 23) |
| `storage.move` | `_to_postgres` | X12: no row may change while the database is backed up, copied and fenced. One transaction on each engine. | SQLite side 1213 to 1746 ms median, 2589 ms worst; Postgres side 1012 to 1505 ms median, 2094 ms worst (on 100,000 events (15 MB), two series of 5, 2026-12-23, load average 18 to 23) |
| `storage.move` | `_copy_to_sqlite` | X12: the same, on the way back. | Postgres side 729 to 1092 ms median, 3491 ms worst; SQLite side 28 to 43 ms median, 235 ms worst (on 100,000 events (15 MB), two series of 5, 2026-12-23, load average 18 to 23) |
| `storage.move` | `_drop_copy` | X12: it removes the copy of a move that did not finish. | 29 to 41 ms median, 145 ms worst (on 100,000 events (15 MB), two series of 5, 2026-12-23, load average 18 to 23) |
| `storage.move` | `_undo` | X12: it lifts the fence of a move that did not finish. | under 1 ms median and worst (on 100,000 events (15 MB), two series of 5, 2026-12-23, load average 18 to 23) |
| `storage.postgres` | `PostgresBackend.migrate` | X12: it creates the schema. It takes the lock only when the schema is behind. | 392 to 603 ms median, 825 ms worst for a new database (on 100,000 events (15 MB), two series of 5, 2026-12-23, load average 18 to 23) |

The move and `verify` times grow with the database: they read every row. A move is refused while a job is claimed or a task lease is active, but other open runs wait until it ends. `office db verify` is not refused: on a large database, every writer waits, or gives up at its time limit, until it has read all of it.

## Inventory

<!-- inventory -->

| Module | Function | Run | Scope | Sites |
|---|---|---|---|---|
| `amend` | `_apply_contract_text` | `run['id']` | `run + DISPATCHING` | 1 |
| `amend` | `_contract` | `run['id']` | `run + DISPATCHING` | 1 |
| `amend` | `_ordinary` | `run['id']` | `run + DISPATCHING` | 1 |
| `amend` | `_requirements_change` | `run['id']` | `run + DISPATCHING` | 1 |
| `amend` | `ack` | `run['id']` | `run` | 1 |
| `amend` | `amend` | `run['id']` | `run` | 1 |
| `amend` | `confirm_launch_deliveries` | `run['id']` | `run` | 1 |
| `amend` | `pending_block` | `run['id']` | `run` | 1 |
| `amend` | `pending_messages` | `run['id']` | `run` | 1 |
| `authority` | `_authorize` | `run['id']` | `run` | 1 |
| `authority` | `_envelope_entry` | `run['id']` | `run` | 1 |
| `authority` | `_record` | `run['id']` | `run` | 1 |
| `authority` | `_visual_verdict` | `run['id']` | `run + DISPATCHING` | 1 |
| `authority` | `_waive` | `run['id']` | `run + DISPATCHING` | 1 |
| `batch_landing` | `_mark_task_merged` | `run['id']` | `run` | 1 |
| `benchmarks` | `brief` | `run['id']` | `run` | 1 |
| `benchmarks` | `submit` | `run['id']` | `run` | 2 |
| `board_card` | `_save_card` | `run_id` | `run` | 1 |
| `board_card` | `attach_at_start` | `run_id` | `run` | 1 |
| `board_card` | `link` | `run_id` | `run` | 1 |
| `board_card` | `publish` | `run_id` | `run` | 1 |
| `board_card` | `sweep` | `run['id']` | `run` | 1 |
| `clean_restack` | `job_restack` | `run['id']` | `run + DISPATCHING` | 1 |
| `cleanup` | `_record` | `run['id']` | `run` | 1 |
| `commands` | `record` | `-` | `web-commands` | 1 |
| `commands` | `recover_interrupted` | `-` | `web-commands` | 1 |
| `commands` | `transition` | `-` | `web-commands` | 1 |
| `configcmd` | `apply_run_quota` | `run['id']` | `run` | 1 |
| `configcmd` | `apply_run_routing` | `run['id']` | `run` | 1 |
| `configcmd` | `apply_run_verification` | `run['id']` | `run` | 1 |
| `configcmd` | `run_set` | `run['id']` | `run` | 1 |
| `conformance` | `probe_vision` | `run['id']` | `run + capability-trust` | 1 |
| `conformance` | `probe_vision` | `run['id']` | `run + route-concurrency` | 1 |
| `convergence` | `_finish_lane_review` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `_review_stalled` | `t['run']['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `_visual_blocked` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `cap_waive` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `decide` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `disposition` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `fallback_review` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `job_converge` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `job_convergence_review` | `run['id']` | `run` | 1 |
| `convergence` | `job_lane_visual` | `run['id']` | `run` | 4 |
| `convergence` | `job_lane_visual` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `review_only` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `revoke_lane_gate` | `run['id']` | `run` | 1 |
| `convergence` | `revoke_lane_gate` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `waive_kinds` | `run['id']` | `run + DISPATCHING` | 1 |
| `ctx_alert` | `_notice` | `run['id']` | `run` | 1 |
| `db` | `try_transaction` | `-` | `caller's` | 1 |
| `discovery` | `_end_stale_bindings` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `_amendment_undelivered` | `run['id']` | `run` | 1 |
| `dispatch` | `_cancel_pending_launch` | `run['id']` | `run + TRIAL_EVENTS` | 1 |
| `dispatch` | `_claim_supervisor` | `run['id']` | `run` | 1 |
| `dispatch` | `_end_dispatch` | `run['id']` | `run` | 1 |
| `dispatch` | `_end_dispatch` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `_end_inline` | `run['id']` | `run` | 1 |
| `dispatch` | `_fence_integrate_jobs` | `run['id']` | `run` | 1 |
| `dispatch` | `_finish` | `owner` | `run + DISPATCHING` | 1 |
| `dispatch` | `_hc_supervise` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `_herdr_agent_start` | `run['id']` | `run` | 1 |
| `dispatch` | `_launch_notice` | `run['id']` | `run` | 1 |
| `dispatch` | `_mark` | `owner` | `run + TRIAL_EVENTS` | 1 |
| `dispatch` | `_planner_continuation` | `run['id']` | `run` | 1 |
| `dispatch` | `_record_account_answer` | `run['id']` | `run` | 1 |
| `dispatch` | `_record_auto_trust` | `run['id']` | `run` | 1 |
| `dispatch` | `_record_launch` | `run['id']` | `run + TRIAL_EVENTS + session-binding` | 1 |
| `dispatch` | `_recovery_blocked` | `run['id']` | `run + TRIAL_EVENTS` | 1 |
| `dispatch` | `_revoke_task` | `run['id']` | `run` | 1 |
| `dispatch` | `_set_dispatch` | `d['run_id']` | `run + session-binding` | 1 |
| `dispatch` | `_trial_recovery` | `run['id']` | `run + DISPATCHING` | 1 |
| `dispatch` | `_trial_recovery` | `run['id']` | `run + TRIAL_EVENTS` | 1 |
| `dispatch` | `dispatch` | `run['id']` | `run + DISPATCHING` | 1 |
| `dispatch` | `job_launch_agent` | `run['id']` | `run` | 4 |
| `dispatch` | `job_notify_worker` | `run['id']` | `run` | 2 |
| `dispatch` | `job_route_fallback` | `run['id']` | `run + DISPATCHING` | 1 |
| `dispatch` | `launch` | `run['id']` | `run` | 1 |
| `dispatch` | `queue_route_wait` | `run['id']` | `run` | 1 |
| `dispatch` | `reap_orphans` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `record_session` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `release_recovered_cooldowns` | `-` | `route-cooldowns` | 1 |
| `dispatch` | `revoke_integration` | `run['id']` | `run + session-binding` | 1 |
| `doctor` | `_probe_all` | `run_id` | `run` | 1 |
| `economics` | `ingest` | `run['id']` | `run` | 2 |
| `executor_context` | `_acknowledge` | `run['id']` | `run` | 1 |
| `executor_context` | `_clear_episode` | `d['run_id']` | `run` | 1 |
| `executor_context` | `_rotate` | `run['id']` | `run` | 1 |
| `executor_context` | `_set_threshold` | `run['id']` | `run` | 1 |
| `executor_context` | `_skip` | `run['id']` | `run` | 1 |
| `executor_context` | `check` | `current[0]['id']` | `run` | 1 |
| `executor_context` | `job_rotate` | `run['id']` | `run` | 1 |
| `executor_context` | `job_rotate` | `run['id']` | `run + DISPATCHING` | 1 |
| `fastlane` | `watch_files` | `run['id']` | `run` | 1 |
| `gates` | `_finish_review_job` | `run['id']` | `run + DISPATCHING` | 1 |
| `gates` | `_note_headless_reviewer` | `run['id']` | `run` | 1 |
| `gates` | `_record_quota_wall` | `run['id']` | `run + route-cooldowns` | 1 |
| `gates` | `_record_reviewer_packet` | `run['id']` | `run` | 1 |
| `gates` | `_reprompt_until_valid` | `run['id']` | `run` | 2 |
| `gates` | `_review_attempt` | `run['id']` | `run` | 3 |
| `gates` | `_review_attempt` | `run['id']` | `run + route-concurrency` | 2 |
| `gates` | `_review_attempt` | `run['id']` | `run + session-binding` | 1 |
| `gates` | `_reviewer_resume` | `run['id']` | `run` | 1 |
| `gates` | `_run_commands` | `run['id']` | `run` | 2 |
| `gates` | `_settle_review` | `run['id']` | `run` | 8 |
| `gates` | `_settle_review.failed` | `run['id']` | `run` | 1 |
| `gates` | `_settle_review.pointer_retry` | `run['id']` | `run` | 1 |
| `gates` | `await_canary` | `run['id']` | `run` | 2 |
| `gates` | `job_run_checks` | `run['id']` | `run` | 1 |
| `gates` | `job_run_checks` | `run['id']` | `run + DISPATCHING` | 1 |
| `gates` | `orchestrator_task_review` | `run['id']` | `run + DISPATCHING` | 1 |
| `gates` | `preexisting_failures` | `run['id']` | `run` | 1 |
| `gates` | `queue_review_fallback` | `run['id']` | `run` | 1 |
| `gates` | `queue_review_supervise` | `run['id']` | `run` | 1 |
| `gates` | `release_launched_review` | `run['id']` | `run` | 1 |
| `gates` | `review_only` | `run['id']` | `run` | 1 |
| `guide` | `_idle_executors` | `run['id']` | `run` | 1 |
| `guide` | `_usage_limit_stall` | `run['id']` | `run + route-cooldowns` | 1 |
| `guide` | `piggyback` | `run['id']` | `run` | 1 |
| `guide` | `status` | `run['id']` | `run` | 2 |
| `guide` | `wait` | `run['id']` | `run` | 4 |
| `hooks` | `_bound` | `run['id']` | `run` | 1 |
| `integration` | `_accept_composed` | `run['id']` | `run` | 1 |
| `integration` | `_gate` | `run['id']` | `run` | 1 |
| `integration` | `_integrate` | `run['id']` | `run` | 9 |
| `integration` | `_review_composed` | `run['id']` | `run` | 4 |
| `integration` | `job_integration_review` | `run['id']` | `run` | 1 |
| `jobs` | `_retire` | `run['id']` | `run + TRIAL_EVENTS` | 1 |
| `jobs` | `_run_attempt` | `run['id']` | `run` | 1 |
| `jobs` | `_run_attempt` | `run['id']` | `run + DISPATCHING` | 1 |
| `jobs` | `_stale` | `run['id']` | `run` | 1 |
| `jobs` | `_supervise_locked` | `run_id` | `run + DISPATCHING` | 1 |
| `jobs` | `cancel_run_jobs` | `run_id` | `run` | 1 |
| `jobs` | `execute` | `row['run_id']` | `run` | 1 |
| `jobs` | `kick` | `run_id` | `run + DISPATCHING` | 1 |
| `jobs` | `run_pending` | `rid` | `run + DISPATCHING` | 1 |
| `jobs` | `stop_cancelled_jobs` | `row['run_id']` | `run` | 1 |
| `lane_delta` | `offer` | `run['id']` | `run` | 1 |
| `land` | `_authorize` | `run['id']` | `run` | 1 |
| `land` | `_deploy` | `run['id']` | `run` | 2 |
| `land` | `_merge_all` | `run['id']` | `run` | 3 |
| `land` | `_post_approval` | `run['id']` | `run` | 1 |
| `land` | `_rebase_locked` | `run['id']` | `run + repository` | 1 |
| `land` | `_record` | `run['id']` | `run + repository` | 1 |
| `land` | `_record_deployed` | `run['id']` | `run + repository` | 1 |
| `land` | `_recover_conflicting` | `run['id']` | `run` | 2 |
| `land` | `_restack` | `run['id']` | `run` | 2 |
| `land` | `_settle_main_failures` | `run['id']` | `run` | 1 |
| `land` | `_update_branch` | `run['id']` | `run` | 1 |
| `land` | `cover_members` | `run['id']` | `run` | 1 |
| `land` | `job_auto_rebase.block` | `run['id']` | `run` | 1 |
| `landing_recovery` | `_checks` | `run['id']` | `run` | 1 |
| `landing_recovery` | `_reclaim_checks` | `run['id']` | `run + DISPATCHING` | 1 |
| `landing_recovery` | `job_verify` | `run['id']` | `run` | 2 |
| `landing_recovery` | `prove` | `run['id']` | `run` | 1 |
| `lifecycle` | `_close_landed_externally` | `run['id']` | `run` | 1 |
| `lifecycle` | `_close_landed_externally` | `run['id']` | `run + RUN_END` | 1 |
| `lifecycle` | `abandon` | `run['id']` | `run + RUN_END` | 1 |
| `lifecycle` | `close` | `run['id']` | `run` | 1 |
| `lifecycle` | `close` | `run['id']` | `run + RUN_END` | 1 |
| `lifecycle` | `resume` | `run['id']` | `run + DISPATCHING + repository` | 1 |
| `lifecycle` | `settle` | `run['id']` | `run + DISPATCHING + repository` | 1 |
| `lifecycle` | `settle_repository` | `run['id']` | `run + repository` | 1 |
| `lifecycle` | `start` | `run_id` | `run + DISPATCHING + repository` | 1 |
| `lifecycle` | `start` | `source['id']` | `run` | 1 |
| `plans` | `_repin_open_review` | `run['id']` | `run + session-binding` | 1 |
| `plans` | `job_plan_review` | `run['id']` | `run` | 2 |
| `plans` | `job_plan_review` | `run['id']` | `run + DISPATCHING` | 1 |
| `plans` | `request_review` | `run['id']` | `run + session-binding` | 1 |
| `plans` | `show_diagram` | `run['id']` | `run + route-learning` | 1 |
| `plans` | `submit_plan` | `run['id']` | `run + DISPATCHING` | 1 |
| `preflight` | `_signal` | `run['id']` | `run` | 1 |
| `preflight` | `preflight` | `run['id']` | `run` | 1 |
| `prompting` | `_queue` | `run['id']` | `run` | 1 |
| `prompting` | `prompt` | `run['id']` | `run` | 1 |
| `prs` | `_publish` | `run['id']` | `run` | 1 |
| `prs` | `ensure_pr` | `run['id']` | `run` | 1 |
| `prs` | `job_pr_sync` | `run['id']` | `run` | 1 |
| `prs` | `settings` | `run['id']` | `run` | 1 |
| `prune` | `_prune_one` | `run_id` | `run + repository` | 1 |
| `prune` | `_prune_one` | `run_id` | `run + session-binding + repository` | 1 |
| `questions` | `_answer_ended` | `run['id']` | `run` | 1 |
| `questions` | `_record` | `run['id']` | `run` | 1 |
| `questions` | `answer` | `run['id']` | `run` | 1 |
| `questions` | `scan` | `run['id']` | `run` | 1 |
| `queuecmd` | `_item_transaction` | `run_id` | `run + queue` | 1 |
| `queuecmd` | `add` | `-` | `queue` | 1 |
| `queuecmd` | `auto` | `run_id` | `run + queue` | 1 |
| `rebase_carry` | `_record_removal` | `run['id']` | `run` | 1 |
| `rebase_carry` | `attempt` | `run['id']` | `run` | 1 |
| `rebase_carry` | `attempt` | `run['id']` | `run + session-binding` | 1 |
| `rebase_carry` | `check_removed` | `run['id']` | `run + DISPATCHING` | 1 |
| `rebase_carry` | `resume_removal_waits` | `run['id']` | `run + DISPATCHING` | 1 |
| `raising` | `_report_defect` | `run['id']` | `run` | 1 |
| `raising` | `answer` | `run['id']` | `run` | 1 |
| `raising` | `close_stale` | `run['id']` | `run` | 1 |
| `raising` | `record` | `run['id']` | `run` | 1 |
| `raising` | `report` | `run['id']` | `run` | 1 |
| `raising` | `resolve_defect` | `run['id']` | `run + session-binding` | 1 |
| `rerun` | `_rerun_locked` | `run['id']` | `run + DISPATCHING` | 1 |
| `rerun` | `_rerun_planner` | `run['id']` | `run + DISPATCHING` | 1 |
| `review_submit` | `record_fallback` | `run['id']` | `run` | 1 |
| `review_submit` | `submit` | `run['id']` | `run` | 1 |
| `root_wake` | `_attach_native` | `run['id']` | `run + session-binding` | 1 |
| `root_wake` | `_claim` | `rid` | `run` | 1 |
| `root_wake` | `_expire_claims` | `run_id` | `run` | 1 |
| `root_wake` | `_finish` | `run_id` | `run` | 1 |
| `root_wake` | `_hold_busy` | `run_id` | `run` | 1 |
| `root_wake` | `_recover_reinstall` | `run['id']` | `run` | 1 |
| `root_wake` | `apply_pending` | `run_id` | `run` | 1 |
| `root_wake` | `attach` | `run['id']` | `run` | 1 |
| `root_wake` | `attach` | `run['id']` | `run + session-binding` | 1 |
| `root_wake` | `ensure` | `run['id']` | `run` | 1 |
| `root_wake` | `native_prompt_started` | `run_id` | `run` | 1 |
| `root_wake` | `native_stop_hook` | `run['id']` | `run` | 2 |
| `root_wake` | `observe` | `run['id']` | `run` | 1 |
| `root_wake` | `reconcile` | `run['id']` | `run` | 2 |
| `root_wake` | `record_root_activity` | `run['id']` | `run` | 1 |
| `root_wake` | `watchdog_tick` | `run['id']` | `run` | 2 |
| `route_learning` | `compact_route_audit_all` | `-` | `route-learning` | 1 |
| `route_override` | `issue` | `run_id` | `run + override-receipts` | 1 |
| `route_override` | `revoke` | `owner['run_id']` | `run + override-receipts` | 1 |
| `route_probe` | `_close` | `_first(owner)` | `run + route-probes + trial-limits` | 1 |
| `route_probe` | `_record` | `run_id` | `run + route-probes + trial-limits` | 1 |
| `route_probe` | `_reserve` | `run_id` | `run + route-probes + trial-limits` | 1 |
| `routechange` | `_clear_declared` | `run['id']` | `run` | 1 |
| `routechange` | `_declare` | `run['id']` | `run` | 1 |
| `routechange` | `change_route` | `run['id']` | `run + DISPATCHING` | 1 |
| `routechange` | `sweep_recovered` | `run['id']` | `run` | 1 |
| `routecmd` | `cooldown` | `-` | `route-cooldowns + route-learning` | 1 |
| `run_options` | `amend` | `run['id']` | `run` | 1 |
| `scoring` | `record_trust_acts` | `-` | `capability-trust` | 1 |
| `self_review_proof` | `gate` | `run['id']` | `run` | 1 |
| `self_review_subagents` | `_prepare` | `run['id']` | `run` | 1 |
| `self_review_subagents` | `_queue_compose` | `run['id']` | `run` | 1 |
| `self_review_subagents` | `_record` | `run['id']` | `run` | 1 |
| `self_review_subagents` | `job_subagent_review` | `run['id']` | `run` | 1 |
| `startup` | `_abandon_dead` | `run['id']` | `run` | 1 |
| `startup` | `_close` | `run['id']` | `run` | 1 |
| `startup` | `_notify` | `run['id']` | `run` | 1 |
| `startup` | `_update` | `owner['run_id']` | `run` | 1 |
| `startup` | `answer` | `run['id']` | `run` | 2 |
| `startup` | `hold` | `run['id']` | `run` | 1 |
| `startup` | `report` | `run['id']` | `run` | 1 |
| `storage.commands` | `_verify` | `-` | `machine` | 1 |
| `storage.move` | `_copy_to_sqlite` | `-` | `machine` | 1 |
| `storage.move` | `_drop_copy` | `-` | `machine` | 1 |
| `storage.move` | `_to_postgres` | `-` | `machine` | 2 |
| `storage.move` | `_undo` | `-` | `machine` | 1 |
| `storage.postgres` | `PostgresBackend.migrate` | `-` | `machine` | 1 |
| `storage.sqlite` | `SqliteBackend.migrate` | `-` | `machine` | 1 |
| `submit` | `request_scope_change` | `run['id']` | `run` | 1 |
| `submit` | `submit` | `run['id']` | `run` | 1 |
| `submit` | `submit_revision` | `run['id']` | `run` | 2 |
| `submit` | `submit_revision` | `run['id']` | `run + DISPATCHING` | 2 |
| `upgrade` | `upgrade` | `run['id']` | `run` | 1 |
| `visual_carry` | `match` | `run['id']` | `run + session-binding` | 1 |
| `visual_carry` | `proof` | `run['id']` | `run` | 1 |
| `visual_carry` | `record` | `run['id']` | `run` | 1 |
| `visual` | `_ingest_visual_outcome` | `run['id']` | `run` | 1 |
| `visual` | `_ingest_visual_outcome` | `run['id']` | `run + DISPATCHING` | 1 |
| `visual` | `_record_reclaim` | `run['id']` | `run` | 1 |
| `visual` | `capture_all` | `run['id']` | `run` | 3 |
| `visual` | `job_capture` | `run['id']` | `run` | 3 |
| `visual` | `job_capture` | `run['id']` | `run + DISPATCHING` | 4 |
| `visual` | `job_visual_review` | `run['id']` | `run + DISPATCHING` | 2 |
| `visual` | `record_reviewer_launch` | `run['id']` | `run` | 1 |
| `visual` | `stage_pictures` | `run['id']` | `run` | 1 |
| `watchdog` | `_store` | `run_id` | `run` | 2 |
| `web.fixtures` | `_add_resumable_run` | `run_id` | `run` | 1 |
| `web.synthetic` | `build_workspace` | `run_id` | `run + route-concurrency + session-binding` | 1 |
| `worktree_setup` | `record` | `run['id']` | `run` | 1 |
| `xl_review` | `_record_goldfish` | `run['id']` | `run` | 1 |
| `xl_review` | `audit_plan` | `run['id']` | `run` | 1 |
| `xl_review` | `audit_plan_job` | `run['id']` | `run` | 1 |
