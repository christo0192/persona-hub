# Alerts: where each comes from and what to do

## From the monitor (Cloudflare Worker `persona-hub-cron`, to the alert webhook)

The monitor runs at 07:55 IST (start the worker), hourly at :05 from 08:05 to 21:05 IST (check),
and at 22:55 IST (start the nightly housekeeping). It has no Cloudflare cron trigger: the hosted
database's scheduler calls it at `25,35 2-17 * * *` UTC ("The monitor's schedule" below), which
also fires at :25 and :35 of other hours; those calls do nothing and send nothing (its logs say
"no task at this time"). It sends one message per run, only when something is wrong, starting
"Persona Hub worker (<task>, <time>)"; the time is the task's scheduled minute, even when the
call arrived a little late.

| Message | Means | Do |
|---|---|---|
| the worker was stopped during working hours; it has been started | The machine was not running at a :05 check (crashed past its restart limit, or stopped by hand). The cron started it. | `fly logs --app <FLY_APP>`: find why it stopped (a line starting `hub-worker: refusing to start` names the setting or file). If it stops again, fix that cause. |
| health check "healthz" is critical | The worker runs but a loop has not reported for 2 minutes, or it is held (no private content, or `/data/HOLD`). The in-image watchdog restarts the worker after 5 minutes of failures. | If it repeats: `fly logs`; check the volume has the private files; remove `/data/HOLD` if left over. |
| the worker's machine is <state> | The machine is starting, stopping or being replaced at check time. | Usually nothing; look again in an hour. |
| the worker is still running at 22:55 | The service did not stop at 22:00 (a stuck drain), so the housekeeping did not start. | `fly logs`; restart the machine (it will run the housekeeping and stop). |
| the app has N machines / no machine | Someone scaled the app. Exactly one machine may run (a single-instance lock also guards this). | `fly scale count 1 --app <FLY_APP>`, or redeploy. |
| cannot manage the worker: the Fly API answered 401 | The cron's Fly token expired or was revoked. | [rotate-secrets.md](rotate-secrets.md), "Fly tokens", step 2. |
| cannot manage the worker: ... (other) | Fly's API was unreachable. | Check status.flyio.net; nothing to do if it recovers by the next hour. |

### Until the webhook is set: log-only mode

The alert webhook is set up later. Until then the Worker runs with `ALERTS = "log"`
(`deploy/cloudflare/cron/wrangler.toml`): every task runs as usual, and each alert that would
have been posted is written as one JSON line to the Worker's log instead (`"alert":"log-only"`,
with the same text as the message). **Until the webhook is set, nobody is notified of anything.**
Look meanwhile, at least once each working day, at:

- the app's Ops page: the last sync runs, failed and delayed jobs, the model's health and pause,
  the "Database size" card;
- the Worker's logs (Cloudflare dashboard, the Worker, Logs): lines with `"alert":"log-only"`
  are the alerts; every run's line carries `"alerts":"log-only"`;
- `monitor_schedule.py ... show` (below): that the database is calling the Worker at all.

To switch alerts on, two steps: (1) from `deploy/cloudflare/cron`,
`npx wrangler secret put ALERT_WEBHOOK_URL` and paste the webhook URL; (2) change
`ALERTS = "log"` to `ALERTS = "webhook"` in `wrangler.toml` and deploy (deploy-cron, or
`npm run deploy`). A webhook that is set is used even while the variable says `"log"` (so the
secret alone already brings the messages), but only `"webhook"` makes a run without a webhook
fail again, so a lost secret cannot go unnoticed. Any other value of `ALERTS` makes every task
fail on purpose (a misconfiguration).

No message at all while you expect one? Nothing may have called the Worker (the database's
schedule, next section), or the Worker itself may be failing: Cloudflare dashboard, the Worker,
Logs (a run without `ALERT_WEBHOOK_URL` fails on purpose, and the database's call then gets 500).

### The monitor's schedule (in the database)

**How it works.** The hosted database's scheduler (the extension pg_cron) runs the job
`persona-hub-monitor` at `25,35 2-17 * * *` UTC. The job reads the Worker's address and a token
from the database's Vault and calls `POST /run` with `Authorization: Bearer <token>` through the
extension pg_net (empty body, 20 second timeout). The Worker refuses anything else (404, 405,
401; every request while its secret `RUN_TOKEN` is not set) and picks the task from its own
clock: a call up to 5 minutes after a task's minute (or at most 10 seconds before it) runs that
task; at any other time it does nothing and answers "no task at this time". It answers 200 with
`{"task", "started", "problems"}` (the alert itself still goes to the webhook), or 500 when the
task fails. A second call for the same minute is as safe as a repeated run: a start finds the
machine already starting, a check repeats. A second job, `persona-hub-monitor-log-cleanup`,
deletes the scheduler's run log after 14 days (the database's 500 MB limit). Set up and checked
with `tools/deploy/monitor_schedule.py` (`set`, `show`, `remove`; first-deployment.md, Part 6).

**The weakness to know (accepted).** The alerts come from the monitor (and, until the webhook is
set, only reach its log: see above), and only the database calls the monitor. **When the database is down, paused or read-only, nothing calls it: the worker
is not started in the morning or for the night's housekeeping, nobody checks it, and NO alert is
sent.** Silence then does not mean all is well. Signs: the Ops page shows no syncs since the
night (or the app does not load at all); in the morning the worker's machine is still stopped
(`fly status --app <FLY_APP>`); the Worker's logs (Cloudflare dashboard, the Worker, Logs) show no
request at :25 and :35. What to look at:

1. The Supabase dashboard: is the project up, paused, or over its limits (read-only)? Restore it
   first ("Database size" below for read-only).
2. `.venv\Scripts\python tools/deploy/monitor_schedule.py --env-file .env.deploy show`: the jobs
   must be `active`; its last line says whether the last scheduled moment was called and answered
   200 (`NOT called`: the job did not run; `answered 401`: the tokens differ, rotate as below;
   `answered 500`: the Worker's task failed, see its logs; `TIMED OUT`: the Worker took over 20
   seconds, usually the Fly API; it still finishes the run).
3. Meanwhile, start the worker by hand in working hours: `fly machine start --app <FLY_APP>`
   (and once at night for the housekeeping, after 22:00 IST).

**Rotate the token** (every 90 days, or at once if it may have leaked): rotate-secrets.md,
"Monitor run token". In short: `monitor_schedule.py ... set --rotate-token`, then put the new
value in the Worker's `RUN_TOKEN`; in between, calls get 401 and do nothing.

