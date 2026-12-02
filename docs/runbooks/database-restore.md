# Restoring the database

Use this when data in the hosted database was lost or damaged. Most of the data (leads, calls,
people, analyses) can be rebuilt from the sources by the worker; what cannot is the app-owned
data (allow lists, admin and user rows, promise marks, program facts, playbook snippets,
erasure suppressions, flags, the work calendar, the access log). Supabase Pro keeps a daily
backup for 7 days; the dump before each production migration is the other copy.

## First, in every case

1. Stop writes: pause the worker so it does not write into a half-restored database:
   `fly ssh console --app <FLY_APP> -C "touch /data/HOLD"`, then
   `fly machine restart <machine id> --app <FLY_APP>` (it starts in hold).
2. Turn the maintenance flag on with direct database access (SQL editor in Supabase):
   `update private.app_flag set value = 'true' where name = 'maintenance';`
3. Write down what is wrong and since when (the access log and `private.sync_run` help).

## From the daily backup (whole database, up to a day old)

1. Supabase dashboard, Database, Backups: pick the newest backup from before the damage,
   Restore. The project is unavailable for a while; everything since that backup is lost.
2. After it finishes: `.venv\Scripts\python tools/deploy/migrate.py --env-file .env.deploy status`
   If migrations applied after the backup show `pending`, run deploy-db (`action = up`).
3. The restore brings back the worker role's old password. Set the current one again:
   `.venv\Scripts\python tools/deploy/provision.py --env-file .env.deploy` (it reuses the
   password in `.env.deploy`; nothing to change on Fly).
4. Go to "Finish" below.

## From your own dump (app-owned tables)

Use this when only app-owned data was damaged, or after a rollback that could not undo data.
Needs the PostgreSQL 17 client tools and the dump folder from
[production-migration.md](production-migration.md).

1. In the Supabase SQL editor, empty only the damaged tables, for example
   `truncate private.promise_mark;` (never a table you are not restoring).
2. Restore those tables' rows from the dump, with the connection details of `.env.deploy`
   entered at the prompts (the password is asked for, not typed on the command line):
   `pg_restore --data-only --table=promise_mark --schema=private --host <pooler host> --port 5432 --username postgres.<project-ref> --dbname postgres --password <folder>\<time>-app-tables.dump`
3. Repeat step 2 per table. Compare row counts with what you expect.

## Finish

1. `.venv\Scripts\python tools/deploy/verify.py --env-file .env.deploy`: every line PASS.
2. Maintenance flag off: `update private.app_flag set value = 'false' where name = 'maintenance';`
3. Release the worker: `fly ssh console --app <FLY_APP> -C "rm /data/HOLD"`, then
   `fly machine restart <machine id> --app <FLY_APP>`. Its next facts sync and the nightly
   housekeeping rebuild what came from the sources.
4. Sign in to the app and open a few leads. The Ops page shows the syncs running.

## Practice

Restore the newest daily backup into a scratch Supabase project once a quarter (design 5.4),
point a local `.env.restore-test` at it, and run `migrate.py status` and `verify.py` against it.
