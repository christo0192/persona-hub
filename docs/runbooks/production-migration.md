# Applying a migration to production

Use this when a merged change adds or changes files in `supabase/migrations/`. The deploy-db
workflow does the applying; your part is the dump before, the approval, and the check after.

Rules the migrations already follow (from the design): every migration has a down file with
the same name in `supabase/migrations_down/`; functions change by expand and contract, so the
app and the database can deploy in either order unless a section below says otherwise (the call
list: database first); Postgres runs the whole set in one transaction,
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

## Today's call list (migration 20261216002300_call_list)

Adds today's call list and the pre-call brief on Home (`api.call_list`, `call_list_team`,
`lead_brief`, `call_list_mark`), the table of call signals filled by a trigger on every call
analysis, the "Called" ticks, and the flag `brief_peer_replies` (off). Unlike the general rule
above, the order matters here: the new Home has no fallback.

Deploy, in this order:
1. **Database** (this runbook). It changes no existing function: `home_counts`, `home_breakdown`,
   `list_leads` and `todo_reason` are as before, so the web that is live keeps working unchanged
   on the new database (its Home card still reads `list_leads` and `home_counts`). The trigger only
   adds a row per call analysis; an older worker is unaffected.
2. **Web.** Home shows the call list and the brief. Never deploy this web before step 1: on an
   older database every advisor's Home card and the managers' "Today's calls by advisor" show an
   error (the old card is gone), and only the counts tile still works.
3. **Worker**, any time after step 1. Its nightly prune deletes ticks older than 7 days
   (`call_list_prune` in the night's run: `ok`). An older worker never prunes them: harmless for
   weeks (a few hundred rows a day).

Check after step 2: an advisor's Home shows the list with "Called today"; a manager's Home shows
one row per advisor; opening a lead shows the brief without a "What worked" reply summary (the flag
is off and stays off until summaries are vetted by the worker's masker; see `docs/api.md`).

Rollback, in this order:
1. **Web first**: redeploy the previous web; it works on either database.
2. Then the **database** with `action = down`. It drops the four functions, the signals (the next
   up rebuilds them from the call analyses), the ticks (lost: at most a week of "Called" marks) and
   the flag; nothing else changes.
3. The **worker** needs no rollback: on the older database its prune step records `absent` and the
   other prunes run as before.
Never roll the database back while the new web is live (Home would show errors until the web is
rolled back).

## Teams from the pod mapping (migration 20261215002200_pod_teams)

Adds a second source of teams beside HR reporting lines: the pod mapping (advisor name to pod,
read by every facts run), an admin-edited list of pod leaders, and the switch `team_source`
(`hr` at deploy). Nobody's access changes until an admin flips the switch. Day-to-day use (deciding
pods, flipping, rolling back, every message): [teams.md](teams.md). In this order:

1. **Database** (this runbook). The migration fills every person's team with today's HR manager
   and rewrites no lead row. The apply log shows `teams: 0 leads out of step in hr mode
   (expected 0)`; any other number means some lead's manager is already stale against HR: do not
   flip until the next facts run has brought it to 0 (Ops, "Teams" card). An older worker keeps
   running unchanged: in HR mode nothing it writes is altered.
2. **Web.** Admin gains "Teams and pods", Ops a "Teams" card. Until the worker reads the mapping
   they say "The pod mapping has not been read yet"; decisions can already be recorded and change
   nothing; the switch is blocked.
3. **Worker**, with the `pod_mapping` block in the private `sources.json`. Each facts run reads the
   mapping, places people and keeps the last good mapping if a read is empty, shrinks or fails.
   Check after its first run: Admin, Teams and pods shows the mapping line with its counts, Ops
   shows "out of step" absent (0).
4. **An admin decides and flips** (Admin, Teams and pods):
   - decide every pod in use: accept or correct each suggestion ("Decide"), choose "No leader"
     for the managers' pod and the other leaderless pods; only an active manager in HR (or
     leadership or admin) can lead a pod;
   - read the preview ("If teams came from the pod mapping"): how many leads gain, lose or move
     manager, and the per-manager table, with the business owner;
   - press "Use the pod mapping for teams", type the number of leads that change manager, and
     confirm. The leads move in batches of 5,000 with a progress line. Closing the tab is safe: the
     page continues when it is opened again, and otherwise the next facts run brings the rest in
     step (its count `leads_team_repaired`), so it can take until the next facts run.
   - Pods on the leads list and the lead page follow at the next facts run.
   Flip in a quiet hour after a facts run; the next morning, check that the nightly access check
   passed (no `access_check_failed`) and Ops shows no "out of step".