**Pause the schedule** (for example during maintenance; while paused nothing starts or checks
the worker and no alert comes). In the Supabase SQL editor:

```sql
select cron.alter_job(job_id := jobid, active := false) from cron.job where jobname = 'persona-hub-monitor';
```

Resume with `active := true`. `monitor_schedule.py ... set` leaves a paused job paused (it says
so), and `show` prints `PAUSED`. To take the schedule away completely: `monitor_schedule.py ...
remove` (unschedules both jobs and deletes the two Vault entries; the extensions stay); `set`
puts it back.

**pg_net's platform defaults (recorded and accepted by the owner, 2026-12-07).** On the hosted
database every object in the HTTP client's schema `net` belongs to the platform's own
administrative role, and that role gave every grant on them: usage on the schema to `PUBLIC`,
`anon` and `authenticated`; execute on every function, and all rights on the tables
`net.http_request_queue` and `net._http_response` and on the sequence, to `PUBLIC`. This is how
the platform installs the extension. Only the role that gave a grant (or a superuser) can take it
back, and the migration role is neither, so its revokes succeed and change nothing. `set` still
tries them, then prints one line with the count (`pg_net platform defaults: N object(s) of schema
net stay reachable by anon and authenticated ...`) and ends with exit code 0 when nothing else is
open; `show` prints the same count on its `API roles:` line. The scheduler's schema `cron` and the
Vault's schema `vault` also hold grants to `PUBLIC` on some objects, but `anon` and
`authenticated` have no usage on those schemas, and PostgreSQL lets no role use an object in a
schema it has no usage on; so the tools do not count them.

What protects them: the API exposes only the schemas `api` and `app`. With the public key, a table
read or an `rpc` call in schema `net`, `cron`, `vault` or `extensions` is refused (HTTP 406,
PGRST106), and so is the GraphQL endpoint. `verify.py` checks this on every deploy: one line per
schema, and one line for an `rpc` call into `net` (to `net.check_worker_is_up`, which sends nothing
anywhere even if a call got through). It accepts the platform defaults only when these checks ran
and passed in the same run; with `--skip-http`, or when the API check fails or gets no answer, the
extension line fails. When they are accepted the line says so: `PASS  anon and authenticated
cannot reach pg_cron, pg_net or the vault  (N pg_net platform defaults, not revocable; the API
refuses the schema)`. A `net` object that we own or that one of our roles granted is never a
platform default: it fails like anything else.

The risk that stays, in plain words: only a defect that lets an API user run raw SQL (in the API
server, in one of our `api` functions, or in the platform itself) could use the HTTP extension to
send requests from the database, or read the monitor's token from the request queue while a call
waits there (a few seconds at :25 and :35). That token can only trigger the monitor's own
scheduled task (`POST /run`); it reads no data and changes nothing else. The worker's and the
API's own database roles (`hub_worker`, `hub_api`) can also use the extension, through `PUBLIC`;
they run only this project's code.

**If `set` ended with `NOT CLOSED`** (exit code 2): something of pg_cron, pg_net or the Vault that
is not one of pg_net's platform defaults above stays reachable by `anon` or `authenticated`, and
the migration role could not revoke it. The tool lists them; `verify.py` fails on the same list
(and `show` says `NOT CLOSED` on its `API roles:` line). The closed-door rule is absolute: raise it
with the owner before going on. A reviewed exception for one function can be passed to
`verify.py` with `--allow-anon-function <schema.name>`; there is none today.

**A Cloudflare cron trigger instead.** Putting `crons = ["25,35 2-17 * * *"]` back into
`deploy/cloudflare/cron/wrangler.toml` and deploying makes Cloudflare run the Worker's
`scheduled` handler at the same moments, with the same tasks and alerts. Both at once only
cause harmless duplicate runs.

### Data age (from the worker's `/healthz`)

The design also asks for alerts on stale data. The worker's own `/healthz` carries them, so the
cron reads nothing but the health check it already reads, and the database has no function that
anonymous callers may run (the closed-door rule stays absolute). Once a minute the worker reads
the conditions (counts and times only) and its `/healthz` answers:

- **503** only when a loop has stopped reporting (`"status": "stale"`): the one thing a restart
  cures. Fly marks the check critical and the image's watchdog restarts the worker after 5
  minutes of failures.
- **200** with `"status": "warn"` and a list of `warnings` for what a restart cannot cure, so a
  stale facts lane or a locked model never gets the worker killed in a loop:

