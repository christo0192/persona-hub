# Runbooks

Plain steps for deploying and running Persona Hub. Each runbook starts with when to use it and
ends with how to know it worked. Never paste a secret into a terminal command, a chat, an issue
or a commit: secrets go from a local file straight into the place that keeps them.

| Runbook | Use it when |
|---|---|
| [first-deployment.md](first-deployment.md) | Nothing is deployed yet: accounts, settings and the order to do things in |
| [deploy-checklist.md](deploy-checklist.md) | Before and after any deploy |
| [production-migration.md](production-migration.md) | A change under `supabase/migrations/` must reach the hosted database |
| [model-cli-login.md](model-cli-login.md) | The model CLI on the worker must be logged in, or logged in again |
| [model-subscription-locked.md](model-subscription-locked.md) | Analysis stopped because the model subscription hit a limit or was locked |
| [alerts.md](alerts.md) | An alert arrived, or you want to know which alerts exist; no alert or start came and the database may be down ("The monitor's schedule"); the database is getting close to the free plan's size limit ("Database size") |
| [teams.md](teams.md) | Teams should come from the pod mapping, or back from it: set up the mapping, decide pod leaders, read the preview, flip, roll back, and what each Teams message means |
| [rotate-secrets.md](rotate-secrets.md) | A secret is due for rotation (every 90 days) or may have leaked |
| [database-restore.md](database-restore.md) | Data in the hosted database was lost or damaged |
| [quality-gate.md](quality-gate.md) | Before launch: measure what the production reading changes (the quality gate), over several nights |
| [archive.md](archive.md) | The nightly mirror of finished analysis to the warehouse archive is to be provisioned, switched on, or has failed; the writer key is due for rotation |

## What runs where

| Part | Where | Deployed by |
|---|---|---|
| Database (schema, functions, sign-in hooks) | Supabase project, Mumbai, free plan (500 MB database limit) | `.github/workflows/deploy-db.yml` (`tools/deploy/migrate.py`) |
| Web app (static files) | Cloudflare Pages | `.github/workflows/deploy-web.yml` |
| Worker (sync and analysis, one long-running process) | One Fly machine, region `sin`, with a volume | `.github/workflows/deploy-worker.yml` (`deploy/worker/Dockerfile`, `deploy/fly/fly.toml`) |
| Monitor (starts the worker, checks it, sends alerts) | Cloudflare Worker with no cron trigger, answering only `POST /run` with a bearer token; the Worker picks the task from its own clock | `.github/workflows/deploy-cron.yml` (`deploy/cloudflare/cron/`) |
| The monitor's schedule (calls `POST /run` at `25,35 2-17 * * *` UTC) | The database: pg_cron job `persona-hub-monitor` through pg_net; the address and token in the Vault. Database down or paused: no call, no start, no check and no alert | `tools/deploy/monitor_schedule.py set` |

All four workflows are started by hand (Actions tab, the workflow, "Run workflow" on `main`) and
wait for an approval on their GitHub environment.

## Where each secret lives

| Secret | Kept in | Used by |
|---|---|---|
| Database password of the migration role | GitHub environment `production-db` (inside `SUPABASE_DB_URL`); your local `.env.deploy` | deploy-db, the tools |
| Worker role password, worker connection strings, log salt | Fly secrets; your local `.env.deploy` and `.env.worker` | the worker |
| BigQuery service-account key | Fly secret `HUB_BQ_KEY_JSON_B64` | the worker (as a file only it can read) |
| Archive writer key (optional, when not the read key) | Fly secret `HUB_BQ_ARCHIVE_KEY_JSON_B64` | the worker's nightly archive step (as a file only it can read) |
| Model CLI login | The Fly volume, `/data/codex`, readable by the CLI's own user only | the model CLI |
| Private prompt, taxonomy, rules, word lists | The Fly volume, `/data/private`, readable by the worker only; your own safe copy | the worker |
| Fly token for deploys | GitHub environment `production-worker` | deploy-worker |
| Fly token for the monitor | Cloudflare Worker secret `FLY_API_TOKEN` | the monitor |
| Alert webhook URL (not set yet: until then `ALERTS = "log"` and nobody is notified; alerts.md, "Until the webhook is set") | Cloudflare Worker secret `ALERT_WEBHOOK_URL` | the monitor |
| Monitor run token | Cloudflare Worker secret `RUN_TOKEN`; the database's Vault (`persona_hub_monitor_token`); your local `.env.deploy` (`MONITOR_RUN_TOKEN`) | the database's scheduler, to call the monitor; the monitor, to check the call |
| Cloudflare API token and account id | GitHub environments `production-web` and `production-cron` | deploy-web, deploy-cron |
| Supabase personal access token | Your local `.env.deploy` only, while setting up | `tools/deploy/auth_config.py` |
| Google sign-in client secret | Supabase Auth settings (set by `auth_config.py`) | Supabase |

Public by design (repository variables, in the browser): the Supabase URL and anon key.

## The tools

All in `tools/deploy/`, run from the repository root with the project's Python
(`.venv\Scripts\python`), each reading an env file named on the command line (copy
`tools/deploy/env.example` to `.env.deploy`; every `.env.*` file is gitignored):

| Tool | Does |
|---|---|
| `migrate.py` | `status`, `up [--dry-run] [--maintenance]`, `down --confirm <version>`; one transaction; refuses a connection string that does not name the project ref |
| `provision.py` | allowed domain, admin emails, worker role password (generated, never printed), the worker's connection strings and log salt into a local file |
| `auth_config.py` | `show` / `set` the API's exposed schemas and the sign-in settings through the Management API |
| `monitor_schedule.py` | `set [--dry-run] [--rotate-token]` / `show` / `remove [--dry-run]` the monitor's schedule in the database: pg_cron and pg_net, the address and run token in the Vault (the token generated, never printed), both extensions closed to `anon` and `authenticated` apart from pg_net's platform defaults (counted on one line, recorded in alerts.md); refuses when the catalog lacks what it needs or the scheduler is not on UTC |
| `verify.py` | the closed-door checks (anonymous callers cannot run any function, row-level security everywhere, unsigned requests refused, schemas `private`, `public`, `net`, `cron`, `vault` and `extensions` not exposed, an `rpc` call into `net` refused, `anon` and `authenticated` reach nothing of pg_cron, pg_net or the Vault apart from pg_net's platform defaults, accepted only when the API refuses `net` in the same run); trigger functions are not counted, because they cannot be called directly |
| `dump.py` | the dump before a production migration |
| `reclaim.py` | `--check` / `--yes [--tables a,b]`: gives freed space back to the database: rebuilds the indexes (`REINDEX INDEX`) and rewrites the tables of `private` (`VACUUM (FULL, ANALYZE)`), smallest copy first, each only when the database has room for its copy; by hand at night with the worker on hold (alerts.md, "Database size") |
| `rehearse.py` | CI only: up, down, up on a scratch database |