Rollback:
- **Behaviour** (seconds, no deploy): Admin, Teams and pods, "Go back to HR reporting lines",
  confirm. Managers return at once (in batches, as above); pods at the next facts run.
- **Worker**: only with the switch on `hr`. An older worker then ignores the mapping; the stored
  mapping and decisions stay.
- **Web**: harmless at any time (the section disappears; the switch stays as it is).
- **Database**: switch to `hr` first and let every lead come back in step (Admin, Teams and pods
  shows no apply under way and no "Apply now"); then roll the worker back; then `action = down`.
  The down file refuses while the switch is on `pod` ("switch teams back to HR first"), while any
  lead does not carry its HR manager or an admin apply ran in the last 30 minutes ("finish the
  teams apply first"), and drops the stored mapping and every pod decision.

## Chat transcripts (migration 20261214002100_chat_transcripts)

The lead chat reads the lead's masked call transcripts: a store in the database, filled by the
call analysis (the hand-off, no extra source reads) and, on the first question about a lead, by
one fetch from the transcript source (at most once a lead per IST day, under chat's own daily
source allowance, `HUB_BQ_CHAT_DAY_MAX_BYTES`). Three switches in the flag `chat_transcripts`
(`use`, `handoff`, `fill`), all `false` at deploy; each works only while the worker's `HUB_CHAT_TX`
is on too. Three deploys, then the flags, all on the same day. In this order:

1. **Migration up** (this runbook, "Apply"), with **deploy-db**. Nothing changes: the flag is all
   off, the old worker never calls the new functions, the old web app ignores the new status key.
   One thing is live at once, whatever the flag: `worker.chat_group` caches the group figures per
   lead per IST day, and the cache is cleared whole when any lead is erased, removed or deleted.
   Its number sorts after `20261213002000_lead_chat`.
2. **Deploy the web app.** It knows the two new progress steps (`fetching`, `transcripts`), the
   citation kind `transcript` and the line under an answer; nothing emits them yet. The web app
   must go before any flag is turned on: an older panel does not know the new steps.
3. **Prompt file and check.** Copy the approved `chat_prompt_v2.txt` into `/data/private` on the
   worker's volume (private content, never in the repository). Then, on the worker machine:
   `hub-run env HUB_CHAT=on HUB_CHAT_TX=on python -m hub_worker --check`. It must report chat
   transcripts on with the prompt `chat-v2` found, the store's size and cap, and exit 0. A missing
   or malformed v2 prompt makes `--check` exit non-zero; fix the file and check again. (A worker
   started that way does not stop: it logs one error line, `/healthz` warns `chat_prompt_invalid`,
   and chat goes on with prompt v1 and no transcripts.)
4. **Deploy the worker with `HUB_CHAT_TX=on`**, in a gap between facts runs. Do not change
   `HUB_CHAT_SLOTS` (the gate refuses a worker whose chat and job slots together pass its limit).
   Still nothing changes while the flag is off.
5. **Turn the flag on**, in the SQL editor, the same day, after step 3 passed:
   `update private.app_flag set value = value || '{"handoff": true}' where name = 'chat_transcripts';`
   then `'{"use": true}'`, then `'{"fill": true}'`. The status key `transcripts` turns true at the
   worker's next status beat.
6. **Watch**: `select worker.chat_tx_stats();` as the migration role (or the worker's status row):
   the store's size against its cap, the database size, today's fetches, failed fetches, source
   bytes, hand-off calls and evicted leads, and how many answers used transcripts. `db_size` and
   `chat_bq_spent` in `/healthz` (see [alerts.md](alerts.md)).

Every number in the flag is clamped by the database (store cap 0 to 2000 MB counted; write stop
300 to 100000 MB of database), so a bigger database plan needs only a flag change:
`update private.app_flag set value = value || '{"cap_mb": 24, "db_stop_mb": 900}' where name = 'chat_transcripts';`.

States while rolling out:

| Database | Web | Worker | Behaviour |
|---|---|---|---|
| new | old | old | as before |
| new | new | old | as before; `status.transcripts` false |
| new | new | new, flag off | as before |
| old | any | new | the worker's plan and hand-off find no functions: transcripts off (one log line each), chat as before |
| new | old | new, flag `use` on | must not happen: deploy the web app first |

**Roll back**, fastest first:

1. The flag, no deploy: `update private.app_flag set value = value || '{"use": false, "fill": false,
   "handoff": false}' where name = 'chat_transcripts';` Answers stop reading the store at the next
   question, no fetch starts, no write happens.
2. Give the space back at once (deleting rows does not shrink the database files; truncating
   does): `truncate private.chat_tx_call, private.chat_tx_miss, private.chat_tx_lead;` as the
   migration role. The group cache (`private.chat_group_cache`) is small and may stay.
3. Deploy the worker with `HUB_CHAT_TX=off`. The nightly prune of the store and of the group cache
   keeps running with the switch off, so what is stored still ends at its retention.
4. Only if the database objects must go, after step 3: the down migration (this runbook, "Roll
   back"). It moves a question at `fetching` or `transcripts` back to `reading`, restores the
   progress check, `worker.chat_heartbeat`, `worker.chat_group` (no cache), `worker.prune_chat` and
   `private.chat_status` (no `transcripts` key) as `20261213002000` left them, and drops the store,
   the cache, the new functions, the flag and the new ledger columns. Chat turns and audit rows
   stay.

## Lead chat (migration 20261213002000_lead_chat)

Chat answers questions about one lead from that lead's own record. It reaches no one until the
worker publishes its chat status, so the order is free of risk. In this order:

1. **Prompt file.** Copy the approved `chat_prompt_v1.txt` into `/data/private` on the worker's
   volume (private content, never in the repository).
2. **Migration up** (this runbook, "Apply"). The flag `chat_roles` starts as all four roles and
   `chat_peer_replies` as true. The API answers `status.reason = "off"` (no worker status row
   yet), so the lead page shows nothing of chat. Its number sorts after
   `20261212001900_lead_dials`.
3. **Deploy the web app.** The panel stays hidden while the reason is `off` or `role`.
4. **Pilot roles** (owner decision), in the SQL editor, for example PAs and managers only:
   `update private.app_flag set value = '["pa", "manager"]' where name = 'chat_roles';`
5. **Check the prompt before the switch.** On the worker machine, with chat on for this one
   command only: `hub-run env HUB_CHAT=on python -m hub_worker --check`. It must print a line
   `chat: on, slots 1, day 100, user 20, queue 20, keep 30 days, tool items refuse, prompt chat-v1
   found` and exit 0. A missing or malformed prompt prints `chat: on but DISABLED, the prompt is
   not usable (...)` and the check ends with `hub-worker: refusing to start: HUB_CHAT is on but the
   chat prompt cannot be used` (exit 2). Then fix the file in `/data/private` (step 1) and check
   again; do not deploy with chat on until it passes. (A worker started that way keeps analysis and
   the facts sync running with chat disabled, and `/healthz` warns; it does not take the worker
   down.)
6. **Deploy the worker with `HUB_CHAT=on`**, in a gap between facts runs (a deploy restarts the
   worker). Its status row (`sync_state` `analysis` / `chat`) appears within 30 seconds and chat
   opens in working hours.
7. **Watch** the first answers: `select * from private.chat_usage order by day desc limit 7;`
   (tokens, failures; no text, no lead, no user) and `chat_failing` in `/healthz`; `db_size`
   after a week.

Conversations are kept 30 days unless the person clears them (`HUB_CHAT_KEEP_DAYS`, 3 to 90; the
nightly prune calls `worker.prune_chat`), and at most 100 turns per person and lead.
Advisor reply summaries of enrolled peers (the group block) are on by default; to leave them
out at once, with no deploy: `update private.app_flag set value = 'false' where name =
'chat_peer_replies';`, and `'true'` to put them back.

**Roll back**, in this order:

1. `update private.app_flag set value = '[]' where name = 'chat_roles';` (chat disappears for
   everyone at once, no deploy). This alone is enough to stop chat.
2. Deploy the worker with `HUB_CHAT=off` (in a gap between facts runs), and check that `--check`
   prints `chat: off (HUB_CHAT)`. Do this before step 3: with chat on and the functions gone, the
   chat loop would log an error every 2 seconds.
3. Only if the database objects must go: the down migration (this runbook, "Roll back"). It drops
   the chat tables (and every stored question and answer), functions and view, the three
   rate-limit actions, the two flags and the worker's chat status row, and restores the earlier
   access-log check as NOT VALID so the chat rows already in the audit log stay.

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