| Warning (alert message) | Means | Do |
|---|---|---|
| `facts_stale`: no successful facts sync for N minutes | In working hours, with a facts source configured, no facts run succeeded within `HUB_HEALTH_FACTS_MAX_AGE_S` (unset: the longest gap between `HUB_FACTS_AT` times plus one hour: 2 hours when hourly, 4 hours in production; counted from the day's start, so the night does not count). The app's data-age line turns amber past the same limit. | Ops page, the facts runs: the error of the last failed run. A query error (a renamed column, a refused query, the day's BigQuery cap) needs a fix or waits for the next day; a network error usually clears by itself. |
| `queue_waiting`: a call has waited N minutes for analysis while the model is not paused | The oldest waiting job is older than `HUB_HEALTH_QUEUE_MAX_WAIT_S` (30 minutes) and claiming is not paused (nor stopped by the weekly limit floor, which has its own warning). | Ops page: failed and delayed jobs; `fly logs` for the job runner. |
| `model_health_failing`: the model health check is failing: <status> | The last model health record is not `ok` (nor `held`: the weekly limit floor held the probe, see `model_floor_reached`) (`auth`: log the CLI in again, [model-cli-login.md](model-cli-login.md); `limited`: [model-subscription-locked.md](model-subscription-locked.md)). | As the status says. |
| `monitor_stale`: the worker could not read its status for N minutes | The minute's reading failed (usually the database). | `fly logs`; Supabase status. |
| `quote_pass_low`: today's share of quotes that passed the verbatim check is under the alert threshold (N%) | Today's (IST) share of quotes that passed the verbatim check is under `HUB_HEALTH_QUOTE_PASS_MIN` (97%, design 7.8), with at least `HUB_HEALTH_QUOTE_MIN_CALLS` (20) calls read today. The body carries `quote_pass_rate` and `quote_calls`. Failing quotes are never shown; the risk is a model or prompt change that makes the reads worse. | Ops page, "daily": the quote pass rate by day. If it fell on one day after a CLI or prompt change, pause the queue and compare a few calls' cards with their transcripts; if it stays low, raise it with the owner before changing the threshold. |
| `lead_open_burst`: N user(s) opened more leads in the last hour than the alert limit (highest M) | Some user opened more than `HUB_HEALTH_LEAD_OPENS_MAX` (200, design 10.1) leads in the last hour. The body carries `lead_open_users_over` and `lead_open_max`, never who. The hard limit of 300 opens an hour still applies. | Admin page, Access log, action `open_lead`, today: find the user and ask. If it looks like scraping, press "Disable" on the Admin page (effective on their next click). |
| `access_check_failed`: the nightly access check found N user(s) whose lead access differs from the rules (or: could not run) | The last nightly access check (design 10.2) found a user whose lead count by the access rules differs from what the API gives (`failed`), or could not run (`error`). The body carries `access_check_differences`. It stays until a later night's check passes. | Ops page, "Recent sync runs": the housekeeping run's `access_check` counts. The `sync_state` row `housekeeping` / `access_check` lists each difference as an opaque `user_key` (the first 16 hex characters of the SHA-256 of the user id) with the two counts; with database access, `select user_id, email from private.app_user where left(encode(sha256(convert_to(user_id::text, 'UTF8')), 'hex'), 16) = '<key>'`. A difference usually means a lead row's manager is stale against HR (the next facts sync fixes it) or a changed rule; treat a user who sees more than the rules give as an access incident. When teams come from the pod mapping (Admin, Teams and pods), the check writes the pod rule out again: a user's expected leads are their own plus those of the members of every pod they are the confirmed leader of. Differences on the night after a flip usually mean the apply was not finished: Admin, Teams and pods continues it, or the next facts run brings those leads in step (it can take until that run). |
| `quality_persona_low`: the weekly quality audit's high-effort re-reads matched the stored persona less often than the alert limit | Only with the weekly quality audit switched on (`HUB_QUALITY_AUDIT`). Over the last 4 weeks of re-read calls (at least `HUB_QUALITY_AUDIT_MIN_CALLS`, 20), the persona after a high-effort re-read matched the stored persona less often than `HUB_QUALITY_AUDIT_PERSONA_MIN` (85%, design 7.8). Nothing in the app changes: the audit never touches a lead. | `sync_state` row `housekeeping` / `quality_audit`: the rolling measures and counts. Rows of `private.quality_audit` with `persona_agrees = false` name the calls and both codes. Look for a CLI, model or prompt change in the weeks before; raise it with the owner before changing anything. |
| `quality_objection_recall_low`: the weekly quality audit's high-effort re-reads found fewer of the stored objections than the alert limit | As above, for objections: of the objection categories stored on the re-read calls, fewer than `HUB_QUALITY_AUDIT_RECALL_MIN` (80%) were found again at high effort. | Same row and table (`objections_stored`, `objections_matched`). The objections list in the app is never presented as complete; raise it with the owner. |

| `db_size_high`: the database is at N% of its L MB limit (S MB); plan the next step this week | The size the last facts run measured is at or over `HUB_DB_SIZE_WARN_PCT` (70%) of `HUB_DB_SIZE_LIMIT_MB` (500, the hosted free plan's limit). The body carries `db_size_mb`, `db_size_limit_mb`, `db_size_pct`, `db_size_age_s`. | "Database size" below, in order. |
| `db_size_critical`: URGENT: the database is at N% of its L MB limit (S MB); act today | At or over `HUB_DB_SIZE_CRIT_PCT` (85%). At the limit the hosted plan turns the database read-only; every read of the app writes an access-log row and a rate counter, so read-only means **the app stops**. | "Database size" below, the same day. |
| `model_floor_reached`: N% of the model's weekly limit is left, at or under the worker's floor of M%: no model calls until <time> | The floor under the subscription's weekly limit (`HUB_MODEL_WEEKLY_MIN_LEFT_PCT`, production 33: the owner's 30 plus 3 points) is reached. No model call runs and no new reading is taken until the weekly window resets (plus one minute); jobs wait without failing or counting an attempt, and `queue_waiting` is not sent meanwhile. The body carries `model_left_pct`, `model_floor_pct`, `model_limit_resets_at`, `model_stopped_until`. | Nothing, as a rule: the worker resumes by itself after the reset. "Resume queue" does not lift the floor; only the setting changes it ([model-cli-login.md](model-cli-login.md), "The weekly limit floor"). If the backlog cannot wait, raise it with the owner. |
| `model_limit_unread`: the worker has not been able to read the model's weekly limit for 30 minutes or more, so it makes no model calls | With the floor on, no valid limit reading for 30 minutes in working hours (fail closed: no model call runs). The reading is tried again after 5 minutes, then 10, 20 and at most every 30. Causes: the CLI is logged out or its own limit is used up (the reading is itself a tiny model call), the gate is not running, or the saved state cannot be read from the database. | `fly logs --app <FLY_APP>`: lines `model limit: ...` and `hub-model-gate: limit reading ...` say which. Log in again if needed ([model-cli-login.md](model-cli-login.md)); `hub-run python -m hub_worker --check` shows the saved reading. |
| `bq_day_spent`: a BigQuery day allowance of the worker is used up (facts U of L GB, transcripts U of L GB); reads of that kind stop until 00:00 IST | One of the two allowances of the worker's BigQuery day account was reached, or a read of it was refused today: reads of that kind (facts sync, or transcript polls and fetches) stop until midnight IST; jobs wait without counting an attempt. The body carries `bq_day` and `bq_<kind>_used_gb` / `_limit_gb`. | "BigQuery day account" below. |
| `bq_day_high`: the worker has used 80% or more of a BigQuery day allowance (...) | Either allowance is at or over 80% used today (a spent one is reported as spent instead). | "BigQuery day account" below: on an ordinary day, measure and raise the allowance. |
| `chat_failing`: today N lead-chat answers failed out of M model runs | Only with lead chat on (`HUB_CHAT=on`). Today (IST) at least 5 chat requests failed and the failures are at least half of the runs that called the model: answers time out, or fail the answer checks (grounding, numbers, masking, tool use). Each failed request shows "No answer this time" to the person who asked; nothing wrong is ever shown. Counts come from today's row of `worker.chat_usage`. | `fly logs`: one line per chat request with its state and reason code (never the question or the answer). Many `timeout`: the model is slow (the gate, the CLI); many check codes: a CLI, model or prompt change; `model_unavailable`: as `model_health_failing`. To stop chat at once without a deploy: `update private.app_flag set value = '[]' where name = 'chat_roles';` (the panel disappears for everyone); put the roles back to reopen it. |
| `chat_prompt_invalid`: lead chat runs without transcripts: the chat prompt v2 is missing or not usable | Only with `HUB_CHAT_TX=on` and the flag `chat_transcripts` `use` on. The worker logged one error line and goes on answering with prompt v1 and no transcripts; it never stops over it. | Put the approved `chat_prompt_v2.txt` in `/data/private`, then `hub-run env HUB_CHAT=on HUB_CHAT_TX=on python -m hub_worker --check` until it passes; restart the worker. Or switch the flag's `use` off ([production-migration.md](production-migration.md), "Chat transcripts"). |
| `bq_day_unsaved`: the worker cannot read or save its BigQuery day account, so no BigQuery read runs | The day's count could not be read at start or saved after a query (usually the database). Fail closed: no BigQuery read runs until it can; each later read tries again first. | `fly logs`; Supabase status. It clears by itself once the database answers. |

A paused model is information, not a failure (`info: ["model_paused"]` with
`model_paused_until`). So is chat's own transcript allowance being spent (`info:
["chat_bq_spent"]`): by design, the first questions on leads whose transcripts are not stored yet
are answered from the record and what is stored, and say so ("today's allowance for fetching
transcripts is used up; they are fetched again tomorrow"); `bq_day_high` and `bq_day_spent` keep
their meaning for the facts and transcripts allowances only. So is lead chat being closed in working hours while it is on
(`info: ["chat_closed"]` with `chat_reason`: `floor`, `paused`, `unread`, or the day's cap);
chat stops at the same weekly floor as the analysis and has no allowance of its own; the alert adds "(information) the model is paused until ..." when it is
sending warnings anyway. The body holds condition names, ages in seconds, counts and the pause
time, never lead data.

**The limit to know.** The cron reads these warnings from the output Fly records for the
`healthz` check (the Machines API returns each check's `status` and `output`, "output of the
most recent check run, such as an error message"). Whether Fly puts the response body of a
passing HTTP check in that output is not documented, and has not been seen yet. After the first
deployment run `fly checks list --app <FLY_APP>` during working hours: if the `healthz` output
shows the JSON body (`{"status": "ok", ...}`), the warnings reach the alert webhook. If it does
not, the cron alerts only on a failing check (503) and on the machine itself; the warnings are
then visible on `/healthz` inside the machine (`fly ssh console`, then
`curl -s localhost:8080/healthz`) and on the Ops page, but not as alerts.

### BigQuery day account

The worker counts every BigQuery read in one account per IST day with two allowances, facts
(`HUB_BQ_DAY_MAX_BYTES`) and transcripts (`HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES`), saved in
`sync_state` (`facts` / `bq_day`) so a restart keeps the count (README, "The BigQuery day
account"). `hub-run python -m hub_worker --check` prints both allowances and today's bytes.
Lead chat's transcript fetches (with `HUB_CHAT_TX=on` and the flag's `fill` on) have a third,
separate allowance, `chat` (`HUB_BQ_CHAT_DAY_MAX_BYTES`; 0 means no fetches): they are counted
only there, so chat can never use up the analysis' or the polls' bytes, and a refused chat fetch
never stops another kind of read. A fetch query that timed out is still counted (its dry-run
bytes): the source may finish and bill it. A fetch also has an overall deadline
(`HUB_CHAT_TX_FILL_TIMEOUT_S`, 120 s by default); past it the answer goes ahead with what is
stored. One person may use most of the allowance on their own: up to `user_fills_day` fetches (10)
of up to `HUB_CHAT_TX_QUERY_MAX_BYTES` each; lower `user_fills_day` in the flag if that matters more
than first answers on cold leads. When it is spent (`chat_bq_spent`, information only), first
questions answer from what is stored until 00:00 IST. If many answers say so on ordinary days,
raise it (the owner decides the value); `select worker.chat_tx_stats();` shows today's fetches
and their bytes.

### Chat transcript store full

The store of masked call transcripts for the chat (`private.chat_tx_call`) counts its own size
and keeps itself under the flag's `cap_mb`: a write that would pass the cap evicts whole leads
(those nobody asked about first, then the least recently asked), and a call that still does not
fit is left out for a day. Answers then say "1 call was not loaded (over a size limit)". No
alert fires for this: it is the cap working. If it shows on many answers, see the store's figures:

```sql
select worker.chat_tx_stats();  -- leads, calls, bytes, share of the cap, today's evictions
select tx_evicted, tx_handoff, tx_fills, tx_fill_failed from private.chat_usage order by day desc limit 7;
```

Raise `cap_mb` if the database has room (`update private.app_flag set value = value ||
'{"cap_mb": 24}' where name = 'chat_transcripts';`, clamped to 2000), or keep fewer calls of leads
nobody asked about (`recent_days` lower, or `handoff` off).

**`db_full`**: no transcript is stored while the database is at or above the flag's `db_stop_mb`
(455 by default, clamped to 300 to 100000; the size is read at most once a minute). Answers say
"there is no room to keep more transcripts" and use what is already stored. This is the database
filling up: follow "Database size" below; the store's own lever there is step 5. On a bigger plan,
raise `db_stop_mb` with the flag (no deploy).

- **Spent**: nothing to do for today; the count starts again at 00:00 IST. If it was an ordinary
  day, the allowance is too small: measure (`--poll-dry-run` for the transcript polls; the facts
  runs' `sync_run` rows carry their bytes under `bq`) and raise the value in `deploy/fly/fly.toml`
  (deploy-worker). Never raise it to work around a runaway: find which read grew first.
- **High**: as above, before it is spent.
- **Unsaved**: the database did not answer; see `monitor_stale` and Supabase status.

### Caption transcripts (`captions_unread`, `captions_refused_high`)

Some calls reach the transcript table as meeting captions (WebVTT, a display name on every line)
with no transcript id. `HUB_CAPTIONS_MODE` decides what the worker does with them (README,
settings): `off` (default) only counts them, `dry_run` counts them with their synthetic id, `on`
records, queues and reads them. Every consumer of transcript text reads through the caption
reader (`hub_worker.captions`), which converts a caption text to the internal turn format, replaces
every speaker name by a role label (`Sales Rep - 1`, `Prospect - 1`, `Unknown`) and scrubs the
same names from the speech before anything else sees it. When the advisor and the lead cannot be
told apart for certain the call is not analysed: its job ends `skipped` with a `captions_*` code
(call `not_eligible`), never guessed. A raw caption text that reaches the masker any other way is
refused by every gate (`RAW_CAPTIONS`); this applies to every transcript in every mode, so a row
with a real id whose text is WebVTT now fails `masking_refused` instead of being analysed with its
names in the labels.

What the scrub cannot catch (the masker's name model and greeting slots still run after it): a name
only spoken and never in a label; a nickname or a shortened name ("Zor" for a longer label name);
a two-letter name in lower case; a common word or month of a label written in lower case.

The nightly sweep keeps its counts in `sync_state` (`analysis` / `captions`: `mode`, `unread`,
`deferred`) and in the night's run row under `late_transcript_sweep.captions`.

- **`captions_unread`**: the last sweep left more than `HUB_CAPTIONS_UNREAD_WARN` (50) rows without a
  transcript id unread: with the mode off or `dry_run` all of them, with it on the ones the catch-up
  cap (`HUB_CAPTIONS_CATCHUP_PER_NIGHT`) deferred to a later night. With the mode off this is
  expected until the rollout below is done. With it on, it should fall night by night; if it does
  not, see the sweep's `deferred` and raise the cap within what the weekly model limit allows.
- **`captions_refused_high`** (mode on): more than a quarter of at least 10 caption jobs finished in
  the last 7 days ended with a refusal. Count them by code (counts only, never text):

  ```sql
  select last_error, count(*) from worker.analysis_job
   where transcript_id like 'vtt-%' and finished_at >= now() - interval '7 days'
   group by 1 order by 2 desc;
  ```

  `captions_advisor_not_found` / `_weak` / `_ambiguous`: the advisor could not be found by name
  (an unnamed device, another script, a first name shared with the lead), or a colleague
  who is neither the call's advisor nor the lead's owner took the call; `captions_lead_ambiguous`:
  more than one unmatched speaker; `captions_unlabelled`: over 20% of the speech has no speaker;
  `captions_name_left`: the self-check found a name after the scrub (should never happen: report it).
  `captions_malformed`: more name forms or broken characters than a real call has.
  These lose analyses, not privacy. Once the rules are improved, put the refused jobs back:
  `hub-run python -m hub_worker.captions --requeue CODE` counts them, `--yes` puts back at most the
  nightly cap per run, newest first, as fresh jobs.

**Kill switch**: `HUB_CAPTIONS_MODE=off` (or `dry_run`) and redeploy. New caption rows stop at once;
queued caption jobs wait (`captions_off`, delayed a day at a time, no attempt counted); analyses
already written stay (they are ordinary call analyses).

#### The check command and the rollout

`hub-run python -m hub_worker.captions --check` (default `--days 60 --limit 500`, limit at most
1000) measures the caption calls the worker would really queue: one detect (dry run first, counted
on the day account's transcripts allowance), one caption row per call, then the poller's own
decision, read only. Rows it would not queue are printed by reason (`unknown_lead`,
`call_not_loaded`, `superseded`, `after_sale`, `lead_not_qualified`, `duplicate_caption_row`, ...);
the rest are eligible, all read when they are no more than the limit, else an even spread over
the window. Texts are fetched in slices of at most 7 days and 50 calls, each dry run first and kept
inside the allowance above the poll reserve; when a slice does not fit, the check stops and prints
how many calls were not read. Each slice is converted, masked and counted, then dropped. It prints
counts and codes only: the outcome per code, the line `ROLES UNCLEAR (advisor_not_found +
advisor_ambiguous + advisor_weak + lead_ambiguous): N of M read = P%` (and the same with
`single_speaker` and `lead_not_found` added), the staff list's counts, roles, sizes, the masking gate
and a names census: label words and staff name words left in the masked texts that passed the gate,
found by an independent letter-by-letter pass. It works in any mode and records nothing.

- `--write-masked N` (at most 50) writes masked texts to the private directory
  (`gate/captions-check/masked/`): every call with a listed stand-in first (`a-standin-*.txt`, not
  counted in N), then those with a census hit (`b-flagged-*.txt`, each hit printed as file and line,
  never the word), then a spread of clean ones (`c-clean-*.txt`). A person reads
  them on the machine for names left (the census cannot see a name that is only spoken and is no
  label and no staff name); delete them afterwards.
- `--suggest-staff` writes `gate/captions-check/staff-candidates.csv`: named labels not on the staff
  list heard in calls of 3 or more different leads and never as those calls' advisor, with how many
  leads, calls, advisors, calls with the advisor present, the median share of speech and whether
  the label is on the roster. Only the count is printed. Delete the file once read.

Both files are readable by the owner only. Never copy them off the machine.

**The staff list** (`captions/staff.json` in the private directory, optional). People who work for
the company but are not on the roster (a curriculum lead, a trainee, a shared team account) and
join calls often make the roles unclear. The owner confirms each person from the candidates and
writes:

```json
{"version": 1, "people": [{"labels": ["Display Name", "name@example.org"], "takes_calls": false}]}
```

A label is matched only when it normalises exactly to a listed one (word order, case, accents and a
bracketed part do not matter; a first name alone never matches). A listed speaker is always staff
(`Sales Rep - n`, its name scrubbed as staff in every caption text), never the lead. `takes_calls`
(default false) lets that one person be the advisor side of a call whose advisor and lead owner are
both absent, only when the lead is a clearly different two-word name who speaks at least 10%.
Leave `takes_calls` false unless the person really takes calls alone: it has a known wrong case
the rules cannot see. When the lead stays silent (staff waiting for a no-show) and the advisor
joins under an unknown two-word label (a personal or family account, a nickname), a listed person
who takes calls is taken for the advisor side and the real advisor for the lead, so the advisor's
own words would be analysed as the lead's. `--check --write-masked N` therefore writes every call
with a listed stand-in (`a-standin-*.txt`, outside N) and prints how many there are; a person reads
every one before the captions are switched on. Each
label needs two words of 3+ letters or must be an email; other entries are ignored and counted. The
file is read with the roster after every facts run. No file: decisions exactly as without it. A file
that cannot be used (not that shape, over 64 KB, more than 100 people or 6 labels for one person):
decisions as without it and one warning `the staff list cannot be used (<error type>)`. Keep it off
the image and out of git; to drop it, delete the file (it is gone after the next facts run). After
adding people, requeue `captions_lead_ambiguous` and `captions_advisor_not_found`.

1. Deploy with the mode off. Expect `captions_unread` at once (it is the real backlog).
2. Run `--check --suggest-staff`. The owner confirms the people in the candidates file; put the
   staff list on the volume. Run `--check --write-masked 20`: the census must be 0, the read
   files clean, every `a-standin-*` file read (the advisor's words under `Sales Rep - 1`, the
   lead's under `Prospect - 1`), and the ROLES UNCLEAR share acceptable (a check stopped by a byte
   limit marks it as of the part read only). More than a third refused: fix the rules first.
3. `HUB_CAPTIONS_MODE=dry_run` for 2 to 3 days: the poll log and the sweep row show the counts; no row
   is recorded.
4. `HUB_CAPTIONS_MODE=on` with `HUB_CAPTIONS_CATCHUP_PER_NIGHT=40` and, for the catch-up fortnight,
   `HUB_SWEEP_DAYS=75` so the oldest rows do not age out (check first with `--poll-dry-run` that the
   sweep's detect still fits its byte cap). Each morning: the sweep row (`recorded`, `deferred`),
   refusals by code, `queue_waiting`, the weekly limit floor, `quote_pass_low`. Caption calls are
   long and run one per batch; the catch-up's older rows get the backlog priority, live ones the
   ordinary recent priorities.
5. When `deferred` is 0 for two nights, put `HUB_SWEEP_DAYS` back.
6. After a week, include caption calls in the quality and masking audits and compare them with
   ordinary calls.

### Database size

The production database starts on the hosted **free plan**: a 500 MB database limit, past which
the project turns read-only and the app stops (see the table above). The worker measures
`pg_database_size` at the end of every facts run (the sync at the `HUB_FACTS_AT` times and every
batch of the facts backfill, the two writers that make it grow fast) with the five largest
tables, stores it in `sync_state` (`facts` / `db_size`) and the run's `sync_run` row, and
`/healthz` warns
`db_size_high` at 70% and `db_size_critical` at 85% (never a 503: a restart cannot shrink a
database). The Ops page shows it in the "Database size" card. A megabyte here is 1,048,576
bytes, as Postgres prints it; if the plan counts 1,000,000-byte megabytes its limit is about 5%
lower, which the 85% line still covers. `HUB_DB_SIZE_LIMIT_MB=0` switches the watch off (on a
paid plan, set the new limit instead).

**First, see what takes the space.** The Ops page card lists the five largest tables. For more,
in the Supabase SQL editor (as the project's administrator):

```sql
select pg_size_pretty(pg_database_size(current_database()));
select n.nspname || '.' || c.relname as table_name, pg_size_pretty(pg_total_relation_size(c.oid)) as size
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where c.relkind in ('r', 'm') and n.nspname not in ('pg_catalog', 'information_schema')
 order by pg_total_relation_size(c.oid) desc limit 15;
```

**The seen-transcript record (`private.transcript_seen`) is pruned every night** and needs no
lever: the nightly sweep records only transcript rows that can matter (a loaded lead, a completed
transcript, a call row or a recent call), and the housekeeping step `prune_history` then calls
`worker.prune_seen`, which deletes useless closed rows a day after closing and every other final
row once its source call time is older than `HUB_SWEEP_DAYS` + 15 days (at least 30). The night's
`sync_run` row (lane `housekeeping`) shows `seen_useless`, `seen_old` and `seen_keep_days` under
`prune_history`, and the sweep's `skipped` counts. If the table still grows:

```sql
select state, count(*) from private.transcript_seen group by 1 order by 2 desc;
select min(coalesce(source_call_at, first_seen_at)) from private.transcript_seen where state in ('closed', 'not_eligible', 'job_created');
```

Many `pending_lead` rows are normal for two days (the 5-minute poll records every country's calls,
and they close after 48 hours); final rows older than the keep days mean the prune did not run:
check that night's run row for a failed `prune_history` step. Do not delete seen rows by hand: a
row inside the sweep window would be recorded again (the analysis job's unique key still stops a
second job, but the row comes back).

Then, **in this order** (each step is cheaper to undo than the next):

1. **Keep the access log for fewer days.** Every read of the app writes a row. Set
   `HUB_ACCESS_LOG_KEEP_DAYS` (default 90, allowed 14 to 365) lower, for example 30: add it to
   `[env]` in `deploy/fly/fly.toml` and run the deploy-worker workflow, or for a quick change
   `fly secrets set HUB_ACCESS_LOG_KEEP_DAYS=30 --app <FLY_APP>` (the machine restarts). The
   next nightly prune deletes the older rows. **With the nightly export off (it has never run),
   rows older than the setting are gone for good**; the export, once it runs, appends every row
   to BigQuery before the prune can reach it.
2. **Narrow the working set.** `HUB_FACTS_WORKING_MONTHS` (default 6) lower, for example 4, the
   same way. This slows growth (fewer leads and calls are loaded from then on); it deletes
   nothing already stored, and leads already loaded stay (outside the working set).
   **Keep only working leads** (`HUB_RETENTION_MODE`, default `off`) goes further: a lead is
   working while its entry date is in this month or the `HUB_RETENTION_MONTHS_BACK` (2) months
   before it, or it had a call, dial or sale in the last `HUB_RETENTION_QUIET_DAYS` (60). Run it
   as `dry_run` for a few nights first: nothing changes, and the night's `sync_run` row (lane
   `housekeeping`, step `retire_leads`) and the sync_state row `housekeeping` / `retention` (also
   listed on the Ops page) show how many leads would go, why the others stay (`kept` by reason:
   `user` is a lead chat question, a "Called" tick or a promise mark, kept until its own prune),
   how many removable leads are analysed (`candidates_analysed`: they stay) and the row data of the
   removable leads per table (`bytes`: no indexes; deleting frees space for reuse, it does not
   shrink the database until the rewrite below). The facts runs count with `*_dry` names, for
   leads never stored only: those counts grow once deletes start. Then `on`: the facts run stops
   storing new leads that are not working and India ids of leads not stored, and each night, as
   the last housekeeping step, quiet leads that were never analysed are deleted (at most
   `HUB_RETENTION_NIGHT_MAX`, in batches of `HUB_RETENTION_BATCH`, within
   `HUB_RETENTION_MINUTES`), then the India ids with no lead. A lead with any analysis row is never
   deleted (`refused_analysed`, normally 0). Each removed lead leaves a record
   (`private.lead_retired`); when it works again, or a transcript or `pull-leads` names it, the
   facts run stores it only together with its whole call history from the direct lookup, and
   clears the record. If that lookup fails, or more leads come back than
   `HUB_RETENTION_RETURN_RUN_MAX`, it waits for a later run (a pending transcript of it stays
   pending meanwhile). Its CRM activity timeline is not reloaded: a lead that comes back shows its
   timeline from the day it returns. Its first transcript waits for the next fixed facts run
   (`HUB_FACTS_AT`), not the 30-minute calls refresh; if its lookup keeps failing until the
   pending transcript row closes (48 hours), that transcript closes and is not analysed.
   Transcripts of leads that are not stored close with the unknown-lead reason. To stop every
   delete at once, with no deploy, leave the mode `on` and as the administrator:
   `update private.app_flag set value = 'true' where name = 'retention_hold';` (the next batch
   stops; set it back to `'false'` to resume). Switching the mode back to `off` deletes nothing
   more, but the removal records still apply: the removed leads that are still in the source come
   back through the capped history lookup (`HUB_RETENTION_RETURN_RUN_MAX`, a few hundred a run),
   which undoes the space saved. Apply the migration `20261222002900_lead_retention` before
   deploying this worker version, whatever the mode: the facts run reads the removal records every
   run. Run `vacuum full` afterwards as below.
   **Analysed quiet leads** (`HUB_RETENTION_ANALYSED_MODE`, default `off`; `on` needs the mode
   above `on` and the archive mirror `on`) go too, once the warehouse archive provably holds their
   current analysis: see [archive.md](archive.md) section 6 for the rollout (a dry-run night, then a
   small first night), the proof and the restore when such a lead comes back. The nightly persona
   and approach figures keep counting them from their removal records, so the figures do not move.
   `/healthz` warns `restore_pending_long` (a returning lead's restore pending for over 6 hours: its
   new transcripts wait), `restore_row_missing` (a restore found no archive row: stop removing
   analysed leads and find out why), `archive_mirror_overdue` (the mirror is on but has not run for
   two nights) and `archive_key_missing` (the mirror is on without `HUB_BQ_ARCHIVE_CREDENTIALS`).
   The night's `retire_leads` counts (and sync_state `housekeeping` / `retention`) add `analysed`
   (proven, changed, unproven, retired), `records` (pending and failed restores, failed today by
   reason) and the mirror lag (`records.mirror_lag`: analysed leads without a mark, and marked
   leads changed since).
3. **Remove unanswered dials, if `HUB_FACTS_CALLS_KEEP=all` was ever used.** With the default
   `talked` they are never stored, and switching `all` back to `talked` deletes nothing by
   itself. To remove them (one statement, as the administrator, outside working hours; it keeps
   every call with a transcript, an analysis or a job):

   ```sql
   delete from private.call c where not c.connected and not c.connected_3min and coalesce(c.duration_ms, 0) < 60000 and c.transcript_id is null and c.analysis_state in ('logged', 'no_transcript') and not exists (select 1 from private.analysis_job j where j.call_id = c.call_id);
   ```

   What it does to `call_no`: the remaining calls keep their numbers, with gaps, until the next
   facts run adds a call to the lead and renumbers that lead. To renumber every lead at once
   (the lead's first stored call becomes call 1):

   ```sql
   update private.call c set call_no = r.n from (select call_id, row_number() over (partition by lead_id order by started_at, call_id) as n from private.call) r where c.call_id = r.call_id and c.call_no is distinct from r.n;
   ```

   Numbers already written into promises (`promise.call_no`) and into analysis cards keep the
   number they were written with.
4. **Keep fewer dials.** The dials without a call row (`private.lead_dial`, one packed row a lead,
   about 30 MB for six months) shrink with `HUB_FACTS_DIALS_KEEP_DAYS` (default 183, allowed 30
   to 730; 90 days is about half: the next nightly prune trims them) or
   `HUB_FACTS_DIALS_MAX_PER_LEAD` (default 400; applied as each lead's row is next written). To
   free all of it at once: `HUB_FACTS_DIALS=off` (the next facts run marks them not loaded, and
   the lead page shows the stored calls only), then as the administrator
   `truncate private.lead_dial;`. Switching them on again needs `--load-dials --restart`.
5. **Shrink the chat transcript store** (`private.chat_tx_call`, at most the flag's `cap_mb`, 12 MB
   counted by default). In this order: `cap_mb` lower (the next write trims to 90% of it, the
   nightly prune too), `recent_days` lower or `handoff` off (fewer calls of leads nobody asked
   about), and to give the space back at once, as the administrator:
   `truncate private.chat_tx_call, private.chat_tx_miss, private.chat_tx_lead;` (instant, and the
   files shrink at once, unlike a delete). Answers then fetch again as questions come.
6. **Move to the paid plan.** Then set `HUB_DB_SIZE_LIMIT_MB` to the new plan's limit, and raise the
   chat store's `db_stop_mb` (and `cap_mb` if wanted) with the flag.

**Deleting does not shrink the measured size by itself.** Postgres reuses the space of deleted
rows for new rows, so growth stops, but the files (and `pg_database_size`) only get smaller
after `vacuum full <table>;` of the table, run on its own (not inside a transaction), outside
working hours: it locks the table for its duration and needs free space for the table's new copy.
For example `vacuum full private.access_log;` after step 1, or `vacuum full private.call;` after
step 3. For the worker's tables, use the tool below instead.

**Giving the space back: `tools/deploy/reclaim.py`.** It rebuilds the indexes and rewrites the
tables of `private` one at a time, each only when the database has room for its copy. Run it by
hand, at night, never from a workflow, through the session pooler or a direct connection (the
transaction pooler's port 6543 is refused, and so is any session whose role and timeouts do not
hold):

1. Hold the worker (`fly ssh console --app <FLY_APP> -C "touch /data/HOLD"`, then
   `fly machine restart <machine id> --app <FLY_APP>`): while one of its indexes is
   rebuilt, and while a table is rewritten, every read and write of it may wait, the app's too.
2. `.venv\Scripts\python tools/deploy/reclaim.py --env-file .env.deploy --check` changes nothing
   and prints the plan from the current statistics, smallest copy first: per table its index
   steps (each index of 1 MB or more, smallest first: `REINDEX` when the database has room for
   that one index, else `STOP`), then its total size, the estimated copy, the room
   (`--limit-mb`, default 490, at most 495, minus the database size) and the decision. When index
   steps are planned, the rewrite's figures in the check are the pessimistic ones: they improve
   once the indexes are rebuilt. A line marked `statistics unreliable` was planned from doubtful
   counts; `--yes` vacuums first and decides again on fresh figures. `--tables a,b` limits it to
   some tables of `private` (an unknown or badly written name refuses the whole run).
3. `... reclaim.py --env-file .env.deploy --yes` does the work: a plain `VACUUM (ANALYZE)` of
   every table, then again and again the remaining table with the smallest estimated copy,
   measured afresh: its index rebuilds, a new measure, the gate, the rewrite. At the end it goes
   once more over the tables the gate stopped (the rewrites may have made room), and prints the
   database size before and after. It refuses to start while another `VACUUM`, `REINDEX` or
   `CREATE INDEX` of the database runs.
4. Release the worker (`fly ssh console --app <FLY_APP> -C "rm /data/HOLD"`, then restart the
   machine).

What the lines mean:

- `REINDEX` (an index) and `REWRITE` (a table): the database size plus the copy times `--margin`
  (default 1.1) is under the limit. Each is checked afterwards: the index or table must have a new
  file, else it is an `ERROR`.
- `STOP`: not enough room for this copy; the index is left as it is, or the table is skipped and
  the next one still runs. Free space elsewhere first (steps 1 to 5 above), or move to the paid
  plan; do not raise `--limit-mb` to get past it.
- `SKIP`: an index under 1 MB, or a table whose estimated gain is under `--min-gain-mb`
  (default 1).
- `BUSY`: something held the table or index for more than 10 s (is the worker really on hold?);
  run again later.
- `ERROR`: the statement failed (shown by error type and SQLSTATE only), the server warned
  (`server WARNING <SQLSTATE>` above it), or nothing was rewritten; the exit code is 1. Each
  statement is stopped after 15 minutes.
- `STOPPED: the connection was lost`: the whole run stopped. A rewrite may still be running on the
  server: wait up to 15 minutes, then run `--check` before running again.

The gate measures the database's files only (`pg_database_size`); the disk also needs room for the
write-ahead log of each rewrite (about one copy of the table) and for index builds that spill to temporary
files.

**Already read-only?** Writes fail, so the app cannot even log a read. The hosted platform's
documentation describes how to lift read-only for one session so that data can be deleted;
follow it, do step 1 or 3 and the `vacuum full` in that session, then check the size again.

### Teams (Ops page, "Teams" card)

Not sent anywhere: the Ops page shows these from `api.admin_teams`, only when above 0. Fix them in
Admin, Teams and pods.

| Line | Meaning | What to do |
|---|---|---|
| "N pods in use have no leader decided: their leads are seen only by their owners, leadership and admin." (HR mode: "N pods in use are not decided yet.") | A pod in use has no decision, often a pod label renamed in the mapping (its members moved to a new pod). | Decide the pod. In HR mode it blocks the switch, nothing else. |
| "N pod leaders are no longer active in HR." | The leader left; nobody manages the pod (fail closed). | Decide a new leader, or "No leader". |
| "N pod leaders are not a manager in HR." | The leader's HR level or role changed. They still lead the pod. | Confirm with the business owner; decide again if needed. |
| "N active people are not placed by the mapping (their HR pod is used)." | No row in the mapping, an empty pod, two pods, or a name shared with someone else. | Admin, Teams and pods lists them; fix the mapping sheet, or match a name to a person. |
| "N names in the mapping match two people." | A name in the mapping is shared; nobody is placed by it. | Match the name to the right person (Admin, Teams and pods, "Match"). |
| "Teams are being applied: N leads left." | An admin apply moved a batch in the last 30 minutes and has leads left. | Keep Admin, Teams and pods open to let it finish, or wait for the next facts run (it can take until then). |
| "N leads are out of step with their team. This should be 0: report it." (red) | Some lead's manager differs from its team with no apply under way (or one stopped more than 30 minutes ago). | If an apply was stopped, Admin, Teams and pods, **Apply now** (it says how many leads change); otherwise report it. The next facts run also brings the leads it reads in step. If it persists, roll the behaviour back to HR. |

A team change refused with "A data refresh is writing now" means a facts run holds the teams lock:
it does for its whole write transaction (people, mapping and leads), usually a few minutes, not
while it reads the sources. "Another admin is changing teams right now" means another admin (or
another tab) is. The full list is in [teams.md](teams.md).

The mapping line says when the last read looked wrong (empty, shrank, too many pods) or could not be
read: the last good mapping is still used and nobody's access moves. Check the private
`sources.json` block and the mapping sheet; the worker's own log has the counts.

## From the worker itself

- The Ops page (admins): failed jobs, delayed calls, the model's pause and health, the last
  sync runs. Look there first for anything about data.
- `fly logs --app <FLY_APP>`: start-up refusals (`hub-worker: refusing to start: ...`, exit
  code 2 = a setting or private file, 3 = the database), model runs (status and token counts
  only), the gate (`hub-model-gate: ...`) and the watchdog (`hub-watchdog: ...`).

## From the platforms (email to the account owner)

- **GitHub**: a failed workflow run (CI or a deploy).
- **Supabase**: disk or resource usage warnings; the plan's usage emails (on the free plan, the
  database-size emails come late: the worker's `db_size_*` warnings above come first).
- **Fly.io**: billing; a volume nearly full is visible with `fly volumes list --app <FLY_APP>`.
- **Cloudflare**: failed Worker invocations show in the Worker's metrics.

## A burst of lead opens (design 10.1)

The access log records every lead opened. Once a minute the worker counts, through
`worker.lead_open_burst`, how many users opened more than `HUB_HEALTH_LEAD_OPENS_MAX` (200)
leads in the last hour; `/healthz` then warns `lead_open_burst` (table above). The count never
says who: find the user on the Admin page's access log.

## Load this lead (`HUB_LEAD_LOAD=on`)

Warnings on `/healthz`, never a 503, and nothing while it is off:

- `lead_load_failing`: at least 3 loads failed today and no fewer than were loaded. Look for
  `lead load:` lines in the worker's log (a BigQuery or database error, by its type only). A line
  "left after a reclaim" means a tick outlasted its lease: the lead is taken again by a later tick.
- `lead_load_probe`: one person got 8 or more "not available" answers today. It can be a pasted list
  of old ids, or someone trying ids. Admin, Access log, action "Asked to load a lead" shows who.
- `lead_load_queue_old`: a request has waited over 30 minutes in working hours. A long facts run
  holds the lock, or the day's lookup allowance is spent (`bq_lookup_used_gb`, `bq_lookup_limit_gb`).
- `lead_load_sweep_overlap`: `HUB_SWEEP_DAYS` reaches calls as old as a removed lead's newest call,
  so a loaded lead's old transcripts may be analysed. Expected while the sweep is raised for a
  catch-up; otherwise lower it.

Switch it off at once, with no deploy:
`update private.app_flag set value = '[]' where name = 'lead_load_roles';`
