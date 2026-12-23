# Two storage backends, one authority at a time

Status: accepted. This supersedes [0001](0001-sqlite-single-state-authority.md).

## Context

Office keeps its run state in one database: runs, dispatches, leases, jobs, events and route records. The default is `runs.db`, a SQLite file in WAL mode. SQLite has one writer for the whole file, so when several runs work at once, each write waits for every other run's writes. Some installs need the state on a Postgres server, where writes to different runs can proceed together.

## Decision

1. SQLite is the default. Postgres is optional. `office db setup` creates a database and a login role on a local Postgres server and records the connection in `storage-postgres.json`. Nothing moves until `office db move --to postgres --yes`.
2. One engine is the authority at a time. `storage.json` names the engine that serves the database. `office db move` takes the write lock, backs up the source, copies the data, compares the copy with the source, fences the source and then switches `storage.json`. A move back to SQLite takes the machine-wide lock before its Postgres dump. The next Office command that opens the database undoes a move that stopped before the switch, and finishes one that stopped after it.
3. Every write transaction names its run and the cross-run rules it relies on: `db.transaction(con, run_id, rules=...)`. SQLite ignores the names because its file has one writer. Postgres takes advisory locks in a fixed order: the machine lock, then the run's lock, then each named rule's lock (`storage_rules.ORDER`). `docs/storage-locking.md` lists every site, and a test (`tests/test_transaction_scopes.py`) fails when the code and that list disagree.
4. Work that must see one state (schema migration, the move, and verify) takes the machine lock exclusively, so every other writer waits. A plain backup does not take it. On Postgres a machine-wide request queues for at most 500 ms, holding back new writers, then steps out and tries again until the 30 s wait limit, where it stops with nothing written. The first plan used 200 ms. The measurements below chose 500 ms.
5. By default, Postgres transactions run at READ COMMITTED with these explicit locks. They do not retry on serialization errors. The SERIALIZABLE test mode below is the only exception.

## Why not SERIALIZABLE with retries

- Postgres SERIALIZABLE tracks what a transaction read with predicate locks, which can cover a whole page or table. Runs that write at the same moment can cancel each other although each touches only its own rows. Retrying those cancellations costs throughput and leaves the cause in place.
- A retry hides a missing rule. A cancelled write looks like bad luck. With explicit locks, a missing rule is a failing test that names the transaction.
- `OFFICE_PG_SERIALIZABLE=1` stays as a test mode. It takes the same locks before a SERIALIZABLE transaction begins, so a serialization failure then points at a transaction that did not share a lock. That failure is a lead, not proof of a missing lock. Two load tests run in the default mode.

## Measurements

Measured 2026-12-23 on an Apple M5 Pro (18 cores) with other work on the host. Load average was 11 to 28 across the series. On an idle machine the waits would be at most these values. Source: `docs/storage-locking.md`.

Twelve runs at once, each submitting and approving a plan, dispatching three tasks, and repeating `status`, `context` and `queue` for 30 s:

| Measure | SQLite | Postgres |
|---|---|---|
| Commands run | 8,194 | 2,293 |
| Write transactions | 5,966 | 1,839 |
| Waits on another run | 2,166 | not recorded |
| Median wait on another run | 14 ms | not recorded |
| Worst wait on another run | 1,092 ms | 394 ms |
| Worst wait of a run behind a machine-wide transaction | not applicable | 560 ms |
| Worst wait of a machine-wide transaction itself | not applicable | 284 ms |

The command counts depend on how much work each run got under that load, so read the waits, not the counts. The table row is one run; the rounds below are separate.

Why 500 ms and not 200 ms: at 12 runs, three 30 s rounds at 200 ms gave a worst machine-wide wait of 541 to 637 ms. Three 30 s rounds at 500 ms gave 302 to 385 ms. The runs' waits were no worse at 500 ms. One earlier round at 200 ms reached 1008 ms. The measurements show the effect. They do not establish the mechanism.

## Consequences

- An upgrade never changes the engine or moves data. Only `office db move` does either.
- A move holds the write lock for the copy, so writers wait for its length. Rehearsed on a copy of a 1.1 GB database with 666,388 rows: SQLite to Postgres took 123 s, with writers blocked for 121 s. The way back took 175 s. Time grows with the database. [storage.md](../storage.md) gives the window to plan.
- `scripts/routing_evidence_report.py` reads only SQLite files (#1729).
- A new write transaction must name its run and rules, and `docs/storage-locking.md` must list them.
- `office db backup --verify` writes a copy and restores it to check it. A backup counts only after that check.
- A JSON comparison or sort that Postgres cannot translate raises an error instead of returning a different answer. The error usually names `json_needs_cast`; some forms fail with Postgres's own type error. The remedy is the same cast. The forms are listed in [storage-locking.md](../storage-locking.md#json-values).
