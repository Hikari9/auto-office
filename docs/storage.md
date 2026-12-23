# Storage: SQLite and Postgres

Office keeps its run state in one database with two engines:

- **SQLite** (`runs.db`) is the default. It needs no setup.
- **Postgres** is optional. Use it when several runs write at once and SQLite's single writer makes them wait. The decision is in [ADR 0002](adr/0002-two-storage-backends-one-authority.md).

One engine serves the database at a time. The engine is named in `storage.json`. An upgrade never changes the engine and never moves data. Only `office db move` does either.

Check the active engine:

```
office db status
```

## Set up Postgres

Setup needs a Postgres server on this machine and an admin role that may create databases and roles.

```
office db setup --host 127.0.0.1 --port 5432 --database office --role office --admin-user <admin role>
```

The defaults are port 5432, database `office` and role `office`. Without `--host`, or with a loopback host (`127.0.0.1`, `::1` or `localhost`), setup's first connection uses the server's local socket when one answers. Otherwise that connection goes over TCP to the host you gave, or to `127.0.0.1` when you gave none. If you gave a loopback `--host`, a server answers on that TCP port, and the server on the socket does not listen there, setup stops and creates nothing. Pass the socket directory as `--host` when the socket's server is the one you mean. Setup creates the database and the login role if they are missing, and it records the connection in `storage-postgres.json` beside `runs.db`. That file holds no password: keep the role's password in `~/.pgpass`. Setup moves nothing. Office stays on SQLite until you move it.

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

1. takes the write lock. Every run waits behind it until the old database is fenced.
2. backs up the database under `backups/` beside `runs.db` and checks the backup;
3. copies every table to Postgres and compares counts and checksums with the source;
4. fences the old database so nothing can write to it, and switches `storage.json`. On SQLite, each old table is renamed, and its name becomes a view over a table that does not exist. A process that still has the old file open gets an error on every read and write, not an empty result. On Postgres, the `office` schema is renamed.

Afterwards `runs.db` is a small file that says the database moved, and the old SQLite file stays beside it as `runs.db.moved-<stamp>`. Run `office db status` to see the engine. Delete the old file yourself once you no longer need it.

If a move stops before the switch, the next Office command that opens the database undoes it: the source is unfenced and any copy is dropped. If it stops after the switch, that command finishes it.

## Move back to SQLite

```
office db move --to sqlite          # plan
office db move --to sqlite --yes    # do it
```

The backup this time is a Postgres dump. The move takes the machine-wide lock before it makes that dump, and holds it through the copy and the fence. Until the old copy is fenced, every Office client's writes to the Postgres database wait. Reads still work.

The move stops, with the Postgres data and `storage.json` as they were, in three cases:

- It cannot take the machine-wide lock within the 30 s wait limit, because Office transactions still hold it.
- Another session holds an open transaction that has written to an Office table. A read-only transaction does not stop the move. The refusal says so. End that transaction, then run the move again.
- The rows differ from the dump the move has just made, because a session outside Office wrote a row after the dump. Office's own writers wait for the lock, so they cannot. The dump stays in `backups/`. Run the move again to take a new one.

## How long a move takes

A move holds the write lock for the whole copy, so every run waits until it ends. The copy reads every row, so the wait grows with the database. A move back to SQLite also holds the lock through the Postgres dump. Plan the quiet window from the size of yours.

## What blocks a move

A move is refused, and nothing changes, while any of these holds. The refusal names each one.

| Refusal names | What it means | How to clear it |
|---|---|---|
| `job <id> (<kind>) of run <run> is claimed` | A worker holds an outbox job. | Wait for the worker to finish. If its process has exited, Office returns the job to the queue the next time it kicks that run's jobs. `office wait` does this on each poll. Then run the move again. A job of a closed or abandoned run is not named once its worker is proven gone. |
| `<role> lease <id> of run <run> task <task> is active` | A task holds its lease. | Wait for the task to finish. If its holder is gone, the lease ends four hours after its last renewal. To end it now, run `office revoke <task id> --run <run id>` with the run the refusal names, but only when that task should stop. |
| `run <run> is on Auto Office <line>, which cannot read postgres` | An open run is on a release line older than the current one. This check applies to a move to Postgres only, so a move back to SQLite is not refused for this reason. | Run `office upgrade <run id>` to see the change, then `office upgrade <run id> --apply` to make it. That changes the run's release line, not the database. It refuses while the run has a live dispatch or job: wait for it to finish, then run it again. Or end the run without landing it: `office close --run <run id> --abandon "<reason>"` stops the run, so first check that nothing in it must be kept. |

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

