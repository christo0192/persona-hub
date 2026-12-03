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
