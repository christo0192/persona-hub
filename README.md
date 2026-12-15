# Persona Hub

Backend for a role-based sales dashboard: a Postgres (Supabase) schema where
database functions are the only door to lead data, and a worker that syncs facts
and analyses call transcripts.

Status: milestone 2 build: database, worker and web app. The web app is not deployed yet. The
deploy kit (worker image, Fly and Cloudflare settings, database tools, manual deploy workflows,
runbooks) is in the repository; see "Deploying and operating".

## Rules for this repository

- No lead data, transcripts, quotes, people's names or exports. Tests and the dev seed use synthetic data only.
- No secrets. Keys and source table names come from the environment or untracked config files.

## Layout

| Path | What it is |
|---|---|
| `supabase/migrations/` | Schema, roles, access functions. Supabase CLI naming (`YYYYMMDDHHMMSS_name.sql`) |
| `supabase/migrations_down/` | One down file per migration, same file name; applied newest first |
| `supabase/config.toml` | CLI settings: the API exposes schemas `api` and `app` only; the two sign-in hooks |
| `db/bootstrap/supabase_emulation.sql` | Test only: the roles, `auth` schema and `auth.uid()` a Supabase project provides |
| `db/tests/` | Database tests (pytest + psycopg) |
| `db/seed/seed.py` | Synthetic data for the dev environment |
| `tools/pgtest/` | Project-local Postgres 17 for tests (no Docker, nothing system-wide) |
| `tools/devstack/` | Local development stack for the web app: database `hub_dev`, pinned PostgREST, dev sign-in gateway |
| `tools/loadtest/` | Load test: volume generator of invented data, timing harness, table sizes (docs/loadtest.md) |
| `web/` | The app: React, Vite and TypeScript, built as static files (see `web/README.md`) |
| `worker/src/hub_worker/` | The worker process (Python package `hub_worker`) |
| `worker/tests/` | Worker tests; `worker/tests/db/` run against a real Postgres as role `hub_worker` |
| `worker/private.example/` | Invented prompt, taxonomy, persona rules, status map and masking words for tests |
| `worker/private/` | The real private content (gitignored, never committed) |
| `worker/.env.example` | Every worker setting, with placeholders |
| `deploy/worker/` | The worker's container image: Dockerfile, pinned Python lock and CLI lockfile, entrypoint, the model gate (the CLI as its own OS user), selftest |
| `deploy/fly/fly.toml` | The worker's Fly app: one machine in Mumbai, a volume, the health check, no public service |
| `deploy/cloudflare/cron/` | Cloudflare Worker, the monitor: starts the worker for working hours and the nightly housekeeping, checks it, sends alerts; called by the database's scheduler at `POST /run` (no Cloudflare cron trigger) |
| `web/public/_headers`, `_redirects` | Cloudflare Pages security headers (strict CSP) and the app routes' fallback |
| `tools/deploy/` | Database tools: migrate, provision, auth settings, the monitor's schedule (pg_cron), closed-door checks, dump, rehearsal |
| `docs/runbooks/` | Deploying and operating, step by step |
| `.github/workflows/ci.yml` | CI: `db` (with the deploy tools), `worker`, `worker-image` (image build and selftest), `cron` and `web` (with an end-to-end run under the production CSP) jobs |
| `.github/workflows/deploy-*.yml` | Manual deploys of the database, web app, worker and cron, each behind an approved environment |

## Running the database tests

Tests use pytest and psycopg against a real Postgres 17 instead of pgTAP, so the
repository has one test toolchain that also runs on Windows.

First time (from the repository root):

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r db/requirements.txt
npm ci --prefix tools/pgtest          # Postgres 17 binaries into tools/pgtest/node_modules
```

Every time:

```powershell
$env:PYTHONIOENCODING = "utf-8"
.venv\Scripts\python -m pytest db
.venv\Scripts\ruff check --config db/ruff.toml db tools
```

On Linux or macOS use `.venv/bin/...` instead of `.venv\Scripts\...`.

Where the tests run:

- If `HUB_TEST_DATABASE_URL` is set, against that server. It must be Postgres 17 and the
  URL's user must be able to create roles and databases (a superuser). CI sets it to a
  `postgres:17` service container.
- Otherwise against the project-local server from `tools/pgtest`, started on first use
  (127.0.0.1, port 54329 or `HUB_PGTEST_PORT`, data in `.pgtest/`, gitignored). It keeps
  running between test runs; `python tools/pgtest/pgtest.py stop` stops it.

Each run creates a fresh database `hub_test_<pid>`, applies the Supabase emulation and every
migration, loads a small synthetic fixture world and drops the database at the end. The
migrations run as `hub_test_migrator`, a non-superuser with `CREATEROLE`, standing in for
Supabase's `postgres` role, so a migration that would need superuser fails in tests too.
Access checks always run as role `authenticated` (or `anon`) with `request.jwt.claims`
set the way PostgREST sets it, never as a superuser.

### Using the harness from other tests

```python
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "pgtest"))  # adjust depth
import pgtest

