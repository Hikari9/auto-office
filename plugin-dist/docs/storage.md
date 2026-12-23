# Storage: SQLite and Postgres

Office keeps its run state in one database with two engines:

- **SQLite** (`runs.db`) is the default. It needs no setup.
- **Postgres** is optional. Use it when several runs write at once and SQLite's single writer makes them wait. The decision is in [ADR 0002](adr/0002-two-storage-backends-one-authority.md).

One engine serves the database at a time. The engine is named in `storage.json`. An upgrade never changes it: an upgrade only migrates the schema of the engine in use. Only `office db move` changes the engine.

Check the active engine:

```
office db status
```

## Set up Postgres

Setup needs a Postgres server on this machine and an admin role that may create databases and roles.

```
office db setup --host 127.0.0.1 --port 5432 --database office --role office --admin-user <admin role>
```

The defaults are port 5432, database `office` and role `office`. Without `--host`, setup uses the server's socket. Setup creates the database and the login role if they are missing, and it records the connection in `storage-postgres.json` beside `runs.db`. Setup moves nothing. Office stays on SQLite until you move it.

## Move to Postgres

Plan first. The plan changes nothing:

```
office db move --to postgres
```

Then, in a quiet window:

```
office db move --to postgres --yes
```

A move:

1. writes a backup under `backups/` beside `runs.db` and checks it;
2. takes the write lock, copies every table to the new engine, and compares counts and checksums with the source;
3. renames the old tables so nothing can write to them, and switches `storage.json`.

Afterwards `runs.db` is a small file that says the database moved, and the old SQLite file stays beside it as `runs.db.moved-<stamp>`. Run `office db status` to see the engine. Delete the old file yourself once you no longer need it.

## Move back to SQLite

```
office db move --to sqlite          # plan
office db move --to sqlite --yes    # do it
```

The steps are the same. The backup this time is a Postgres dump.

## How long a move takes

A move holds the write lock for the whole copy, so every run waits until it ends. Plan a quiet window of about 5 minutes for a database that size, and expect more for a bigger one. Time grows with the database, because a move reads every row.

Rehearsed on a copy of a 1.1 GB database with 666,388 rows:

- SQLite to Postgres: 123 s in total, with every writer blocked for 121 s.
- Postgres to SQLite (the way back): 175 s.

## What blocks a move

A move is refused, and nothing changes, while any of these holds. The refusal names each one.

| Refusal names | What it means | How to clear it |
|---|---|---|
| `job <id> (<kind>) of run <run> is claimed` | A worker holds an outbox job. | Wait for the worker to finish. If its process has exited, Office returns the job to the queue the next time it kicks that run's jobs. `office wait` does this on each poll. Then run the move again. |
| `<role> lease <id> of run <run> task <task> is active` | A task holds its lease. | Wait for the task to finish. If its holder is gone, the lease ends four hours after its last renewal. To end it now, run `office revoke <task id>`, but only when that task should stop. |
| `run <run> is on Auto Office <line>, which cannot read postgres` | An open run started on an older release line. This check applies only to a move to Postgres. | Run `office upgrade <run id>` to see the change, then `office upgrade <run id> --apply` to make it. That changes the run's release line, not the database. It refuses while the run has a live dispatch or job. Or end the run without landing: `office close --run <run id> --abandon "<reason>"`. |

## Check the database

```
office db verify
```

This reads every table in one pass and prints a row count and checksum for each, plus the integrity check. It blocks every writer until it has read the whole database, so run it in a quiet moment.

## Query the database

```
office db query "SELECT COUNT(*) AS n FROM events WHERE kind = 'test'"
```

A query is one read-only statement. The output is JSON with `ok`, `columns` and `rows`. Write the same statement for either engine, with one rule for numbers inside JSON:

```
office db query "SELECT COUNT(*) AS n FROM events WHERE CAST(json_extract(payload_json, '\$.n') AS INTEGER) > 5"
```

Use the cast when you compare a number stored in JSON. It reads the value as a number on both engines. Without it, a text value such as `"x"` counts as greater than 5 on both engines, because SQLite orders text above numbers. In a test, a plain comparison gave the same answer on both engines. The cast is for the meaning you intend.

A comparison that Office cannot translate fails on Postgres with an error, and most of those errors name `json_needs_cast`. An `ORDER BY` over a non-plain JSON expression currently gives a plain Postgres error instead. In both cases Postgres returns no answer rather than a different one. The forms are listed in [storage-locking.md](storage-locking.md#json-values).

## Routing evidence report

`scripts/routing_evidence_report.py` reads a SQLite `runs.db` file only. On a machine that uses Postgres it cannot report yet (#1729).

## Daily backup

Back up every day. Office never overwrites a backup and never deletes one.

For SQLite:

```
office db backup --verify
```

For Postgres:

```
office db backup --verify --admin-user <admin role>
```

The command writes `backups/runs-<stamp>.sqlite` (SQLite) or `backups/runs-<stamp>.dump` (Postgres), with a `.manifest.json` beside it that records each table's row count and checksum. `--verify` restores the file into a throwaway database and compares the result with the manifest. It fails when they differ.

A backup counts only once it has been restored and compared. A file that was written but not verified is not a backup yet. Check an older backup at any time with `office db verify <backup file>`.

For Postgres, `--admin-user` must be a role that may create databases. Office's own role cannot do this. The check creates a throwaway database, restores into it, and drops it.

Schedule it once a day, for example at 03:15 in cron:

```
15 3 * * * <path to office> db backup --verify
```

For Postgres, add `--admin-user <admin role>`. Cron starts with a minimal environment, so put `OFFICE_DATA_HOME` and `OFFICE_STATE_HOME` in the crontab too when your shell sets them. Use the full path to `office`. Office does not delete old backups. Remove the ones past your retention period yourself.

Test the exact command on a throwaway database before you rely on it. Do not try it first on the live database.

SQLite: copy a backup file to a scratch directory as `runs.db`, then point the data home at it:

```
mkdir -p <scratch>/data && cp <backup file>.sqlite <scratch>/data/runs.db
OFFICE_DATA_HOME=<scratch>/data OFFICE_STATE_HOME=<scratch>/state office db backup --verify
```

Postgres: on a scratch server, use a scratch home as above. Run `office db setup` there with its own database name, then `office db move --to postgres --yes`, then the Postgres command above. The move is what makes the backup a Postgres dump.

## Locks

[storage-locking.md](storage-locking.md) lists which transactions take which locks, the cross-run rules, and the measured waits.