Use the cast when you compare a number stored in JSON. It reads the value as a number on both engines. Without it, a text value such as `"x"` counts as greater than 5 on both engines, because SQLite orders text above numbers. The cast is for the meaning you intend.

Use `AS INTEGER` only for whole numbers. It truncates a decimal on both engines, so 5.7 counts as 5. For decimals, use `AS REAL`. `tests/postgres/test_parity.py` checks these casts on both engines.

Where Office cannot translate a JSON comparison or sort, it raises an error instead of returning a different answer. The error usually names `json_needs_cast`. Some forms fail with Postgres's own type error instead, such as `ORDER BY coalesce(json_extract(payload_json, '$.n'), 0)` or arithmetic on a `json_extract` value. The remedy for all of them is the same cast. The forms are listed in [storage-locking.md](storage-locking.md#json-values).

Sorting by the alias or position of a selected JSON value can order rows differently on Postgres, with no error. There the value sorts by its JSON order, which puts strings below numbers; SQLite puts strings above them. Write a plain `json_extract(...)` expression in the `ORDER BY` instead of its alias or position, and Office sorts it the SQLite way. [storage-locking.md](storage-locking.md#json-values) lists the other differences.

## Routing evidence report

`scripts/routing_evidence_report.py` reads a SQLite `runs.db` file only. On a machine that uses Postgres it cannot report yet (#1729). Its `runs.db` is then the stub from the move, so run it only when `office db status` names SQLite.

## Daily backup

Back up every day. Office never overwrites a backup and never deletes one. A plain backup does not take the machine-wide lock.

For SQLite:

```
office db backup --verify
```

For Postgres:

```
office db backup --verify --admin-user <admin role>
```

The command writes `backups/runs-<stamp>.sqlite` (SQLite) or `backups/runs-<stamp>.dump` (Postgres), with a `.manifest.json` beside it that records each table's row count and checksum. `--verify` restores the file into a throwaway database and compares the result with the manifest. It fails when they differ. A file that fails is not a backup: take a new one, and find out why the two differed before you rely on the schedule. The command names the file in its error and leaves it in place, so remove it yourself once you have looked at it.

A backup counts only once it has been restored and compared. A file that was written but not verified is not a backup yet. Check an older backup at any time with `office db verify <backup file>`. It restores the file into a throwaway database and does not touch the live one.

For Postgres, `--admin-user` must be a role that may create databases. Office's own role cannot do this. The check creates a throwaway database, restores into it, and drops it. The check needs a `pg_restore` of exactly the server's major version. Office refuses any other version, a newer one too, and the error names the versions it found; set `OFFICE_PG_BIN` to the directory that holds the right one when it is not on `PATH`. The backup itself uses `pg_dump` of the server's version or a newer one.

Schedule it once a day, for example at 03:15 in cron:

```
15 3 * * * <path to office> db backup --verify
```

Use this line while Office is on SQLite. After `office db move --to postgres`, use the Postgres line instead: `15 3 * * * <path to office> db backup --verify --admin-user <admin role>`. Cron cannot answer a password prompt, so the admin role needs a `~/.pgpass` entry or trust for this host. Cron starts with a minimal environment, so put `OFFICE_DATA_HOME` and `OFFICE_STATE_HOME` in the crontab too when your shell sets them. Use the full path to `office`. Office does not delete old backups. Remove the ones past your retention period yourself.

Test the exact command on a throwaway database before you rely on it. Do not try it first on the live database.

SQLite: copy a backup file to a scratch directory as `runs.db`, then point the data home at it:

```
mkdir -p <scratch>/data && cp <path to backups/runs-<stamp>.sqlite> <scratch>/data/runs.db
OFFICE_DATA_HOME=<scratch>/data OFFICE_STATE_HOME=<scratch>/state office db backup --verify
```

Postgres: use a scratch home that holds a copy of `runs.db`, as above, and a Postgres server or database the live install does not use. With the scratch home as `OFFICE_DATA_HOME`, run these three commands in order:

```
office db setup --host 127.0.0.1 --port <scratch port> --database <scratch name> --role <scratch role> --admin-user <admin role>
office db move --to postgres --yes
office db backup --verify --admin-user <admin role>
```

The move is what makes the backup a Postgres dump.

## Locks

[storage-locking.md](storage-locking.md) lists which transactions take which locks, the cross-run rules, and the measured waits.