server = pgtest.server_url()                       # HUB_TEST_DATABASE_URL, else the local server
db_url = pgtest.fresh_hub_database("worker_test_db", server)   # emulation + all migrations
...
pgtest.drop_database(server, "worker_test_db")
```

`pgtest.create_database`, `bootstrap`, `migrate_up` and `migrate_down` are available
separately. The module needs `psycopg` (v3) installed in the calling environment.

## Running the app locally

No Docker and no Supabase project needed: the dev stack runs the real database functions
behind a real PostgREST, with synthetic data and a dev-only sign-in.

First time (from the repository root, after the database test setup above):

```powershell
npm ci --prefix web
```

Every time:

```powershell
.venv\Scripts\python tools/devstack/devstack.py start   # Postgres (tools/pgtest), hub_dev, PostgREST, gateway
cd web
npm run dev                                             # http://127.0.0.1:5173, pick a seeded account
```

`start` builds database `hub_dev` (Supabase emulation, every migration, `db/seed/seed.py`
with 2,000 synthetic leads) the first time and again whenever the migrations change (`--reset`
forces it), downloads PostgREST v14.18 from its GitHub release into `.devstack/` (SHA-256
pinned), starts it and a small gateway on 127.0.0.1:54330 (`/rest/v1` as on Supabase, and
`/dev-auth`, which issues tokens for seeded synthetic accounts only), and writes
`web/.env.development.local`. `stop` stops PostgREST and the gateway; it never stops Postgres,
which the database tests share. `status` shows what runs. Ports: `HUB_DEVSTACK_GATEWAY_PORT`
(54330), `HUB_DEVSTACK_POSTGREST_PORT` (54331), `HUB_DEVSTACK_ADMIN_PORT` (54332),
`HUB_PGTEST_PORT` (54329).

Checks, from `web/`: `npm run lint`, `npm run typecheck`, `npm test`, `npm run build`, and with
the stack running `npm run e2e` (Playwright, Chromium only; `npx playwright install chromium`
once if no browser is installed).

## The worker

One long-running Python process (`python -m hub_worker`) that keeps Postgres up to date and
reads each sales call once with one model, through the model's command line (`codex exec`).
It logs in as `hub_worker`, a plain login role that reaches the data only through the views in
schema `worker` and may execute twenty-five narrow functions in that schema:
`worker.prune_retention(integer)` (the access-log days, 14 to 365, default 90),
`worker.prune_seen(integer)` (the days final seen-transcript rows are kept, 30 to 500),
`worker.prune_dials(integer)` (the dials' days, 30 to 730, default 183),
`worker.access_check()`, `worker.lead_open_burst(integer)`, `worker.export_rows(text)` and
`worker.export_access_log(bigint, integer)`, the eight lead-chat functions ("Lead chat"
below: `worker.chat_claim`, `chat_set_question`, `chat_context`, `chat_group`, `chat_heartbeat`,
`chat_finish`, `chat_reclaim`, `prune_chat`) and the eight of the chat's transcript store ("Call
transcripts for the chat" below: `worker.chat_tx_plan`, `chat_tx_put`, `chat_tx_fill_done`,
`chat_transcript`, `chat_tx_handoff_want`, `chat_tx_handoff_put`, `prune_chat_tx`,
`chat_tx_stats`), and the two of teams from the pod mapping (`worker.lock_teams()`, the first
statement of the facts run's write transaction, and `worker.apply_person_teams()`, every
person's team for the current source; docs/api.md, "Teams and pods") (none of them executable by
any web role). It also
reads the database's size with the catalog function `pg_database_size` (no function of its own).

What it does, as loops of one scheduler (design 7.12), from 08:00 to 22:00 IST:

| Loop | When | What |
|---|---|---|
| poller | every 5 minutes | asks the transcript source for new transcripts, records every one in `transcript_seen`, and creates an analysis job for each call of a qualified lead (a call over 5 minutes) |
| job runner | continuously, 2 slots | claims up to 3 calls of one lead, fetches their text, masks it in memory, sends the masked text to the model with a digest of what is already stored about the lead (other calls' one-line summaries, stored items, the current story; never an earlier transcript), checks the answer (verbatim quotes, schema, keys), places the lead's persona by the approved rule from what the lead said, stores the model's short story of the lead across calls on the lead card (display only), and writes the results and the job's completion in one transaction |
| facts sync | at the `HUB_FACTS_AT` times (unset: on the hour; production: five a day), and at once on start when one of those times passed since the last good run (or there is none) | people, leads, calls (only calls that connected or lasted a minute, by default: "Which calls are stored" below) and activity from the facts source on BigQuery (below); at the end of the run it measures the database size ("Database size" below); then re-checks transcripts waiting for their lead. Without `sources.json` in the private directory the loop says "not configured" once and stays idle |
| model health | every 15 minutes | a real job that succeeded in the last 15 minutes counts; otherwise one tiny probe when the queue is idle (none while the weekly limit floor holds: then `held`). Recorded in `sync_state` (`analysis` / `codex_health`) |
| lease reclaimer | every minute, also outside working hours | jobs whose lease ran out go back to the queue (failed after 3 attempts); stops the process if its single-instance lock was lost |
| monitor | every minute, also outside working hours | reads what `/healthz` reports as warnings: the age of the last good facts run, the oldest waiting job, the model's pause and health record, today's share of quotes that passed the verbatim check, users over the lead-open limit in the last hour (a count, never who), the last nightly access check, and the database size the last facts run measured (counts, sizes, times and rates only) |

When the facts sync runs (`HUB_FACTS_AT`): a comma-separated list of IST times `HH:MM`, each
inside the working window, none twice, in any order; unset, every full hour of the window
(08:00 to 21:00). Every run scans the same large amount of the source whatever changed, so each
time costs the same: choose as few as the app's users need and lower `HUB_BQ_DAY_MAX_BYTES` to
match (below). Production runs five a day, `08:00,11:00,14:00,17:00,20:00`
(`deploy/fly/fly.toml`). What "fresh" means follows the times: `/healthz` warns `facts_stale`
in working hours when the last good run (counted from the day's start at the earliest) is older
than the longest gap between facts times, the window's start and stop counting as ends, plus one
hour. That is 2 hours hourly, as before, and 4 hours for the production times, where one failed
run is reported about an hour after its time. The app's data-age line follows the same limit:
the monitor records it with the times in `sync_state` (`facts` / `schedule`) at start-up and
whenever the stored copy differs, and `api.data_freshness` turns amber past it and red past twice
it or 6 hours, whichever is longer (`docs/api.md`). A restart shortly after a run waits for the
next time; a restart after a missed time runs at once. Transcripts waiting for their lead or call
row wait up to one gap for the next run. `--check` prints the times and the limit.

Rules the job runner keeps: two slots never hold the same lead; the lease is extended every 60
seconds while the model runs; a usage limit or login problem pauses all claiming for 30 minutes
(doubling to at most 4 hours) and then one call probes; ordinary failures retry after 1, 4 and
15 minutes; a call whose part of a batch answer was rejected is retried on its own; text that
masking will not release is never sent and the call is marked failed with the reason; nothing
is written when a lease was lost. The model CLI's process gets an allowlisted environment (no
connection strings, key paths or log salt) and a fresh empty working directory per run, and the
prompt tells the model, in code-owned text, that the transcripts are data and never instructions.
The lead story is asked once per run, in the latest call's section; code drops it (keeping the
previous story, marked stale) when it is too long, fails masking, or names a number, date,
amount or program that is not in the calls or the digest sent, and it never feeds personas,
promises or statistics. Prompt v6.2 (owner decision of 3 December 2026) adds two things to the
same read, with no extra model call. Every call section lists its advisor factors: what the
advisor said or failed to do on that call that made enrolling less likely, each with an ADV code,
a verbatim quote and whose line it is (the advisor's, or the lead's line that got no answer); code
checks the quote and its speaker, keeps at most 3 a call and stores them in their own table
(`advisor_factor`), never as lead items, so they never feed the persona rule, the card or any
statistic. The section that carries the story also says why the lead has not enrolled so far
(`not_enrolled`: whose side, an objection code for the lead's side, an advisor-factor code for
the advisor's, short reasoning, confidence); code grounds both codes in the lead's stored and new
rows, recomputes the side from what survives and stores the note on the lead's insight row,
keeping the previous one (marked stale) when a read produces none. The private taxonomy must
carry the `advisor_factors` dimension or the worker refuses to start. A stop (SIGTERM) finishes in-flight work for up to 75 seconds,
then ends the model's processes and leaves unfinished jobs to lease expiry.

`--housekeeping` (run once at night) runs these steps in order, each on its own (a step that
fails is logged and the next one still runs); the night's `sync_run` row (lane `housekeeping`)
lists the failed steps and each step's counts:

| Step | What |
|---|---|
| `late_transcript_sweep` | sweeps `HUB_SWEEP_DAYS` (60) days of transcripts for late rows, and records only the rows that can matter: status completed (or none), the lead loaded in `lead` (with an India lead id), and the call's row in `call` or a source call time in the last `HUB_SWEEP_RECENT_DAYS` (3) days (the call may still load). Every other row is counted by reason (`skipped`: `not_completed`, `lead_not_loaded`, `call_not_loaded`) and not recorded; the source lists calls of every country, and recording all of them would fill the database. Nothing is lost, only delayed: the sweep reads the whole window every night, so a skipped row is recorded the night its lead or call row has arrived. The 5-minute poll still records every row it detects |
| `reconciliation` | re-checks rows waiting for their lead or its qualification; counts rows waiting for a call row (`waiting_for_call`; a transcript of a dial that was not stored waits there and closes as `call_not_loaded` after 48 hours, never becoming a job) |
| `approach_stat` | "what moved leads forward" (design 7.10) for today: per persona, objection and approach, leads and enrolled with the rate and its 95% Wilson interval; the unit is a lead and objection at the first raise before the sale, the outcome a sale within 60 days (only raises whose 60 days have passed count); `gate_passed` on the winner only, when it has 30 leads or more, 10 enrolled or more, a 95% interval of its difference from the rest of the cell (Newcombe) that excludes zero, and holds in both halves of a stable split of the leads. While no exchange carries an approach code (the approach list is not approved yet) it writes nothing and says so once in the log |
| `persona_stat` | each persona's row for today: `leads`, `enrolled` (enrolled and not a prior customer), `provisional`, and the method split of design 7.11 (`by_method`, `new_method_leads`); removed and erased leads are not counted. A rerun the same day replaces that day's nightly rows; earlier days, and a same-day row written by the importer, are never changed |
| `access_check` | the nightly production access check (design 10.2): for every user who has signed in, the lead count the access rules give (written out again from the design) against what the API's own identity check and scope predicate give, through `worker.access_check()`, which logs nothing and returns only counts and opaque user keys of differences. The result goes to `sync_state` (`housekeeping` / `access_check`); a difference fails the step and `/healthz` warns `access_check_failed` until a later night passes |
| `quality_audit` | the weekly quality audit (design 7.8), **off by default** because it spends model capacity (`HUB_QUALITY_AUDIT=true` switches it on): see "The quality gate and the weekly audit" below. Off, it says `{"skipped": "off"}` |
| `prune_history` | deletes rate counters older than 2 days, access-log rows older than `HUB_ACCESS_LOG_KEEP_DAYS` (90 by default; `worker.prune_retention` refuses anything outside 14 to 365, so a typo cannot wipe the log), replaced lead cards older than 30 days and quality audit rows older than 90 days. With the nightly export off (it has never run), access-log rows older than the setting are gone for good. Then `worker.prune_seen` trims the seen-transcript record (`transcript_seen`): closed rows that can never matter again (`not_india_or_unknown`, `lead_not_loaded`, `call_not_loaded`, `transcript_status_*`) a day after closing, and every other final row (`closed`, `not_eligible`, `job_created`) once its source call time is older than `HUB_SWEEP_DAYS` + 15 days (never under 30), so the sweep cannot meet it again. It never deletes an open row, a row closed in the last day, or a row whose analysis job can still run or finished in the last 61 days; analysis jobs themselves are never deleted, so a call is never queued twice. Counts: `seen_useless`, `seen_old`, `seen_keep_days`. Then, only while the dials are on (`HUB_FACTS_DIALS`, the facts run's own test), `worker.prune_dials` drops packed dials older than `HUB_FACTS_DIALS_KEEP_DAYS` (deleting rows left empty) and moves the dials' kept-from date forward. Counts: `lead_dial_deleted`, `lead_dial_trimmed`, `dials_keep_days`; with the dials off (or no facts source) it is not called and the step says `dials_prune: "off"`, so the documented rollback (off, then the down migration, which drops the function) never fails the night. Each of the three prunes commits on its own |
| `archive_mirror` | **built, never run against a warehouse** (off unless `HUB_ARCHIVE_MODE` is set): every finished analysis goes to the warehouse archive, one row per lead and change (see [docs/archive-schema.md](docs/archive-schema.md) and [docs/runbooks/archive.md](docs/runbooks/archive.md)). Page by page in the order of `worker.archive_changed`, it builds each lead's document (`worker.archive_docs`), skips a lead whose canonical text still hashes to its mark, appends the rest with one load job a page (`HUB_ARCHIVE_BATCH`, at most `HUB_ARCHIVE_NIGHT_MAX` a night, within `HUB_ARCHIVE_MINUTES`), and only after the job is done writes the marks (`private.lead_archive_mark`) and moves its kept position (`sync_state` `housekeeping` / `archive_mirror`); a failed job marks nothing and the next night sends the page again. Before the changed leads, a full check (at most half the time budget, resuming where it stopped) has the database compare one slice of all analysed leads with their marks (each lead every `HUB_ARCHIVE_SWEEP_DAYS` nights; reason `sweep`), so a change no time stamp shows still arrives; only leads that differ are downloaded (`docs_read`), and `sweep_overdue` warns when slices fall behind. First of all, the ids erased since an hour before the previous run go to the erased-ids table (`housekeeping` / `archive_erased`). `dry_run` builds and counts and writes nothing. `on` without `HUB_BQ_ARCHIVE_CREDENTIALS` or the `archive` object of `sources.json` says "not configured". Load jobs only, no query text |
| `export_app_tables` | **built, never run** (it needs write access to a BigQuery results dataset that no account of this project has yet): replaces six app-owned tables of design 5.4 in the results dataset and keeps a date-stamped copy (`<table>_YYYYMMDD`) of each for `HUB_EXPORT_KEEP_DAYS` days; the access log is append-only instead (BigQuery keeps it longer than the database's `HUB_ACCESS_LOG_KEEP_DAYS`, 90 by default): each night only the rows with an id above the last id sent (kept in `sync_state`, `housekeeping` / `export_access_log`), in batches in id order, appended and never truncated, copied or pruned. Delivery of the log is at least once: a crash between a load and the write of the last id sends that batch again, with the same ids, so duplicates can be removed by id. It writes only to the destinations named in the `exports` object of `sources.json` (all seven tables, none ending in `_` and eight digits; without it the step says "not configured" and does nothing). Its own module (`app_export.py`), separate from the read-only query guard, sends no query text, only load, copy, list and delete jobs |

The exported rows carry personal data: emails (leadership allowlist, and `approved_by` or
`requested_by` where an email was recorded), user ids (promise marks, access log), people's
names (manual owner aliases), lead ids (promise marks, erasure requests, access log) and the
filters of logged calls (access log). The results dataset must be as closed as the source data.

### The weekly limit floor

The model's subscription is shared with the owner's own work, so the worker may use it only while
more than `HUB_MODEL_WEEKLY_MIN_LEFT_PCT` percent of its WEEKLY limit is left (production 33;
unset or 0: off). It is enforced in one place that every model call passes: the model runner asks
the floor's guard immediately before it starts the CLI for a prompt (the job runner's analysis
runs, the model health probe, the weekly quality audit and the quality gate's runs all go through
it). Readings come from the model gate's third request (`limits -m <model>`): the gate runs one
tiny call with a fixed prompt that holds no data, reads the subscription's limit windows from the
session log that call writes, deletes that log, and answers with checked numbers only. The weekly
window is the longest one of at least 6 days; a shorter window (some plans have a 5-hour one) is
left to the usage-limit pause. A model call needs a reading at most 5 minutes and 8 calls old
(`HUB_MODEL_LIMIT_CHECK_S`, `HUB_MODEL_LIMIT_CHECK_RUNS`); one reading at a time.

When the weekly window's left share is at or under the floor, no model call runs and no new
reading is taken until that window resets (plus one minute). Jobs wait: no slot claims work, and
a batch already claimed is delayed without counting an attempt and without the usage-limit pause,
so "Resume queue" cannot start calls under the floor. Fail closed: with the floor on and no valid
reading (the gate failed, the answer did not parse, no weekly window, the saved state could not be
read) no model call runs; the reading is tried again after 5 minutes, doubling to at most 30. The
newest reading and the guard's state are saved in `sync_state` (`analysis` / `model_limit`), so a
stop survives the morning restart (a stop saved under another floor is not kept). The log has one
line per change (running, stopped, resumed, unreadable). `/healthz` warns `model_floor_reached`
(with the left share and the reset time) and `model_limit_unread` (no valid reading for 30
minutes in working hours); the Ops page's Model card shows "Model weekly limit: N% left, floor M%,
resets ..."; `--check` prints the floor and the saved reading.

`--check` checks settings, the private files and that the database answers, prints which sources
are configured (never their names), the facts times, the BigQuery day account and the weekly
limit floor with its saved reading, and runs nothing.

Exit codes: 0 done (also when another worker already holds the lock), 1 a backfill batch
failed, 2 a setting or private file is missing or wrong, 3 the database cannot be reached, 4 a
backfill found another worker process holding the lock and did not run.

### The facts source on BigQuery

The facts sync reads people (HR), leads with every funnel cycle, every India lead id, calls and
CRM activity from BigQuery. Source names are private: project, dataset, table and view names,
and the few column names that would identify a vendor, live only in `sources.json` in the
private directory (shape: `worker/private.example/sources.json`; format described in
`worker/src/hub_worker/sources/facts_config.py`). CRM activity sources are declared mappings
in that file (table, key, lead key, time columns, kind), none by default, so adding one is
configuration plus a test.

Teams from the pod mapping (optional): `tables.pod_mapping` names the mapping table and the
`pod_mapping` object its two columns (`pa_name`, `pod`), the label of the managers' pod
(`managers_pod`, where leader suggestions are looked for) and the pods that have no leader
(`no_leader_pods`). Without `tables.pod_mapping` nothing is read and teams stay on HR. With it,
every facts run reads the mapping, places people by name and keeps the last good mapping when a
read is empty, shrinks or fails; which source teams come from is an admin's switch in the app
(Admin, Teams and pods; docs/runbooks/teams.md, and docs/runbooks/production-migration.md for the rollout).

Every query is one read-only `SELECT` with its values as parameters, is dry-run first, carries
`maximum_bytes_billed` (`HUB_BQ_FACTS_MAX_BYTES`, 5 GB by default) and is refused when it
would pass the total allowance. The long-running worker has an allowance per calendar day in
IST (`HUB_BQ_DAY_MAX_BYTES`, 110 GB by default): the count starts again at midnight IST, and a
refusal says it is the day's cap and when it resets. The default is sized for the hourly
schedule (`HUB_FACTS_AT` unset): at most 15 facts runs a day (on the hour from 08:00 to 21:00,
14 runs, plus one catch-up run at start) of about 2.5 GB each is about 37.5 GB; 110 GB is about
three times that, room for retries and a restart. Fewer times need less: production's five times
(about 15 GB with the catch-up run) are given 25 GB (`deploy/fly/fly.toml`), tighter than three
times because the day's count now survives a restart. It is the facts allowance of the worker's BigQuery day account
("The BigQuery day account" below), which a restart keeps. One-shot commands (`hub_worker.checks`, `--backfill-facts`,
`analysis_import pull-leads`) keep a total per process (`HUB_BQ_TOTAL_MAX_BYTES`, 20 GB by default). The bytes of each query
go to the run's `sync_run` row under `bq`, with the bytes the day has used so far
(`day_used_bytes`, `day_cap_bytes`). BigQuery 5xx, rate-limit and network errors are retried with the facts retry
times; a query error (a renamed column, a refused query) fails the run at once. One run scans
the leads view once: the ids it returns restrict the calls and activity queries.

### The BigQuery day account

The key that reads BigQuery is shared with other tools, so the long-running worker (the daytime
loops and the nightly `--housekeeping`) counts every BigQuery read in one account per IST day,
with two allowances so one kind of read cannot starve the other: facts queries
(`HUB_BQ_DAY_MAX_BYTES`, above) and every transcript read, that is the detect poll, the job
runner's text fetches, the nightly sweep and the quality audit's fetches
(`HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES`, 40 GB by default). Transcript reads go through the same guarded
runner as facts queries: one read-only `SELECT`, dry-run first, capped per query by
`HUB_BQ_MAX_BYTES_BILLED`. A query that would take its allowance past the limit is refused, and
from then on that kind is spent until 00:00 IST: every later read of it is refused without a dry
run. While a query runs its dry-run bytes are held, so two threads cannot both take the last gap.

The default of 40 GB comes from the code's own numbers, as the bytes of one poll on the real
source are not measured yet: 168 polls a day (every 5 minutes from 08:00 to 22:00), each reading
48 hours of partitions of six small columns, at a tenth of the 1 GB per-query cap is 16.8 GB;
the same again for text fetches (1,680 at BigQuery's 10 MB minimum bill); a few GB for the sweep
and the audit. Uncapped, the per-query cap alone allows 168 GB a day for the polls and over
1.5 TB with two job slots fetching at the cap. Production sets the value explicitly
(`deploy/fly/fly.toml`); measure one poll and adjust it:

```powershell
cd worker
.venv\Scripts\python -m hub_worker --poll-dry-run   # dry runs only: no data read, nothing billed
```

It prints the bytes one detect poll and the nightly sweep would scan, and the polls of a working
day at that size. A sensible allowance is about twice the day's polls plus a few GB.

#### What a text fetch scans

A text fetch reads the text column, so its window decides its cost. Each fetch is bounded on both
sides by its keys' own source call times (the partition column, recorded when the transcript was
detected): from the earliest minus one day to the latest plus one day. Until this bound existed a
fetch scanned from its earliest call up to now. Measured in production before the change: 147
jobs of calls from the last two days used 1.86 GB of a 5 GB day (about 15 MB a fetch); the text
column of every row of the last 60 days is about 0.55 GB in all; a backlog of about 14,000 calls
of the last 60 days (about 7,900 batches) would have spent the day's allowance after about 15
fetches, and the detect polls with it.

Fetch-ahead: when a claimed batch's texts are not cached, ONE query asks for the batch's keys plus
those of the next jobs the queue would hand out (queued or delayed jobs that are due, in the
claim order, read without locking or claiming anything), up to `HUB_FETCH_AHEAD_CALLS` calls
(400; 0 turns it off), in one window covering all of them. It runs only when its dry run fits
under the per-query cap and in what the day's allowance leaves above the poll reserve; otherwise
the batch-only query runs. The other texts wait in memory for their batches: at most
`HUB_FETCH_AHEAD_MAX_CHARS` characters (20,000,000; the batch's own texts are always kept, the
others in claim order until one does not fit), each dropped when its batch is settled, after
`HUB_FETCH_AHEAD_TTL_S` (3 hours) and at stop. Texts are never written to disk, a log line, the
database or an error message. Two job slots never send the same query: one fetches, the other
waits for it. Each fetch-ahead query logs one line of counts (keys asked, texts found and kept,
MB, window in days, cache hits since the last).

The poll reserve: every text fetch must leave `HUB_BQ_POLL_RESERVE_BYTES` (500 MB) of the day's
transcript allowance; the detect polls and the nightly sweep may use it. A fetch that would not
is refused without marking the allowance spent: the jobs wait until 00:00 IST without counting
an attempt (`last_error` `bq_poll_reserve`), the polls go on, and one log line a day says so.

The day is saved in `sync_state` (lane `facts`, source `bq_day`: an existing row type the worker
may write; the day, and per kind the bytes used, the limit and whether it is spent) after every
query that used bytes and after a refusal, and read at start: a restart the same day continues
the count, a new day starts at zero. Fail closed: until the day has been read, or after a save
failed, no BigQuery read runs; each later read tries again first.

When an allowance is used up (or the account cannot be read or saved):

| Caller | What it does |
|---|---|
| facts sync | the run fails at once, as before (a refused query is not retried) |
| detect poll | skips until 00:00 IST, saying so once; not a failed tick (while the account cannot be saved, each poll skips and tries again) |
| job runner | a refused text fetch is treated like "source cannot be reached": no attempt counted, the calls wait until 00:00 IST (`last_error` `bq_day_spent`, or `bq_poll_reserve` when only the poll reserve is left), or 2 minutes while the account cannot be saved (`bq_day_unsaved`); texts already cached are still used |
| nightly sweep | skips: `{"skipped": "bq_day_spent"}` (or `bq_day_unsaved`) in the night's run row |
| quality audit | stops: `stop` `bq_day_spent` (or `bq_day_unsaved`) |

`/healthz` warns (200, never a 503) `bq_day_high` at 80% of either allowance, `bq_day_spent` when
one is used up (a spent kind does not also count as high), and `bq_day_unsaved` while the day
cannot be read or saved; the body carries `bq_day` and `bq_facts_used_gb`, `bq_facts_limit_gb`,
`bq_transcripts_used_gb`, `bq_transcripts_limit_gb` (GB of 10^9 bytes). These are read from the
account itself, so they show even while the monitor cannot read the database. `--check` prints
both allowances and today's bytes (read only).

Backfill (design 4.4 steps 1 to 4), with the worker stopped:

```powershell
cd worker
.venv\Scripts\python -m hub_worker --backfill-facts --months 6 --dry-run   # bytes only, runs nothing
.venv\Scripts\python -m hub_worker --backfill-facts --months 6 --batch-days 31
```

It takes the single-instance lock, reads people and leads once, then loads calls in batches of
`--batch-days` (oldest first) and activity for the last `HUB_FACTS_ACTIVITY_BACKFILL_D` days,
each batch one ordinary facts run. Progress is kept in `sync_state` (`facts` /
`facts_backfill`): run it again after a failure and it resumes after the last batch that
committed; a finished backfill is not repeated unless `--restart` is given. It prints counts
only. With `HUB_FACTS_DIALS=on` each batch also replaces the stored dials of its own slice of
time; so does `analysis_import pull-leads` for the leads it pulls (both run ordinary facts runs).

First load of the dials (every dial without a call row, for the lead page), once, with the worker
stopped (in production on the worker machine, held, through `hub-run`):

```powershell
cd worker
.venv\Scripts\python -m hub_worker --load-dials --dry-run                # bytes only, runs nothing
.venv\Scripts\python -m hub_worker --load-dials [--chunk-leads 20000] [--restart]
```

It refuses unless `HUB_FACTS_DIALS=on`, takes the single-instance lock (exit 4 when the worker
holds it) and counts its bytes against `HUB_BQ_TOTAL_MAX_BYTES`. From the start of the IST day
`HUB_FACTS_DIALS_KEEP_DAYS` before today, it reads every lead that is not removed or erased in
chunks of `--chunk-leads` (1,000 to 50,000): one query and one transaction a chunk, each lead's
row written once, about 400 MB of memory a chunk at 20,000 (a smaller chunk uses less and costs
more queries, each about one scan of the call view). Advisors are matched as the facts runs
match them (a name two people share in HR is not one person). Progress is kept in `sync_state`
(`facts` / `dials_load`), naming no lead: the number of leads done in the sorted list, and the
count and a SHA-256 of that list. A rerun resumes, but only over the same leads: if a lead was
added, removed or erased since the load started (a facts run let in between), it refuses with
exit 1 and asks for `--load-dials --restart`, because a resume would skip leads yet mark every
lead loaded. A finished load is repeated only with `--restart`, which first marks the dials not
loaded. The last chunk marks them loaded (`facts` / `dials`), and only then
does the lead page list them. One line a chunk, counts only: rows read, dials written, kept rows
and `kept_not_stored` (talked calls with no call row), lead-days, dials a lead p50/p90/p99/max,
the duration p50 and max, bytes billed, seconds. `--check` prints whether the dials are on, their
limits and whether they are loaded (from when).

#### Which calls are stored

The call source holds one row per dial, and most dials are never answered. Every count the app
shows (stage, "calls to make today", the dial totals on a lead) comes from the lead row's own
summary columns (`n_attempts`, `n_connected`, `last_attempt_at`, `last_connected_at`), not from
call rows, so an unanswered dial needs no row. With `HUB_FACTS_CALLS_KEEP=talked` (the default)
both calls queries (the watermark read in its two forms, and the direct lookup for leads pulled in
from outside the working set) keep a call only when it connected, connected for 3 minutes, or
lasted at least `HUB_FACTS_CALL_KEEP_MIN_MS` (60,000 ms; a guard against a wrong connected flag on
a real conversation; never above `HUB_QUALIFY_MS`, so a call long enough to qualify a lead is
always kept). The rule is in the BigQuery SQL (`KEEP_TALKED` in `sources/bigquery_facts.py`,
judged on the one row chosen per call id), so unanswered dials never leave BigQuery, and the
in-memory source the tests use applies the same rule (`sources.facts.CallKeep`; a test runs the
SQL rule on the same invented rows). `all` keeps every dial, as before.

With `HUB_FACTS_DIALS=on` (the default with `talked`) the two calls queries return every dial
instead, with the same rule as a `kept` column (`KEPT_COLUMN`) judged on the same chosen row; the
rule reads the same columns, so the bytes scanned do not change. The kept rows are the calls,
handled exactly as above (and theirs is the calls watermark). The others are packed one row per
lead into `lead_dial` (time, duration, the advisor who dialled; no call id, no name, no text):
right after the calls, in the same transaction, the run replaces each lead's dials inside the
window it read with the dials it read, and leaves the rest. A dial with a call row is never a
dial too. Only leads the run's query could have returned are rebuilt; a guard makes the run only
add, never remove, when the dials read for the window fall under `HUB_FACTS_DIALS_GUARD_RATIO`
of the stored ones (or are none) with at least `HUB_FACTS_DIALS_GUARD_MIN` stored (a ratio of 0
switches the guard off), and also when the window moved during the read (a run with no calls
watermark that crossed 05:30 IST: `dials_window_moved`). Dials older
than the window stay until a reload (`--load-dials --restart`) even when the source deletes or
moves them. `off`: the SQL is exactly as before, nothing is written to `lead_dial`, and the dials
are marked not loaded, so the page shows the stored calls only.

What that means downstream:

- `call_no` is the call's rank among the lead's **stored** calls by start time.
- The lead page lists "Calls dialled": every stored call and every kept dial, newest first,
  with a footnote setting the list against the CRM's counts, and the Activity tab one entry per
  day dialled (`docs/api.md`, "Every dialled call"). Until the dials are loaded, or with them off,
  it lists "Calls that connected" (the latest 20) and says that calls that did not connect are not
  listed; "Lead facts" shows "Calls dialled" and the connected count from the lead row. The
  Recent calls page and its empty state say the same. "N connected calls since the last
  analysis" counts stored calls after the analysis.
- A transcript of a dial that was not stored waits as `call_not_loaded`, is counted
  (`waiting_for_call`), never becomes a job and closes after 48 hours; a job whose call row was
  removed by hand fails once with `call_not_loaded`, without a retry or a model run.
- The earlier-analysis importer writes items and exchanges that name a call with no row (it
  never needed one) and prints how many; its reconciliation counts persona placements, not calls.
- The facts sync never deletes a call row: switching `all` to `talked` keeps every row already
  stored, and fewer calls from the source is never read as a fault (the shrink guard covers the
  full reads of people, leads and lead ids only; calls are read from a watermark). The backfill
  plans its batches by time, not by counts. The data checks compare the sources with each other,
  never with the stored calls. To remove unanswered dials stored while `all` was set, see
  `docs/runbooks/alerts.md`, "Database size", step 3.

### Data checks

`python -m hub_worker.checks` runs the milestone M1 data checks (design 7.2 V1 to V7, the six
CRM activity checks, the real lead-status list with counts, the owner-name test, and checks of
this worker's own assumptions about the sources). `--list` names them.

```powershell
cd worker
.venv\Scripts\python -m hub_worker.checks all --dry-run        # bytes each check would scan; runs nothing
.venv\Scripts\python -m hub_worker.checks v1 statuses owner_match
.venv\Scripts\python -m hub_worker.checks all --out C:\somewhere\private
```

Each query of a check goes through the same guard as the facts source (read-only, parameters,
dry run first, both byte caps). `--dry-run` only dry-runs every query, prints the bytes per
check and per query, and writes nothing. A real run writes `<folder>/<check>.json` (default
`worker/private/checks/`, untracked) holding aggregates and counts only (no lead ids, no
transcript text, no names of people; pods are numbered, not named) and prints one line per
check. Checks need `sources.json` (with its `checks` section for the CRM checks) and, for V1 to
V7, `HUB_BQ_TRANSCRIPT_TABLE`; a check whose settings are missing is skipped and says so.

### Importing the earlier analysis

`python -m hub_worker.analysis_import` (design 4.4 steps 5 and 6; not the facts backfill above)
loads an earlier, approved whole-lead analysis from local files into the tables the app reads,
in the same shapes the job runner writes. Run its parts in this order:

```powershell
cd worker
# 1. reference content: persona definitions -> app.persona, taxonomy labels -> app.taxonomy_label
.venv\Scripts\python -m hub_worker.analysis_import reference --dry-run --admin-url <administrator url>
.venv\Scripts\python -m hub_worker.analysis_import reference --admin-url <administrator url>
# 2. per-lead results, as hub_worker (HUB_DATABASE_URL)
.venv\Scripts\python -m hub_worker.analysis_import leads --dry-run
.venv\Scripts\python -m hub_worker.analysis_import leads [--limit 50] [--batch-size 200]
# 3. optional, with the worker stopped: pull in the skipped leads the source still has, then load them
.venv\Scripts\python -m hub_worker.analysis_import pull-leads --dry-run   # counts and bytes, runs nothing
.venv\Scripts\python -m hub_worker.analysis_import pull-leads
.venv\Scripts\python -m hub_worker.analysis_import leads
```

- `reference` is a provisioning step: the worker role cannot write those tables, so it takes an
  administrator connection (`--admin-url` or `HUB_ADMIN_DATABASE_URL`). It upserts by key, never
  deletes, and prints added / changed / unchanged.
- `leads` first counts the input's totals (leads, enrolled, each persona's leads, enrolled and
  provisional, the four groups) and compares them with the expected totals; any difference stops
  it before anything is written, naming the measure. It then writes `lead_persona`,
  `lead_insight` (the card with the earlier `situation` paragraph, no story), `lead_item` and
  `objection_exchange`, stamped with the earlier run's model, method and as-of date (no promises),
  in batches of leads, one transaction each; counts again from the database; and on a full run
  writes `persona_stat` for the as-of day. Every text passes the masking leak scan and the live
  length and character rules, or its row is dropped and counted by reason. Only allowlisted
  fields are read from the files.
- A lead must already exist (the facts sync loads it): a missing, removed or erased lead is
  counted and skipped. A lead with results from the live job (a `call_analysis` row, or a card,
  persona or item stamped by another model or method) is never overwritten. Running it again
  writes nothing; after a failed batch, run it again to resume.
- The figures on the persona pages for the as-of day are the approved ones. `persona_stat`
  (`leads`, `enrolled`, `provisional` per persona) is computed from the input placements, which
  have just been reconciled with the approved totals, never from the rows that could be loaded,
  so a skipped lead never lowers a figure. Beside them the row holds `loaded` and
  `provisional_loaded`: how many of those leads are in the lead list now (stored, not removed,
  not erased). The command prints, per persona, approved, loaded and missing; a run on a database
  holding other figures for that day corrects them, and a rerun changes nothing. When fewer are
  loaded than approved, the personas list and the persona's Leads tab say so in one line ("1,200
  leads as approved on 30 Nov; 1,150 of them are in the current lead list."). The nightly
  statistics job never changes the importer's rows. Once it writes its own, the pages show both
  (owner decision, migration `20261207001400_persona_figures`): the live figure is the main
  number, dated ("Live count of every lead, as of 2 December"), and one quiet line under it gives
  the approved one ("Approved analysis, 6 October 2026: 1,200 leads"); the API says which row is
  which (`stats.kind`, `stats.approved`, see docs/api.md `personas()`).
- `pull-leads` loads the skipped leads (`missing_lead`) that the source still lists: the input's
  lead ids that are not in `worker.lead` but are in `worker.india_lead_id`. It names them for ONE
  ordinary facts run (`run_facts_sync(..., pull_ids=...)`), which looks them up directly the way
  it looks up a lead a pending transcript names: the same source, byte caps (per process, as for
  the backfill), filters, shrink guard, one transaction and `sync_run` row, under the
  single-instance lock (exit code 4 when the worker holds it, so stop the worker first). Ids not
  in the India list have left the source and are only counted. `--dry-run` prints how many leads
  it would look up and the bytes of the two lookup queries and of the facts run they ride on, and
  runs nothing that reads data. Pulled leads are then leads outside the working set like any other:
  the scheduled sync never marks them missing while the source lists their id. Run `leads` again to
  load their analysis.
- The input file paths, the stamp and the expected totals are private: `analysis_import.json`
  and `analysis_import_expected.json` in the private directory (shapes in
  `worker/private.example/`, which holds an invented miniature run; format in
  `worker/src/hub_worker/analysis_import/config.py`). It prints counts and codes only.

### The quality gate and the weekly audit

Production reads each call once, at low effort, with one model; the earlier, owner-approved
analysis read whole leads at high effort with a second model and is the baseline (the rows
`analysis_import` stored, stamped with its `method`). Two tools measure the difference (design
7.8). The step-by-step for the owner is `docs/runbooks/quality-gate.md`.

**Before launch: the gate** (`python -m hub_worker.quality`, run by hand over several nights).

```powershell
cd worker
.venv\Scripts\python -m hub_worker.quality sample --run gate1            # arms A, B and the batch run
.venv\Scripts\python -m hub_worker.quality masking-sample --run gate1    # masked calls for a person
.venv\Scripts\python -m hub_worker.quality run --run gate1 --arm A [--limit N] [--max-calls N]
.venv\Scripts\python -m hub_worker.quality run --run gate1 --arm B
.venv\Scripts\python -m hub_worker.quality run --run gate1 --arm batch
.venv\Scripts\python -m hub_worker.quality report --run gate1            # report and hand-check sheets
.venv\Scripts\python -m hub_worker.quality score-sheets --run gate1      # after a person fills the sheets
```

- `sample` picks from the baseline leads that are not removed or erased and have a loaded call:
  arm A, a quota per persona (`--persona-quota`, 20) plus a shared total from the groups that are
  not counted (`--groups`, `--group-total`, 50, taken in turn from each group); arm B, the first
  `--arm-b-quota` (10) of arm A per persona, so always a subset; the batch run, arm A leads with
  two calls or more up to `--batch-calls` (60). Within a stratum the order is a hash of the lead
  id with `--seed` (the run name by default), so the same baseline and seed give the same sample;
  `--gold` puts listed leads first. It prints each stratum's count and where it is short, and the
  model runs each arm needs. Persona and group codes are parameters; none is in this repository.
- `run` reads each lead of the arm call by call, in start order, through the production code path
  (`analysis.pipeline.analyse_batch`: masking and its gate, the prompt with the lead digest, the
  schema and quote checks, the per-call persona rule), arm A and the batch run at
  `HUB_GATE_EFFORT_A` (`low`), arm B at `HUB_GATE_EFFORT_B` (`high`); the batch run sends up to 3
  calls of a lead per model run. The rows the pipeline returns are applied to an in-memory copy
  of the lead (`quality.replay`) instead of the database, so the next call sees what the earlier
  ones would have stored; the lead starts with nothing stored (the baseline's items and paragraph
  never reach the model). **Nothing is written to the database**, not even the pause flag or the
  model health record; a test compares every table before and after. Transcripts come through the
  transcript source (keys from the poller's records, else one `detect` of small columns, kept in
  `keys.json`); the database is only read, as the worker role. A run starts no new lead outside
  `HUB_GATE_WINDOW` (`22:30-07:30` IST; `--any-time` overrides), after `--limit` leads, or past
  about `--max-calls` calls; a usage limit, lock or login problem drops the lead in hand and holds
  the arm until the time in `pause.json` (`HUB_PAUSE_BASE_S` later). A finished lead is never read
  again, so the next night simply runs the same command. Each run logs its tokens to `runs.jsonl`.
- `report` computes every measure code can: arm A persona agreement on counted-persona leads, arm
  B against the baseline (the per-call effect) and A against B (the effort effect) with the leads
  that changed, the quote pass rate, objection recall and precision per call against the stored
  items of that call, the objection outcome label, and batches against single calls (quote pass
  and recall within `HUB_GATE_MARK_BATCH_POINTS`, no quote kept under the wrong call). Each comes
  with its count, its pass mark (`HUB_GATE_MARK_*`, the design's by default), pass or fail, and what
  failing switches off. It also writes the hand-check sheets (promises, promise updates on later
  calls, speaker of quoted lead lines, lead-confirmed summaries, lead stories): CSV files of rows
  picked by hash, with the masked evidence and empty `y`/`n` columns; an existing sheet is never
  overwritten. `score-sheets` reads them back (and the masking sheet) into the report.
- `masking-sample` masks `--calls` (200) calls picked by hash with the production masker and writes
  the masked text only, with the counts per tag, for a person to count names left
  (`names_left`); the pass mark is names left in under 1% of calls.

The run folder is `<HUB_PRIVATE_DIR>/gate/<run>/` (gitignored, local to the machine that runs the
gate): `sample.json`, `baseline.json` (codes only), `keys.json`, `arm_A|arm_B|arm_batch/leads/<lead
id>.json` (one file per lead: outcomes, masked text, items, promises, persona after each call,
tokens), `runs.jsonl`, `pause.json`, `report.md`, `report.json`, `sheets/*.csv`,
`sheets/scores.json`, `masking/`. It holds lead ids and masked call text: keep it on that
machine, never in the repository, a chat or a ticket. What the owner decides from the report:
whether arm A's persona agreement allows launch (and, if not, whether reading call by call or
the low effort is the cause), the persona rule question with the per-call and effort effects, for
each failing measure whether to accept what it switches off, and whether batching may be on.

**After launch: the weekly audit** (housekeeping step `quality_audit`, **off by default**: it
spends model capacity; `HUB_QUALITY_AUDIT=true` switches it on). On the first night of each week
(IST) on which the queue is empty and the model is not paused, it picks `HUB_QUALITY_AUDIT_CALLS`
(40) calls the live job analysed in the last `HUB_QUALITY_AUDIT_LOOKBACK_D` (7) days, by a hash of
the call id with the week, in turn across the leads' personas and groups, and re-reads each at
`HUB_QUALITY_AUDIT_EFFORT` (`high`) through the same code path with the lead as stored; it stops
starting calls at the working hours or after `HUB_QUALITY_AUDIT_MAX_MINUTES`, and a later night
of the same week finishes the sample. A usage limit pauses the queue exactly as the job runner
does. The re-read's rows are compared and thrown away: it never changes a lead and is never
shown. **Stored**, in `private.quality_audit` (the worker may select and insert, never update or
delete): week, call and lead id, stratum, model and effort, outcome, the persona stored and
re-read and whether they agree, objection categories stored / re-read / matched on the call,
promises stored / re-read / matched, quotes checked and passed, tokens. **Not stored**: any text
of the re-read (quote, summary, story, transcript). Rows are kept 90 days (`prune_history`). The
rolling measures over `HUB_QUALITY_AUDIT_WEEKS` (4) weeks go to `sync_state` (`housekeeping` /
`quality_audit`); `/healthz` warns `quality_persona_low` under `HUB_QUALITY_AUDIT_PERSONA_MIN`
(0.85) and `quality_objection_recall_low` under `HUB_QUALITY_AUDIT_RECALL_MIN` (0.80), once
`HUB_QUALITY_AUDIT_MIN_CALLS` (20) calls were re-read in the window, never a 503. The daily quote
pass rate has its own warning (`quote_pass_low`).

### Running the worker tests

```powershell
cd worker
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
$env:PYTHONIOENCODING = "utf-8"
.venv\Scripts\ruff check .
.venv\Scripts\python -m pytest
```

The tests under `worker/tests/db/` use the same Postgres as the database tests
(`HUB_TEST_DATABASE_URL`, else the project-local server from `tools/pgtest`, which needs
`npm ci --prefix tools/pgtest` once). They never call a real model: the model command points at
a missing path, and tests that need one run `worker/tests/fakes/fake_codex.py`. They need no
BigQuery library, no name model and no private files (they use `worker/private.example/`).

### Worker settings

Every setting is an environment variable; an invalid value stops the process at start with the
variable named. `worker/.env.example` lists them with placeholders.

| Variable | Default | What |
|---|---|---|
| `HUB_DATABASE_URL` | required | pooled connection (transaction mode) as `hub_worker` |
| `HUB_DATABASE_SESSION_URL` | `HUB_DATABASE_URL` | direct session-mode connection, only for the single-instance lock |
| `HUB_DB_APPLICATION_NAME` | `hub-worker` | application name shown in the database |
| `HUB_DB_CONNECT_TIMEOUT_S` | 10 | connect timeout |
| `HUB_DB_STATEMENT_TIMEOUT_MS` | 30000 | per-transaction statement timeout |
| `HUB_DB_LOCK_TIMEOUT_MS` | 10000 | per-transaction lock timeout |
| `HUB_DB_IDLE_TX_TIMEOUT_MS` | 300000 | idle-in-transaction timeout |
| `HUB_DB_FACTS_STATEMENT_TIMEOUT_MS` | 300000 | statement timeout of the facts sync's writes |
| `HUB_LOG_SALT` | required | at least 16 characters; key for the hashed ids in log lines |
| `HUB_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `HUB_PRIVATE_DIR` | `worker/private` | folder with the private prompt, taxonomy, rules, status map, masking words, and `sources.json` (the facts source names; without it the facts source is not configured) |
| `HUB_BQ_PROJECT` | required | project that runs (and pays for) the transcript, facts and check queries |
| `HUB_BQ_TRANSCRIPT_TABLE` | required | `project.dataset.table` of the transcripts |
| `HUB_BQ_CREDENTIALS` | host default | path to a service-account key file whose roles only read |
| `HUB_BQ_LOCATION` | `US` | BigQuery location |
| `HUB_BQ_MAX_BYTES_BILLED` | 1000000000 | byte cap of every transcript query (dry-run first) |
| `HUB_BQ_FACTS_MAX_BYTES` | 5000000000 | byte cap of every facts and check query (dry-run first; at most 5 GB) |
| `HUB_BQ_DAY_MAX_BYTES` | 110000000000 | bytes the long-running worker's facts source may use in one calendar day (IST); past it no facts query runs until midnight IST. Sized for hourly runs; production sets 45000000000 for its five. The facts allowance of the day account, which a restart keeps ("The BigQuery day account") |
| `HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES` | 40000000000 | bytes every transcript read of the long-running worker (detect poll, text fetches, nightly sweep, quality audit) may use in one calendar day (IST); past it no transcript read runs until midnight IST. From the code's numbers; production sets its own, to be adjusted once one poll is measured (`--poll-dry-run`) |
| `HUB_BQ_POLL_RESERVE_BYTES` | 500000000 | of the transcript day allowance, the bytes every text fetch (job runner, quality audit) must leave for the detect polls and the nightly sweep; a fetch that would not waits until 00:00 IST (`bq_poll_reserve`, no attempt counted). Must be below `HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES` ("What a text fetch scans") |
| `HUB_BQ_TOTAL_MAX_BYTES` | 20000000000 | bytes one one-shot command (a data checks run, a facts backfill, `pull-leads`, the quality gate's transcript reads) may use in its process; past it no query runs |
| `HUB_FACTS_WORKING_MONTHS` | 6 | working set: leads whose latest cycle started, or that were dialled or sold, in this many months; also the first calls read |
| `HUB_FACTS_ACTIVITY_BACKFILL_D` | 90 | days of CRM activity read when there is no watermark (and by the backfill) |
| `HUB_FACTS_CALLS_KEEP` | `talked` | which calls get a row: `talked` (connected, connected for 3 minutes, or at least `HUB_FACTS_CALL_KEEP_MIN_MS` long; unanswered dials stay in BigQuery) or `all` (every dial). Changing it deletes nothing |
| `HUB_FACTS_DIALS` | `on` | `on`: the calls queries return every dial with a `kept` column and the facts runs keep the dials without a call row in `lead_dial` ("Which calls are stored"); `off`: the calls SQL as before, nothing written there, the page shows the stored calls only. Unset with `HUB_FACTS_CALLS_KEEP=all`: off; `on` with `all` is refused |
| `HUB_FACTS_DIALS_KEEP_DAYS` | 183 | 30 to 730: dials kept this many IST days back (the first load's cutoff, each run's drop, the nightly prune). Raising it needs `--load-dials --restart` |
| `HUB_FACTS_DIALS_MAX_PER_LEAD` | 400 | 50 to 1000: the newest dials kept a lead |
| `HUB_FACTS_DIALS_GUARD_RATIO` / `HUB_FACTS_DIALS_GUARD_MIN` | 0.5 / 200 | a run whose dials read for its window fall under this share of the stored ones, or are none (with at least this many stored), only adds; a ratio of 0 switches the guard off |
| `HUB_FACTS_CALL_KEEP_MIN_MS` | 60000 | with `talked`, a call this long is kept even without a connected flag (0 to 300000, and never above `HUB_QUALIFY_MS`) |
| `HUB_DB_SIZE_LIMIT_MB` | 500 | the hosted plan's database size limit (the free plan's); measured after every facts run; 0 switches the size watch off |
| `HUB_DB_SIZE_WARN_PCT` / `HUB_DB_SIZE_CRIT_PCT` | 70 / 85 | `/healthz` warns (200, `db_size_high` / `db_size_critical`) at or over these shares of the limit |
| `HUB_RETENTION_MODE` | `off` | keep only working leads: a lead is working while its entry date is in this month or the `HUB_RETENTION_MONTHS_BACK` months before it, or it had a call, dial or sale in the last `HUB_RETENTION_QUIET_DAYS` (unknown entry date: working). `off`: nothing changes. `dry_run`: the facts run and the nightly step `retire_leads` only count (`*_dry` counts; the step's counts in the night's run row and in sync_state `housekeeping` / `retention`). The analysed leads that would be removable are the dry run's `candidates_analysed` (with this mode alone they stay, and `refused_analysed` is normally 0; `HUB_RETENTION_ANALYSED_MODE` below removes them after a proof, and a lead removed with its analysis keeps its record until the restore resolves it). The facts counts cover only leads never stored, so they grow once deletes start. The dry run's `bytes` are the row data of the listed tables, without indexes; deleted rows' space is reused, not given back, until the tables are rewritten (`vacuum full`). `on`: the facts run stores no new lead that is not working (a lead named by a pending transcript or `pull-leads`, or one the write would mark enrolled, is always stored), writes India ids only for stored leads and pulls leads only for transcripts of calls in the last `HUB_RETENTION_QUIET_DAYS`. A lead not stored yet gets its whole call history from the direct lookup before it is stored when the nightly step removed it before (its `lead_retired` record, cleared once it is stored), when its last dial or entry date is before that run's calls read, or when it is pulled in; if that lookup fails or the run's cap is used up it is not stored that run and comes back in a later one. Its CRM activity timeline is not reloaded: a lead that comes back shows it from the day it returns. The nightly step `retire_leads` (the last housekeeping step) deletes leads that are quiet and were never analysed, and keeps a lead a user entered something on (a lead chat question, a "Called" tick, a promise mark) until that is pruned; then the India ids with no lead. To stop deletes, set the `app_flag` row `retention_hold` to `true` and leave the mode `on` (it takes effect at the next batch). Switching back to `off` stops the filter, not the comeback: in every mode a lead with a removal record is stored only with its whole call history (at most `HUB_RETENTION_RETURN_RUN_MAX` a run) and its record is then cleared, so after `off` the removed leads still in the source come back through that capped lookup, a few hundred a run. The migration `20261222002900_lead_retention` must be applied before this worker version runs, in any mode: the facts run reads the removal records every run |
| `HUB_RETENTION_MONTHS_BACK` / `HUB_RETENTION_QUIET_DAYS` | 2 / 60 | 2 to 6 entry months before this one; 30 to 180 days of no call, dial or sale |
| `HUB_RETENTION_GRACE_DAYS` | 7 | 0 to 31: a lead is deleted only when the rule also let it go this many days ago (a new month does not drop a whole entry month on the 1st) |
| `HUB_RETENTION_KEEP_ENROLLED` | `on` | `on`: enrolled leads always stay |
| `HUB_RETENTION_NIGHT_MAX` / `HUB_RETENTION_BATCH` / `HUB_RETENTION_MINUTES` | 10000 / 500 / 20 | 0 to 60000 leads deleted a night, oldest entry date first; 100 to 2000 leads a transaction; 1 to 120 minutes for the step (a batch that times out is counted and the next one runs) |
| `HUB_RETENTION_RETURN_RUN_MAX` | 500 | 1 to 5000 leads coming back with their whole call history a facts run: those named by a pending transcript or `pull-leads` first, then the most recently active (removed leads seen with the mode not `on`: by lead id); the rest come back in a later run. A returning lead's first transcript waits for the next fixed facts run (`HUB_FACTS_AT`), not the calls refresh; if its lookup keeps failing until the pending transcript row closes (48 hours), that transcript closes and is not analysed. Transcripts of leads that are not stored close with the unknown-lead reason |
| `HUB_ACCESS_LOG_KEEP_DAYS` | 90 | the nightly prune deletes access-log rows older than this (14 to 365; with the export off they are gone for good) |
| `HUB_CODEX_BIN` | `codex` (`codex.cmd` on Windows) | the model command |
| `HUB_CODEX_BIN_ARGS` | empty | arguments placed before `exec` |
| `HUB_CODEX_VERSION_PIN` | unset | the health check fails when the CLI version does not contain it |
| `HUB_CODEX_ENV_PASS` | empty | extra environment variable names given to the model CLI's process (comma-separated). It otherwise gets only what it needs to start and find its login (`PATH`, `HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `SYSTEMROOT`, `COMSPEC`, `PATHEXT`, `TEMP`, `TMP`, `TMPDIR`, `LANG`, `LC_ALL`, `TZ`, `CODEX_HOME`). Names starting `HUB_`, `PG`, `GOOGLE_`, or that look like a password, secret, credential, salt or connection string are refused at start |
| `HUB_CODEX_TIMEOUT_S` | 300 | one model call is ended after this |
| `HUB_CODEX_MAX_ATTEMPTS` | 2 | tries per model call |
| `HUB_CODEX_BACKOFF_S` | `10,30` | seconds between those tries |
| `HUB_MODEL` | the approved model | model name passed to the CLI |
| `HUB_MODEL_EFFORT` | `low` | `minimal`, `low`, `medium`, `high` or `xhigh` |
| `HUB_MODEL_WEEKLY_MIN_LEFT_PCT` | 0 (off) | the floor under the model subscription's weekly limit (0 to 100): no model call of any kind while this percentage or less of the weekly limit is left, until the weekly window resets; with no valid limit reading no call runs either. Production sets 33 (the owner's floor of 30 plus 3 points for calls in flight). Only this setting changes it: "Resume queue" does not. See "The weekly limit floor" below |
| `HUB_MODEL_LIMIT_CHECK_S` / `HUB_MODEL_LIMIT_CHECK_RUNS` | 300 / 8 | with the floor on, a model call needs a limit reading at most this many seconds and this many model calls (both job slots together) old; otherwise one is taken first |
| `HUB_HEALTH_FRESH_S` | 900 | a real success this recent counts as a passed health check |
| `HUB_PROMPT_VERSION` | `v6.2` | prompt version recorded with each analysis (v6.1: skill gaps carry `ai_assessed` and `confidence`, see docs/api.md "Skill gaps"; v6.2: advisor factors per call and why the lead has not enrolled, see docs/api.md "Why not enrolled") |
| `HUB_BATCH_MAX_CALLS` | 3 | calls of one lead per model run (1 to 3) |
| `HUB_MIN_TRANSCRIPT_CHARS` | 300 | shorter masked text is not analysed (`not_eligible`) |
| `HUB_ANALYSIS_MAX_ATTEMPTS` | 3 | attempts before a job is failed |
| `HUB_ITEM_METHOD` | `v6_call_low_luna` | method label written on items |
| `HUB_MASK_REQUIRE_NER` | `true` | refuse to send text unless the name model ran |
| `HUB_SPACY_MODEL` | `en_core_web_sm` | the name model |
| `HUB_JOB_SLOTS` | 2 | parallel job slots |
| `HUB_JOB_LEASE_S` | 300 | job lease |
| `HUB_JOB_HEARTBEAT_S` | 60 | lease extension interval while the model runs |
| `HUB_PAUSE_BASE_S` / `HUB_PAUSE_MAX_S` | 1800 / 14400 | capacity pause, doubled on each pause in a row |
| `HUB_FETCH_RETRY_S` | 120 | wait when the transcript source cannot be reached (no attempt counted) |
| `HUB_FETCH_AHEAD_CALLS` | 400 | fetch-ahead: calls of further waiting jobs asked for with a batch's text query (0 to 2000; 0 turns fetch-ahead off: only the batch's own bounded query runs) |
| `HUB_FETCH_AHEAD_MAX_CHARS` | 20000000 | characters of fetched-ahead text kept in memory at most (1,000,000 to 200,000,000) |
| `HUB_FETCH_AHEAD_TTL_S` | 10800 | a fetched-ahead text not used within this many seconds is dropped (60 to 86400) |
| `HUB_FACTS_RETRY_S` | `30,120,480` | facts sync retries after transient errors |
| `HUB_POLL_WINDOW_H` / `HUB_SWEEP_DAYS` | 48 / 60 | transcript partitions read by a poll and by the nightly sweep; final seen rows are kept `HUB_SWEEP_DAYS` + 15 days (at least 30) |
| `HUB_SWEEP_RECENT_DAYS` | 3 | the nightly sweep records a row whose call has no row in `call` yet only when its source call time is within this many days (0 to 60; 0: only rows whose call row exists). The 5-minute poll records every row |
| `HUB_CAPTIONS_MODE` | `off` | call transcripts that arrive as meeting captions without a transcript id (`hub_worker.captions`): `off` drops them at detect and only counts them (caption jobs already queued wait a day at a time, no attempt counted); `dry_run` gives them their synthetic id and counts them, records nothing (queued caption jobs wait as with `off`); `on` records, queues and reads them through the caption reader (speaker names replaced by role labels and scrubbed from the speech before anything else sees the text; a call whose advisor and lead cannot be told apart is refused with a `captions_*` code, never guessed). See `docs/runbooks/alerts.md` (captions) |
| `HUB_CAPTIONS_CATCHUP_PER_NIGHT` | 40 | caption rows older than the poll window the nightly sweep records a night, newest first (0 to 1000; 0: the live flow only). Also the most `--requeue` puts back per run |
| `HUB_CAPTIONS_MAX_CHARS` | 150000 | a converted caption text longer than this is refused `captions_too_long` (10,000 to 400,000) |
| `HUB_CAPTIONS_UNREAD_WARN` | 50 | `/healthz` warns `captions_unread` when the last sweep left more caption rows unread than this |
| `HUB_POLL_OVERLAP_MIN` | 30 | watermark overlap of a poll |
| `HUB_PENDING_CLOSE_H` / `HUB_WAITING_CLOSE_D` | 48 / 60 | when unknown-lead and unqualified rows are closed |
| `HUB_QUALIFY_MS` | 300000 | a lead qualifies at its first call longer than this |
| `HUB_FACTS_OVERLAP_D` | 2 | facts sync reads calls and activity from the watermark minus this |
| `HUB_FACTS_BATCH` | 1000 | facts sync write batch |
| `HUB_FACTS_MISSING_RUNS` | 3 | runs a lead may be missing before it is removed (soft delete) |
| `HUB_FACTS_SHRINK_RATIO` / `HUB_FACTS_SHRINK_MIN_ROWS` | 0.8 / 20 | refuse a source that shrank suddenly |
| `HUB_WORK_START` / `HUB_WORK_STOP` | `08:00` / `22:00` | working hours (IST) of the loops |
| `HUB_FACTS_AT` | unset: every full hour of the working hours | IST times `HH:MM` of the facts sync, comma-separated, each inside the working hours, none twice (production: `08:00,11:00,14:00,17:00,20:00`); see "When the facts sync runs" above |
| `HUB_DRAIN_TIMEOUT_S` | 75 | how long a stop waits for in-flight work |
| `HUB_HEARTBEAT_STALE_S` | 120 | `/healthz` fails (503) when a loop is quiet this long; nothing else makes it fail |
| `HUB_HEALTH_FACTS_MAX_AGE_S` | the longest gap between facts times plus one hour (7200 hourly, 14400 in production) | `/healthz` warns (200, `facts_stale`) when no facts run succeeded this long in working hours; a value set must be longer than that gap |
| `HUB_HEALTH_QUEUE_MAX_WAIT_S` | 1800 | `/healthz` warns (200, `queue_waiting`) when a job waited this long while the model is not paused |
| `HUB_HEALTH_QUOTE_PASS_MIN` / `HUB_HEALTH_QUOTE_MIN_CALLS` | 0.97 / 20 | `/healthz` warns (200, `quote_pass_low`) when today's (IST) share of checked quotes that passed the verbatim check is under the first, once at least the second number of calls were read today |
| `HUB_HEALTH_LEAD_OPENS_MAX` | 200 | `/healthz` warns (200, `lead_open_burst`) when any one user opened more leads than this in the last hour |
| `HUB_EXPORT_KEEP_DAYS` | 7 | days of date-stamped copies the nightly export keeps per table (1 to 366) |
| `HUB_BQ_EXPORT_CREDENTIALS` | host default | the nightly export only: a key file whose roles may write the results dataset and nothing else (not the read-only key) |
| `HUB_ARCHIVE_MODE` | `off` | the nightly mirror of finished analysis to the warehouse archive (`archive_mirror`): `off` reads and sends nothing; `dry_run` builds the documents and digests and counts rows and bytes, sends nothing and marks nothing; `on` sends the changed leads and marks them, and needs `HUB_BQ_ARCHIVE_CREDENTIALS` and the `archive` object of `sources.json` (else "not configured"). The migration `20261223003000_analysis_archive` must be applied first. `--check` prints `archive: configured` or `archive: not configured`, never a name. With `off` no other archive setting nor the `archive` object is read at start, so a mistake there cannot stop the worker; `--check` reports it |
| `HUB_ARCHIVE_BATCH` / `HUB_ARCHIVE_NIGHT_MAX` | 200 / 5000 | 100 to 5000 leads a load job; 0 to 20000 leads sent a night (unchanged leads do not count) |
| `HUB_ARCHIVE_SWEEP_DAYS` / `HUB_ARCHIVE_MINUTES` | 7 / 20 | 1 to 31 nights over which the full check visits every analysed lead (1: all every night); 1 to 120 minutes the nightly step may take |
| `HUB_BQ_ARCHIVE_CREDENTIALS` | unset | the key the archive writes with: the read key's own file or a separate key that may only append to the archive dataset. `python -m hub_worker --archive-init` creates the archive's tables and view with it when they are missing and it may |
| `HUB_BQ_DAY_ARCHIVE_MAX_BYTES` / `HUB_BQ_ARCHIVE_QUERY_MAX_BYTES` | 5 GB / 2 GB | the day account's `archive` allowance (100 MB to 50 GB) and the cap of one query (10 MB to 10 GB) for reading the archive back: the proof before an analysed lead is removed and the restore's fetch, both on the read key. Read whenever `sources.json` names the archive, whatever `HUB_ARCHIVE_MODE` says |
| `HUB_RETENTION_ANALYSED_MODE` | `off` | quiet leads that WERE analysed (the last part of `retire_leads`, after the unanalysed ones, same time budget and hold flag): `off` never touches them; `dry_run` counts how many are proven, changed since their archive mark or unproven (running the read-only proof query when the archive is configured, and saying so when it is not) and deletes nothing; `on` removes a lead only when the warehouse row's bytes hash to its mark's digest AND the mark is the lead's current document, both checked again inside `worker.retire_analysed` under the row lock, leaving a removal record its restore needs. `on` is refused at start unless `HUB_RETENTION_MODE=on` and `HUB_ARCHIVE_MODE=on`. Migration `20261224003100_retire_analysed` first |
| `HUB_RETENTION_NIGHT_MAX_ANALYSED` | 1500 | analysed leads removed a night at most (0 to 10000); the first night of `on` should use a small number |
| `HUB_RESTORE_MODE` | `on` | the restore of a lead removed with its analysis that the facts sync stored again (right after the facts run, before the poller's re-check): `on` reads its archive row and puts every analysis row back (never a model run, never a transcript); `hold` reads nothing and its transcripts wait until `HUB_RESTORE_WAIT_HOURS` run out. There is no `off` |
| `HUB_RESTORE_BATCH` / `HUB_RESTORE_DAY_MAX` / `HUB_RESTORE_WAIT_HOURS` | 200 / 1000 / 48 | leads one archive read fetches (1 to 1000); restores an IST day (1 to 20000); hours a pending restore holds the lead's new transcripts before it fails as `wait_expired` (1 to 168). `python -m hub_worker --restore-lead <id>` restores one lead whose restore is pending or failed, while it has no analysis |
| `HUB_HEALTH_HOST` / `HUB_HEALTH_PORT` | `127.0.0.1` / 8080 | where `/healthz` listens (the image sets `0.0.0.0`) |
| `HUB_QUALITY_AUDIT` | `false` | the weekly quality audit step (it spends model capacity) |
| `HUB_QUALITY_AUDIT_CALLS` / `HUB_QUALITY_AUDIT_EFFORT` | 40 / `high` | calls re-read per week, and their effort |
| `HUB_QUALITY_AUDIT_WEEKS` / `HUB_QUALITY_AUDIT_MIN_CALLS` | 4 / 20 | window of the rolling measures; no warning on fewer re-read calls |
| `HUB_QUALITY_AUDIT_PERSONA_MIN` / `HUB_QUALITY_AUDIT_RECALL_MIN` | 0.85 / 0.80 | `/healthz` warns under these |
| `HUB_QUALITY_AUDIT_MAX_MINUTES` / `HUB_QUALITY_AUDIT_LOOKBACK_D` | 120 / 7 | no new call after this budget; calls analysed this many days back are candidates |
| `HUB_GATE_EFFORT_A` / `HUB_GATE_EFFORT_B` | `low` / `high` | the gate's arm A (and batch run) and arm B efforts |
| `HUB_GATE_WINDOW` | `22:30-07:30` | IST window in which a gate run starts new leads |
| `HUB_GATE_MARK_*` | the design's marks | pass marks of the gate report (`quality/settings.py` lists them) |
| `HUB_PROMISE_DEFAULT_WORKDAYS` / `HUB_GOING_QUIET_DAYS` | 2 / 3 | read and checked; the to-do rules currently run in the database functions |

### Lead chat

A person asks a question about one lead they may open, on the lead page; the worker answers from
that lead's own record (migration `20261213002000_lead_chat`, `docs/api.md` "Lead chat"). The
browser writes the question through `api.chat_ask` and polls `api.chat_poll`; the worker's chat
loop claims it (`worker.chat_claim`), masks it, reads the context through `worker.chat_context`
and, optionally, the group figures through `worker.chat_group`, runs the model once, checks the
answer and stores it (`worker.chat_finish`). Isolation lives in the database:

- the worker never receives the lead id or the user id; `worker.chat_context` re-checks, at that
  moment, that the asker may still open the lead (disabled, left HR, lead reassigned or removed,
  role taken out of `chat_roles`: the request is refused, nothing is built) and reads that one
  lead's rows only;
- other leads appear only in `worker.chat_group`, as counts of leads over a group of at least 30
  enrolled peers, each figure resting on at least 10 leads, never an id, a date or a quote; and,
  while the flag `chat_peer_replies` is true (the default), as at most six advisor reply summaries
  of such peers for objection themes this lead raised itself;
- a thread (person, lead) is readable by the person who asked only; the access log records
  `chat_ask`, `chat_answer`, `chat_read` and `chat_clear` (who, which lead, when; never text);
- questions are masked before they are stored (structured personal data in SQL,
  `private.chat_mask_basic`; names by the worker's masker before the model); a question that ends
  before the worker masked it is replaced by `[withheld]`. The SQL port and the worker's patterns
  are tested against the same vectors (`worker/tests/fixtures/mask_vectors.json`).

Caps (every run that may have called the model counts, including a lost one that had reached
`asking`; asks are serialised so the caps cannot be overshot): one open question a person, 10
asks an hour, the daily caps the worker publishes (by default
100 answers a day for everyone and 20 a person, at most 20 waiting; the database never lets the
status row widen them past 2,000, 100 and 100). Conversations are kept 30 days unless the person
clears them (`HUB_CHAT_KEEP_DAYS`, 3 to 90), at most 100 turns per person and lead. Kill switches:
`update private.app_flag set value = '[]' where name = 'chat_roles';` (at once, no deploy) and
`HUB_CHAT=off`. Chat stops at the same weekly floor as the analysis; there is no separate
allowance.

Settings (the worker's environment; `HUB_CHAT=off` by default):

| Variable | Default | Range | What |
|---|---|---|---|
| `HUB_CHAT` | `off` | on, off | the chat loop; off publishes `{"on": false}` and the panel stays hidden |
| `HUB_CHAT_SLOTS` | 1 | 1 to 2 | parallel chat runs; with `HUB_JOB_SLOTS` at most 5 |
| `HUB_CHAT_EVERY_S` | 2 | 1 to 30 | the loop's interval when idle |
| `HUB_CHAT_TIMEOUT_S` | 120 | 30 to 240 | one model run |
| `HUB_CHAT_MAX_ATTEMPTS` | 1 | 1 to 2 | CLI attempts (not re-asks) |
| `HUB_CHAT_LEASE_S` | 180 | 60 to 600 | must exceed the timeout plus 20 s |
| `HUB_CHAT_HEARTBEAT_S` | 30 | 5 to 60 | lease extension and loop beat |
| `HUB_CHAT_QUEUE_MAX_S` | 180 | 30 to 900 | a queued question expires after this |
| `HUB_CHAT_LAST_CLAIM_MIN` | 3 | 1 to 30 | no claim this many minutes before `HUB_WORK_STOP` |
| `HUB_CHAT_DAY_MAX` | 100 | 0 to 2000 | answers an IST day, everyone |
| `HUB_CHAT_USER_DAY_MAX` | 20 | 0 to 100 | answers a person an IST day |
| `HUB_CHAT_QUEUE_MAX` | 20 | 1 to 100 | questions waiting at once |
| `HUB_CHAT_CONTEXT_MAX_CHARS` | 24000 | 8000 to 40000 | the rendered context |
| `HUB_CHAT_TURNS` | 3 | 0 to 6 | earlier turns of the same thread replayed |
| `HUB_CHAT_KEEP_DAYS` | 30 | 3 to 90 | how long turns are kept |
| `HUB_CHAT_COHORT_MIN` | 30 | 20 to 500 | enrolled peers needed for a group block |
| `HUB_CHAT_CELL_MIN` | 10 | 5 to 100 | leads needed for one group figure |
| `HUB_CHAT_GROUP_TIMEOUT_S` | 8 | 1 to 15 | the group query (cached per lead per IST day, so only the day's first question about a lead pays it); on a timeout the answer goes ahead without it |
| `HUB_CHAT_TOOL_ITEMS` | `refuse` | refuse, count | a model run that used a tool: refused, or stored and counted |

The worker's own code is the reference for these settings (`worker/.env.example`); this table
follows the agreed contract.

### Call transcripts for the chat

Answers may also read the lead's masked call transcripts (migration
`20261214002100_chat_transcripts`, `docs/api.md` "Call transcripts for the chat"). The database
keeps one compact masked copy of each call (one line per speaker turn), at most once per call, in
a store with its own size cap, filled two ways: the call analysis hands over the masked text of
the calls it has just read (`worker.chat_tx_handoff_want`, then `worker.chat_tx_handoff_put`;
recent calls, and every new call of a lead someone asked about), and the first question about a
lead whose calls are not stored fetches them, in one query, from the transcript source
(`worker.chat_tx_plan`, `chat_tx_put`, `chat_tx_fill_done`; at most once a lead per IST day,
whatever the outcome, under chat's own daily allowance `HUB_BQ_CHAT_DAY_MAX_BYTES`, never the
analysis' or the polls'). Each answer then reads only the relevant passages of that lead
(`worker.chat_transcript`: full-text search inside the lead, the calls the question names, the
end of the newest call for "what next"), or the whole stored story when it is short. A follow-up
never fetches or masks again.

- Masked text only: the worker masks each transcript with the analysis' masker (and the grouped
  phone-number rule) and scans the stored form; the database refuses a body its own patterns
  would change. The store's API takes sealed masked values only.
- Isolation in the database: every read and write is keyed by the request (fenced, the asker's
  access re-checked at that moment) or, for the hand-off, by the call's own lead; each call must
  belong to that lead with that transcript id; nothing searches across leads. No browser function
  returns transcript text; the store has no grant to any role and is not exported.
- Bounded: the store counts its size in SQL and evicts whole leads (those nobody asked about first)
  to stay under the flag's `cap_mb`; nothing is written while the database is at or above
  `db_stop_mb`; per lead at most `lead_max_kb`; each person may start `user_fills_day` fetches a
  day. A fetch query that times out is still counted against chat's allowance (its dry-run bytes),
  since the source may finish and bill it. Retention (nightly, `worker.prune_chat_tx`, which runs
  whether `HUB_CHAT`, `HUB_CHAT_TX` and the flag are on or off): leads nobody asked about after
  `unasked_days`, asked leads `keep_days` after the last question. Everything cascades with the lead
  and the call.
- The group figures' cache (per lead per IST day) holds other leads' reply summaries: it is cleared
  whole whenever any lead is erased, marked removed or deleted, and is pruned nightly with chat off too.
- Switches: the worker's `HUB_CHAT_TX` and the database flag `chat_transcripts` (`use`,
  `handoff`, `fill`, all off at deploy; the numbers clamped by the database), read per request,
  no deploy. Needs the private prompt `chat_prompt_v2.txt` (invented example in
  `worker/private.example/`): missing or malformed, chat goes on with prompt v1 and no
  transcripts, `/healthz` warns `chat_prompt_invalid`, and `--check` fails. Rollout and rollback:
  `docs/runbooks/production-migration.md`, "Chat transcripts".

Settings (the worker's environment; `HUB_CHAT_TX=off` by default; the BigQuery byte limits'
values are in `worker/.env.example`):

| Variable | Default | Range | What |
|---|---|---|---|
| `HUB_CHAT_TX` | `off` | on, off | transcripts for chat (needs `HUB_CHAT=on` and prompt v2); off: no plan, no hand-off, no fetch |
| `HUB_CHAT_TX_WHOLE_MAX_CHARS` | 12000 | 0 to 40000 | the lead's whole stored story is sent, in date order, when it is at most this long (0: never) |
| `HUB_CHAT_TX_MAX_CHARS` | 10000 | 2000 to 24000 | passage budget of one prompt otherwise |
| `HUB_CHAT_TX_RECORD_GIVE` | 3000 | 0 to 8000 | record characters given up when passages are sent |
| `HUB_CHAT_TX_PER_CALL` | 3 | 1 to 8 | passages per call unless the question names the call |
| `HUB_CHAT_TX_PASSAGE_CHARS` | 1200 | 600 to 2400 | target passage size when a call is stored |
| `HUB_CHAT_TX_SEARCH_MAX_CHARS` | 60000 | 10000 to 200000 | passage text one read returns |
| `HUB_CHAT_TX_FILL_MAX_CALLS` | 40 | 1 to 100 | calls one fetch takes (newest first) |
| `HUB_CHAT_TX_FILL_MAX_CHARS` | 400000 | 50000 to 2000000 | raw characters one fetch masks |
| `HUB_CHAT_TX_FETCH_TIMEOUT_S` | 60 | 10 to 120 | one source query of a fetch |
| `HUB_CHAT_TX_FILL_TIMEOUT_S` | 120 | 20 to 280 | the whole fetch (dry runs, query, masking, stores); past it the fetch ends as `source` and the answer goes ahead with what is stored |
| `HUB_CHAT_TX_QUERY_MAX_BYTES` | see `.env.example` | | one fetch query's dry run (and per-query cap) |
| `HUB_CHAT_TX_WAIT_S` | 90 | 0 to 150 | how long a question waits for another question's fetch of the same lead |
| `HUB_BQ_CHAT_DAY_MAX_BYTES` | see `.env.example` | 0 and up | chat's own source allowance per IST day (0: no fetches) |

Database flag `chat_transcripts` (operator-editable in the SQL editor; clamped):

| Key | Default | Clamp | What |
|---|---|---|---|
| `use` | false | | answers read stored passages |
| `handoff` | false | | the analysis hands masked transcripts to the store |
| `fill` | false | | a question may fetch missing calls from the source |
| `cap_mb` | 12 | 0 to 2000 | the store's counted size; 0 stores nothing |
| `db_stop_mb` | 455 | 300 to 100000 | no store write while the database is at or above this |
| `recent_days` | 10 | 0 to 30 | the hand-off keeps calls this recent for any lead |
| `unasked_days` | 10 | 1 to 30 | retention of leads nobody asked about |
| `keep_days` | 30 | 7 to 90 | retention after the last question |
| `lead_max_kb` | 300 | 50 to 1000 | per-lead counted size |
| `user_fills_day` | 10 | 0 to 50 | fetches one person may start per IST day |

### Operator steps

The deploy kit does the setup: follow `docs/runbooks/first-deployment.md`. Its database part
runs `tools/deploy/provision.py`, which among other things sets the worker role's password; the
worker's two connection strings (pooled and session) go into its Fly secrets. The image sets
`HUB_HEALTH_HOST=0.0.0.0` so Fly's health check reaches `/healthz` on the private network, and
the monitor (a Cloudflare Worker, called by the database's scheduler) starts the machine for the
working day and again at night, when it runs the nightly `--housekeeping` and stops. The data
checks and the facts backfill run once, before the first scheduled run, as that runbook's worker
part says.

## Synthetic seed (dev environment)

```powershell
.venv\Scripts\python db/seed/seed.py --database-url <url> --leads 2000 [--domain example.test] [--set-domain]
```

Writes invented people (12 managers, 60 advisors, 3 leadership accounts on the allowlist,
1 admin), about 2,000 leads with lead ids starting `SYN-`, calls, analyses, items, promises,
activity and objection exchanges, and a few finished lead-chat turns on the first five advisors'
leads (asked by their dev-stack accounts) with a week of the chat ledger. Every name says
"Synthetic" and every quote is an invented sentence. It refuses to run on a database that holds any lead not starting with `SYN-`, and
a re-run replaces the previous synthetic rows. Run it with the migration role (a member of
`hub_api`).

## Load test

The read functions timed at volume, on the project-local Postgres. Results, what they mean and
what they do not: [docs/loadtest.md](docs/loadtest.md).

```powershell
# a database of invented data (default about 80,000 leads; --scale 2 for twice that)
.venv\Scripts\python tools/loadtest/loadgen.py --name hub_load [--scale 1] [--seed 1]
# time every screen's calls for five kinds of user; --http also times a subset through PostgREST
.venv\Scripts\python tools/loadtest/loadbench.py --name hub_load --out .loadtest/run.json [--http]
.venv\Scripts\python tools/loadtest/loadsize.py --name hub_load      # size of each table
.venv\Scripts\python tools/loadtest/loadgen.py --name hub_load --drop
```

The generator refuses to start with less than 2.5 GB free (`--min-free-gb`); a full-volume
database takes about 0.5 GB, twice the volume about 0.9 GB, plus write-ahead log while it loads.
Every parameter is a command-line flag (`--help`); pass a real shape on the command line, never
in a file. The unit tests for the generator's rules run in the `db` job
(`db/tests/test_loadtest_generator.py`); the big run is a manual command.

## Database size

Production starts on the hosted free plan: a **500 MB** database limit, past which the project
turns read-only. Every read of the app writes an access-log row and a rate counter, so read-only
means the app stops. What takes the space, with the bytes a row (indexes included) the load test
measured on invented data, and an invented example volume:

| What | Bytes a row, about | Example: 100,000 rows | Grows each month by |
|---|---|---|---|
| Lead rows (`lead`, the working set) | 600 | 60 MB | the new leads of the month |
| Lead ids (`india_lead_id`, every lead id ever seen, never deleted) | 100 (estimate) | 10 MB | the new lead ids |
| Calls (`call`; with `talked`, only calls that connected) | 290 | 29 MB | the month's conversations (every dial with `all`, many times more) |
| Analysed leads (`lead_insight` about 6,500, plus items about 350 and exchanges about 570 each, and the per-call analyses) | 6,500 and more | 650 MB and more | the leads analysed that month |
| Access log (`access_log`) | 210 | 21 MB | every read, until `HUB_ACCESS_LOG_KEEP_DAYS` holds it flat |
| Activity events (`activity_event`) | 220 | 22 MB | status and owner changes, and any CRM activity source |
| Dials without a call row (`lead_dial`, one packed row a lead) | about 180 a lead plus 18 a dial (estimate; `loadsize.py` measures it) | about 35 MB at 9 dials a lead | flat once `HUB_FACTS_DIALS_KEEP_DAYS` holds it |
| Rate counters, run log, transcript bookkeeping (`transcript_seen`, about 490 a row), statistics | small | small | `transcript_seen` holds the rows of the last `HUB_SWEEP_DAYS` + 15 days plus open rows; the nightly `worker.prune_seen` deletes the rest |

Analysed leads take far more space a lead than anything else, and the access log is the one
table that grows with use rather than with data. The worker measures the size after every facts
run and warns at 70% and 85% of `HUB_DB_SIZE_LIMIT_MB` (`db_size_high`, `db_size_critical` on
`/healthz`, alert lines from the cron, the "Database size" card on the Ops page). The levers, in
order: keep the access log for fewer days (`HUB_ACCESS_LOG_KEEP_DAYS`), narrow the working set
(`HUB_FACTS_WORKING_MONTHS`, slows growth only), remove unanswered dials if
`HUB_FACTS_CALLS_KEEP=all` was ever used, keep the dials for fewer days
(`HUB_FACTS_DIALS_KEEP_DAYS`: the nightly prune trims them) or fewer a lead (`HUB_FACTS_DIALS_MAX_PER_LEAD`), or switch them off (`HUB_FACTS_DIALS=off`
and empty `lead_dial`), move to a paid plan. The seen-transcript record needs no
lever: the nightly sweep records only rows that can matter and `worker.prune_seen` deletes the
rest every night (if it grows anyway: `docs/runbooks/alerts.md`, "Database size"). Commands, and why a delete only
shrinks the measured size after `vacuum full`: `docs/runbooks/alerts.md`, "Database size".

## Database design in brief

- Schema `private`: every table about a lead, people, logs, counters and flags. Not exposed
  by the API; no grants to `anon`, `authenticated` or `service_role`; RLS on with no policies.
  Owned by `hub_api` (NOLOGIN, not a superuser).
- Schema `api`: the functions below. Each is `security definer`, owned by `hub_api`,
  `set search_path = ''` with every name schema-qualified, executable by `authenticated`
  only. The first statement is `v := private.current_access()`, which re-reads role and
  active state from the tables on every call (token claims are display only); the second is
  the rate limit; lead scope goes through `private.in_scope`. No dynamic SQL.
- Schema `app`: reference tables with no lead-level text, readable through RLS by signed-in
  users who currently have a role.

The full contract for the web app (every function, its result shape and errors, including
the functions added for the app screens) is in `docs/api.md`. The table below lists the first set.

| Function (RPC arguments) | Who | Logged | Limit / hour |
|---|---|---|---|
| `list_leads(p_filters jsonb, p_sort text, p_cursor text, p_size int)` | any role | yes | 600 |
| `search_leads(p_q text, p_cursor text)` | any role | yes | 300 |
| `home_counts()` | any role | no | 600 |
| `open_lead(p_lead_id text)` | any role, lead in scope | yes | 300 (shared "open") |
| `lead_activity(p_lead_id text, p_cursor text)` | any role, lead in scope | yes | shared "open" |
| `recent_calls(p_cursor text)` | any role | no | 600 |
| `call_card(p_call_id text)` | any role, call's lead in scope | yes | shared "open" |
| `mark_promise(p_lead_id text, p_promise_key text, p_mark text)` | lead's owner or the owner's manager | yes | 300 |
| `data_freshness()` | any role | no | 600 |
| `admin_list_leadership()`, `admin_add_leadership(p_email, p_note)`, `admin_remove_leadership(p_email)` | admin, leadership | yes | 300 (shared "admin") |
| `admin_set_user_disabled(p_email, p_disabled)`, `admin_unmatched_owners()`, `admin_add_owner_alias(p_alias, p_person_id)`, `admin_set_work_day(p_day, p_is_working, p_note)` | admin | yes | shared "admin" |

`list_leads` filter keys: `buckets`, `statuses`, `stages`, `todo` (`today` or `promise`),
`personas`, `enrolled`, `prior_customer`, `pa` (person id), `pod`. Any other key raises.
Sorts: `priority` (default), `last_call`, `entry_date`, `lead_id`; each has its own opaque
keyset cursor. Page size is 1 to 100 (default 50).

Errors (message, SQLSTATE): `not_authorised` 42501, `rate_limited` PT429, `not_found` P0002
(also for leads outside scope, so existence is not revealed), `invalid_filter`,
`invalid_sort`, `invalid_cursor`, `invalid_argument` 22023, `invalid_state` and
`maintenance` 55000.

"Today", promise due dates (stated, else 2 working days after the call) and the to-do state
are computed at read time in IST from `private.work_calendar` (prefilled Monday to Friday
for 2024 to 2030).

### Setting up a Supabase project

Done with the tools in `tools/deploy/`, in the order of `docs/runbooks/first-deployment.md`
(Part 2): `migrate.py` applies the migrations, `provision.py` sets the allowed sign-in domain
(every sign-in is refused while it is null), the admin emails, optionally `require_hd_claim`,
and the worker role's password, `auth_config.py set` sets the exposed schemas (`api` and `app`
only, extra search path `extensions`), the two sign-in hooks and the providers as in
`config.toml`, and `verify.py` runs the closed-door checks (including that `anon` and
`authenticated` reach nothing of pg_cron, pg_net or the Vault, apart from pg_net's platform
defaults, which it accepts only while the API refuses schema `net` in the same run). Later
(Part 6), `monitor_schedule.py set` schedules the monitor's calls in the database (pg_cron and
pg_net, the URL and token in the Vault, both extensions closed to the API roles as far as the
migration role can revoke; see docs/runbooks/alerts.md, "The monitor's schedule"). The worker
connects as its own role `hub_worker`; it is not a member of `hub_api` and reaches only the views
in schema `worker`.

A lead the facts sync has removed (`removed_at` set, after it was missing from 3 runs and a
direct lookup confirmed it gone) is out of scope for every role, leadership and admin
included, so no api function returns it. Its rows are kept (nothing is hard-deleted).

## Deploying and operating

Nothing is deployed by a push: four workflows are started by hand and each waits for an
approval on its GitHub environment (`deploy-db`, `deploy-web`, `deploy-worker`, `deploy-cron`).
The steps, the accounts to create and the order are in `docs/runbooks/` (start with its
`README.md`); the database tools are in `tools/deploy/` (inputs from an env file named on the
command line, copied from `tools/deploy/env.example`; they never print a secret).

- **Worker image** (`deploy/worker/`): the worker with its BigQuery and name-detection extras
  and the small English name model, and the model CLI at a pinned version. The worker runs as
  user `hub`; the CLI runs as user `codexrun` behind a small gate on a unix socket that runs
  only the CLI's version command and the one fixed analysis command, with a clean environment
  and a fresh folder per run, so the CLI cannot read the worker's settings, keys or private
  content (`deploy/worker/hub_model_gate.py` explains it). The private content and the CLI's
  login live on the Fly volume, never in the image. `selftest.sh` checks all of this in CI and
  on the machine.
- **Fly** (`deploy/fly/fly.toml`): one machine in Mumbai, a volume, a `/healthz` check on the
  private network only, restart on failure, 90 s to stop.
- **Cloudflare**: the web app on Pages with a strict Content-Security-Policy (`web/public/_headers`,
  the Supabase origin filled in at build time; `npm run e2e:csp` runs the end-to-end tests
  against a production-style build under that policy), and the monitor Worker
  (`deploy/cloudflare/cron/`) that starts the worker at 07:55 and 22:55 IST and checks it hourly.
  It has no Cloudflare cron trigger (the account has none to spare): the hosted database's
  scheduler (pg_cron, `25,35 2-17 * * *` UTC, set by `tools/deploy/monitor_schedule.py`) calls
  its `POST /run` with a bearer token kept in the database's Vault and in the Worker secret
  `RUN_TOKEN`; the Worker picks the task from its own clock. Known weakness, accepted: when the
  database is down or paused nothing calls the monitor, so the worker is not started or checked
  and **no alert is sent** (`docs/runbooks/alerts.md`, "The monitor's schedule"). Putting the
  `crons` line back into `wrangler.toml` makes a Cloudflare cron trigger fire it instead; both at
  once only cause harmless duplicate runs.

## What is built and what is not

Built: all tables of design section 5.1 with keys, check constraints and indexes; roles,
schemas, grants, default privileges and RLS of 5.2; `current_access`, `in_scope`, rate
limits, the access log; the IST date and working-day rules of 5.6; the two sign-in hooks
and role resolution of section 6; the api functions listed above; the worker role and its
views; the worker (facts sync, transcript poller, job queue, analysis pipeline, job runner,
scheduler, health endpoint, housekeeping with the nightly statistics, the access check and the
retention prune with its access-log days setting, the quote-pass, lead-open and access-check
warnings, the database-size watch, and storing only the calls that connected); lead chat's database
side (the question queue, `api.chat_open`, `chat_ask`, `chat_poll`, `chat_clear`, the worker's chat
functions) and the web data layer (`web/src/api/chat.ts`; the panel itself is not built yet); the quality tooling
(the pre-launch gate's sample, shadow run, report, hand-check sheets and masking sample, and the
weekly audit step, off by default); the tests, the seed, CI.

Must happen before production:

- The model CLI as a separate OS user: built in the worker image (`deploy/worker/`, the model
  gate) and checked by the image's selftest, which first runs in CI (`worker-image` job). Still
  to confirm on the Fly machine itself after the first deployment: the selftest there, and that
  the CLI's read-only sandbox works on Fly's kernel (a first real analysis run).
- The CLI's version is pinned (`deploy/worker/codex/`, `CODEX_VERSION`; the health check fails
  on another version), and the selftest checks that the pinned version still lists every flag
  `model_runner.py` uses. Still to do: read the pinned version's documentation for what
  `-s read-only` and the approval defaults allow in `exec` mode, and run the quality sample on it.
- The data-age alerts come from the worker's `/healthz` warnings, read by the cron from Fly's
  check output; confirm after the first deployment that Fly's output carries the `/healthz` body
  (`docs/runbooks/alerts.md`, "Data age"). If it does not, the cron alerts on the machine and a
  failing health check only.

Not built yet:

- The real facts source and the importer for the earlier analysis are built but have not been
  run against the hosted database; the transcript source has not been run against the real
  table. No CRM activity source is configured yet.
- The nightly export of the app-owned tables to BigQuery is built and tested against a fake
  client but has **never run**: it needs a key that may write the results dataset, which no
  account of this project has, and destinations in `sources.json`.
- `approach_stat` has nothing to count until the approach list is approved and the analysis
  writes approach codes; the design's "holds in the next quarter" check is left to a person.
  The "what moved" figures do not show the method split yet (persona pages do).
- `card_feedback` and the other Phase 2 tables.
- The quality gate has never run against a real model or real transcripts: only against the
  stub runner and invented calls. Running it (`docs/runbooks/quality-gate.md`) is the owner's
  step before launch. The weekly audit has never run for real either; it is off by default.
- The load test tool exists (`tools/loadtest`, "Load test" above) and has run at 5% of its
  default volume only; the full-volume and double-volume runs are outstanding
  (docs/loadtest.md).
