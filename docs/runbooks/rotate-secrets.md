# Rotating secrets

Rotate every secret below every 90 days (design 9), and at once when one may have leaked
(shown on screen, pasted somewhere, a laptop lost, a person with access left). For each:
make the new one, put it where it is used, check, then remove the old one. Never paste a secret
into a command line; the steps read them from files or prompts.

## Worker database password (role `hub_worker`)

1. `.venv\Scripts\python tools/deploy/provision.py --env-file .env.deploy --worker-env .env.worker --rotate-worker-password`
   It makes a new password, saves it to `.env.deploy`, sets it on the role, and rewrites the
   two connection strings in `.env.worker` (the log salt is kept). From this moment the worker's
   old connection strings stop working for new connections.
2. At once: `Get-Content .env.worker | fly secrets import --app <FLY_APP>` (this restarts the
   machine with the new strings).
3. Check: `fly logs --app <FLY_APP>` shows no "cannot be reached"; the Ops page updates.

## Migration role password (the project's `postgres` user)

1. Supabase dashboard, Project settings, Database, Reset database password. Copy it into
   `SUPABASE_DB_URL` in `.env.deploy` (written as it is).
2. GitHub, environment `production-db`, update the secret `SUPABASE_DB_URL` with the same string.
3. Check: `.venv\Scripts\python tools/deploy/migrate.py --env-file .env.deploy status`

## Log salt (`HUB_LOG_SALT`)

Changing it changes the hashed ids in new log lines (old lines can no longer be matched to new
ones), so only on a leak: delete the `HUB_LOG_SALT` line from `.env.worker`, run
`.venv\Scripts\python tools/deploy/provision.py --env-file .env.deploy --worker-env .env.worker`
(it writes a new random salt and keeps the password), and import as above.

## BigQuery service-account key

1. Google Cloud console, the service account, Keys, Add key (JSON). Save the file privately.
2. Replace the `HUB_BQ_KEY_JSON_B64=` line of `.env.worker` with the new key (first-deployment
   Part 4 step 2) and `Get-Content .env.worker | fly secrets import --app <FLY_APP>`.
3. After the next poll (5 minutes) works, delete the old key in the console.

## Model CLI login

Log out and in again: `fly ssh console`, `hub-codex-login logout`, then
[model-cli-login.md](model-cli-login.md). Also do this when the subscription's password changed.

## Fly tokens

1. Deploy token (GitHub `production-worker`, secret `FLY_API_TOKEN`):
   `fly tokens create deploy --app <FLY_APP> --expiry 2160h`, paste into the secret.
2. Cron token (Cloudflare Worker secret `FLY_API_TOKEN`): make another the same way and, from
   `deploy/cloudflare/cron`, `npx wrangler secret put FLY_API_TOKEN`.
3. `fly tokens list --app <FLY_APP>` and revoke the old ones: `fly tokens revoke <token id>`.

## Cloudflare API token

Cloudflare, My Profile, API Tokens: "Roll" the token, then update `CLOUDFLARE_API_TOKEN` in the
GitHub environments `production-web` and `production-cron`. Run deploy-cron to check.

## Alert webhook URL

Make a new webhook in the chat space, `npx wrangler secret put ALERT_WEBHOOK_URL` from
`deploy/cloudflare/cron`, then delete the old webhook. Check with the "stop the machine" test of
first-deployment Part 6 step 7.

## Monitor run token (`MONITOR_RUN_TOKEN`, the Worker secret `RUN_TOKEN`)

The database's scheduler sends it to the monitor Worker's `POST /run`; it is kept in the
database's Vault, the Worker secret `RUN_TOKEN` and `.env.deploy`. Do both steps within a few
minutes, not at :25 or :35 past the hour: in between, the Worker answers 401 and runs nothing.

1. `.venv\Scripts\python tools/deploy/monitor_schedule.py --env-file .env.deploy set --rotate-token`
   It makes a new token, saves it to `.env.deploy` and puts it in the Vault (prints
   "vault: token rotated", never the token).
2. From `deploy/cloudflare/cron`, in PowerShell:
   `(Select-String -Path ..\..\..\.env.deploy -Pattern '^MONITOR_RUN_TOKEN=').Line.Substring(18) | npx wrangler secret put RUN_TOKEN`
3. Check after the next :25 or :35: `monitor_schedule.py --env-file .env.deploy show` ends with
   "called and answered 200".

## Google sign-in client secret

Google Cloud console, the OAuth client, add a new secret. Put it in `.env.deploy`, make a
Supabase personal access token, run `tools/deploy/auth_config.py --env-file .env.deploy set`,
sign in once to check, delete the old secret in Google Cloud, revoke the access token.

## Supabase anon key

Public by design, but if the project's API keys are rotated: update the repository variable
`SUPABASE_ANON_KEY`, run deploy-web, and update `.env.deploy`.

## Supabase personal access token

Make one only when needed for `auth_config.py`, revoke it right after. Nothing else uses it.
