# Alerts: where each comes from and what to do

## From the cron (Cloudflare Worker `persona-hub-cron`, to the alert webhook)

The cron runs at 07:55 IST (start the worker), hourly at :05 from 08:05 to 21:05 IST (check),
and at 22:55 IST (start the nightly housekeeping). It sends one message per run, only when
something is wrong, starting "Persona Hub worker (<task>, <time>)".

| Message | Means | Do |
|---|---|---|
| the worker was stopped during working hours; it has been started | The machine was not running at a :05 check (crashed past its restart limit, or stopped by hand). The cron started it. | `fly logs --app <FLY_APP>`: find why it stopped (a line starting `hub-worker: refusing to start` names the setting or file). If it stops again, fix that cause. |
| health check "healthz" is critical | The worker runs but a loop has not reported for 2 minutes, or it is held (no private content, or `/data/HOLD`). The in-image watchdog restarts the worker after 5 minutes of failures. | If it repeats: `fly logs`; check the volume has the private files; remove `/data/HOLD` if left over. |
| the worker's machine is <state> | The machine is starting, stopping or being replaced at check time. | Usually nothing; look again in an hour. |
| the worker is still running at 22:55 | The service did not stop at 22:00 (a stuck drain), so the housekeeping did not start. | `fly logs`; restart the machine (it will run the housekeeping and stop). |
| the app has N machines / no machine | Someone scaled the app. Exactly one machine may run (a single-instance lock also guards this). | `fly scale count 1 --app <FLY_APP>`, or redeploy. |
| cannot manage the worker: the Fly API answered 401 | The cron's Fly token expired or was revoked. | [rotate-secrets.md](rotate-secrets.md), "Fly tokens", step 2. |
| cannot manage the worker: ... (other) | Fly's API was unreachable. | Check status.flyio.net; nothing to do if it recovers by the next hour. |

No message at all while you expect one? The Worker itself may be failing: Cloudflare dashboard,
the Worker, Logs (a run without `ALERT_WEBHOOK_URL` fails on purpose).

### Data age (not active yet: needs one database addition)

The design also asks for alerts on stale data: no successful facts sync in 2 hours, a failed
run, a call waiting over 30 minutes while the model is not paused, and a model health check
that stopped passing. The cron cannot read that today: the database's data-age function
`api.data_freshness()` is for signed-in users only, and anonymous callers can run no function
at all (one of the closed-door checks). The cron's code for it is built and tested and turns on
when `SUPABASE_URL`, `SUPABASE_ANON_KEY` (Worker vars) and `MONITOR_TOKEN` (Worker secret) are set.

The proposed addition, for a reviewed migration (not applied by this kit):

- `api.monitor_status()`: `security definer`, `set search_path = ''`, owned by `hub_api`,
  executable by `anon` only. Its first statement compares the SHA-256 of the request header
  `x-hub-monitor-token` (from `current_setting('request.headers', true)`) with a hash stored
  in `private.app_flag` (`monitor_token_sha256`, set at provisioning; the token itself is never
  stored) and raises `not_authorised` when it differs or is missing.
- It returns only: `server_time`, `facts_last_ok_at`, `last_failed_run` (lane and time, within
  the last hour), `queue_oldest_waiting_at`, `model_paused`, `model_health_ok_at`. No lead, no
  person, no text.
- `verify.py` then runs with `--allow-anon-function api.monitor_status`, the one reviewed
  exception, and a test checks the function refuses a missing or wrong token.

Alternative with no anonymous function at all: a login role `hub_monitor` that may execute only
that function, with the cron connecting over Postgres. It keeps the rule "anonymous callers run
nothing", at the cost of a database credential in Cloudflare and a Postgres driver in the cron.

## From the worker itself

- The Ops page (admins): failed jobs, delayed calls, the model's pause and health, the last
  sync runs. Look there first for anything about data.
- `fly logs --app <FLY_APP>`: start-up refusals (`hub-worker: refusing to start: ...`, exit
  code 2 = a setting or private file, 3 = the database), model runs (status and token counts
  only), the gate (`hub-model-gate: ...`) and the watchdog (`hub-watchdog: ...`).

## From the platforms (email to the account owner)

- **GitHub**: a failed workflow run (CI or a deploy).
- **Supabase**: disk or resource usage warnings; the Pro plan's usage emails.
- **Fly.io**: billing; a volume nearly full is visible with `fly volumes list --app <FLY_APP>`.
- **Cloudflare**: failed Worker invocations show in the Worker's metrics.

## A burst of lead opens (design 10.1)

The access log records every lead opened. The alert at more than 200 opens an hour by one
person is not built yet; an admin can read the access log on the Admin page meanwhile.
