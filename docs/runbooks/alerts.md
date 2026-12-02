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
| `facts_stale`: no successful facts sync for N minutes | In working hours, with a facts source configured, no facts run succeeded within `HUB_HEALTH_FACTS_MAX_AGE_S` (2 hours; counted from the day's start, so the night does not count). | Ops page, the facts runs: the error of the last failed run. A query error (a renamed column, a refused query, the day's BigQuery cap) needs a fix or waits for the next day; a network error usually clears by itself. |
| `queue_waiting`: a call has waited N minutes for analysis while the model is not paused | The oldest waiting job is older than `HUB_HEALTH_QUEUE_MAX_WAIT_S` (30 minutes) and claiming is not paused. | Ops page: failed and delayed jobs; `fly logs` for the job runner. |
| `model_health_failing`: the model health check is failing: <status> | The last model health record is not `ok` (`auth`: log the CLI in again, [model-cli-login.md](model-cli-login.md); `limited`: [model-subscription-locked.md](model-subscription-locked.md)). | As the status says. |
| `monitor_stale`: the worker could not read its status for N minutes | The minute's reading failed (usually the database). | `fly logs`; Supabase status. |

A paused model is information, not a failure (`info: ["model_paused"]` with
`model_paused_until`); the alert adds "(information) the model is paused until ..." when it is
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
