# office doctor --lock

Reports who holds the database write lock and for how long. It is read-only: it never writes the database, never runs the route-probe sweep, and never migrates the schema.

## Command

    office doctor --lock [--json] [--threshold SECONDS]

`--lock` reports only: it cannot combine with --fix, --probe-vision or --probe-route (usage error, exit 2). `--threshold` defaults to 60. The command exits 1 when a recorded holder has held the lock longer than the threshold, and 0 otherwise. It also exits 1 when the probe itself fails.

## How it works

On SQLite, two facts are read separately.

1. Probe. The command opens runs.db read-write with no busy wait, runs BEGIN IMMEDIATE, then ROLLBACK. A BEGIN IMMEDIATE refused as locked means the lock is held. The probe takes and gives back the write lock and writes nothing. A missing database is reported as missing and is not created.
2. Holder record. `db.transaction` writes a small JSON file under the state home right after its BEGIN IMMEDIATE succeeds. The file is named runs-db-lock-<hash>.json, one per database, where the hash is of the resolved database path. It holds pid, argv (cut to 300 characters) and started_at (epoch seconds). The record is removed before COMMIT and before ROLLBACK, while the transaction still holds the lock, so one database has at most one record. If COMMIT is refused, the record is written again, because the transaction may still hold the lock.

The state home is OFFICE_STATE_HOME when set, otherwise the XDG state directory for auto-office.

On Postgres the command reads the server's lock table instead. Several runs can hold write locks at once, so it reports the transaction that has been open longest. There is no holder record, and stale_record is always null.

## Reporting rules

- Held with a known holder: the record names a live pid. held_seconds is now minus started_at, never below 0.
- Held with an unknown holder: no record, a malformed record (read as absent), or a lock taken outside db.transaction. held_seconds is null, so the threshold cannot fire.
- Held with a stale record: the record names a pid that is not running. It is reported under stale_record with reason "pid not running" and is not counted as the holder.
- Free with a record present: reported under stale_record with reason "lock not held". A record is never a holder while the lock is free.

## JSON

`office doctor --lock --json` prints the standard envelope (ok, lines, notices, next, data). ok is true when the exit code is 0. The lock report is in data:

    database            string           resolved runs.db path
    lock                string           "held", "free", "missing", or "error" when the probe failed
    holder              object or null   {pid, argv, started_at}; started_at is ISO 8601 UTC
    held_seconds        number or null   hold time of a known holder
    stale_record        object or null   {pid, argv, started_at, reason}
    threshold_seconds   number           the --threshold in effect
    over_threshold      boolean          a known holder has held the lock longer than the threshold

When the probe fails, data holds lock "error", error (the message) and over_threshold false.

## Limits

- On SQLite, a write outside db.transaction, such as the one-time route audit index build, is not recorded and shows as a hold with no record.
- pid reuse: a record whose pid was reused by an unrelated live process reports that process as the holder.
- If the state home is not writable, no record is written. The transaction still runs, and its holds are reported as unknown.
- The probe takes the write lock for an instant. A writer that arrives in that instant waits a few milliseconds.
