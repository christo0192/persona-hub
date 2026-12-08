# Applying a migration to production

Use this when a merged change adds or changes files in `supabase/migrations/`. The deploy-db
workflow does the applying; your part is the dump before, the approval, and the check after.

Rules the migrations already follow (from the design): every migration has a down file with
the same name in `supabase/migrations_down/`; functions change by expand and contract, so the
app and the database can deploy in either order; Postgres runs the whole set in one transaction,
so a failure leaves nothing half done.

## Before

1. The change is merged to `main` and CI is green (its `db` job ran every migration up, down
   and up, and the closed-door checks).
2. Choose a quiet time inside working hours (someone must be around to check), not during a
   facts sync (at the `HUB_FACTS_AT` times in `deploy/fly/fly.toml`; unset: every full hour).
3. Dump first, on your computer (needs the PostgreSQL 17 client tools):
   `.venv\Scripts\python tools/deploy/dump.py --env-file .env.deploy --out-dir <private folder>`
   It writes the schema and the tables that cannot be rebuilt from the sources. Check that both
   files exist and are not empty. Add `--full` only if the migration rewrites lead data; that
   file holds lead data: private, encrypted folder only, delete it after step "After" 3.
4. See what will run:
   `.venv\Scripts\python tools/deploy/migrate.py --env-file .env.deploy up --dry-run`

## Apply

1. GitHub, Actions, **deploy-db**, Run workflow on `main`, `action = up`.
2. The `rehearse` job runs up, down, up on a scratch database. If it fails, stop: nothing
   touched production. Fix it in a pull request.
3. Approve the `apply` job. It:
   - lists the pending files,
   - turns the app's maintenance flag on (the app shows "Updating, back in a few minutes" and
     pauses writes),
   - applies every pending file in one transaction,
   - turns the flag off,
   - runs the closed-door checks.
4. If the apply step fails, nothing was applied and **the maintenance flag stays on** on
   purpose. Read the error (type and first line only, no secrets), fix the migration, and run
   the workflow again; or, to reopen the app without the change, turn the flag off with direct
   database access: `update private.app_flag set value = 'false' where name = 'maintenance';`

## After

1. The workflow's last step shows every closed-door check PASS.
2. Open the app: sign in, open the Leads list and a lead. The page header shows no
   "Updating" line.
3. Watch for an hour: no alert, the Ops page normal. Then delete any `--full` dump.

## Roll back

Use this if the migration applied but breaks the app.

1. Find the newest applied version:
   `.venv\Scripts\python tools/deploy/migrate.py --env-file .env.deploy status`
2. Run **deploy-db** with `action = down` and `confirm_version` = that version (14 digits).
   It applies that migration's down file and removes it from the history, in one transaction.
3. One migration per run: repeat for the next one if needed.
4. If a down file cannot undo it (data was rewritten), restore from the dump:
   [database-restore.md](database-restore.md), "From your own dump".
5. Revert the migration's commit on `main` so the next deploy does not apply it again.

## Every dialled call (migration 20261212001900_lead_dials)

This change has a data step after the migration: the first load of the dials. In this order:

1. **Before.** `python -m hub_worker --check` on the worker machine: the facts source's activity
   kinds must not include `attempts_day` (a mapping of that kind is refused anyway). In the
   Supabase SQL editor, `select kind, count(*) from private.activity_event group by kind`: no
   `attempts_day` rows (they would show twice). Then the load's bytes, which read nothing:
   `python -m hub_worker --load-dials --dry-run` (about one scan of the call view a chunk). Tell
   the owner the load's bytes before it runs: it is a production load counted against the
   one-shot process cap (`HUB_BQ_TOTAL_MAX_BYTES`).
2. **Migration up** (this runbook, "Apply"). The API then sends `dials.complete = false` and the
   lead page looks exactly as before. Its number sorts after `20261211001800_prune_seen`, which
   production already has: `migrate.py` refuses a pending file older than the newest applied one.
3. **Deploy the web app.** It handles `dials` absent, not complete and complete.
4. **Deploy the worker** (`HUB_FACTS_DIALS=on` by default). Its facts runs start keeping the dials
   of each window they read; the page still shows the stored calls only.
5. **The first load**, in a gap between facts runs (after the 20:00 run, or before 08:00 IST):
   hold the worker (`/data/HOLD`, then restart the machine so the lock is free), then through
   `hub-run`: `python -m hub_worker --load-dials` (default `--chunk-leads 20000`, about 400 MB of
   memory a chunk; `--chunk-leads 10000` if memory is short). It prints one line a chunk; when it
   says complete, remove the hold and start the worker (or let the monitor start it). A failed
   chunk keeps the chunks before it: run it again to resume. If the worker ran in between and the
   leads changed, the resume refuses (exit 1, "the leads changed since this load started"): run
   `python -m hub_worker --load-dials --restart`.
6. **Check.** The loader's lines (dials a lead, `kept_not_stored`, durations: values that never
   pass 1,000 would mean seconds, not milliseconds: stop and ask the owner); the next facts run's
   `dials_*` counts and `db_size` in `sync_run.rows`;
   `select pg_size_pretty(pg_total_relation_size('private.lead_dial'))`; and a lead the owner
   knows, on the page.

**Roll back.** `HUB_FACTS_DIALS=off` in the worker's settings: the next facts run marks the dials
not loaded and the page falls back to the stored calls at once, and the nightly prune stops
calling `worker.prune_dials`. The down migration drops the table, the view and the three
functions, deletes the `sync_state` rows `facts` / `dials` and `facts` / `dials_load`, and puts
back `api.open_lead` version 4 and `private.activity_page` version 1. Switching the dials on
again needs a new load: `--load-dials --restart` after the setting alone, `--load-dials` after the
down migration and a new up (which starts with the dials not loaded).
