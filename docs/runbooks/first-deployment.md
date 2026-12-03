# First deployment, end to end

Use this once, when nothing is deployed yet. It takes an afternoon. Do the parts in order: each
one needs the ones before it. Keep one local, private file open as you go: `.env.deploy` at the
repository root (copy `tools/deploy/env.example`). It is gitignored; never commit it.

Already done before this runbook was written: the Supabase project exists and has the schema.
Parts that are already done are marked; check them, do not redo them.

## Part 1. Accounts (the owner creates these; in this order)

1. **GitHub**: the repository exists. In Settings, Environments, create four environments:
   `production-db`, `production-web`, `production-worker`, `production-cron`. For each: turn on
   "Required reviewers" (the owner), and under "Deployment branches" allow `main` only.
2. **Supabase**: the project exists (**free plan**, region Mumbai). Note its project ref (Project
   settings, General) in `.env.deploy` as `SUPABASE_PROJECT_REF`. The free plan has a 500 MB
   database limit: past it the project turns read-only, and since every read of the app writes
   an access-log row and a rate counter, read-only means the app stops. The worker's size watch
   is on by default for that limit (`HUB_DB_SIZE_LIMIT_MB=500`; warnings at 70% and 85%, see
   [alerts.md](alerts.md), "Database size"), unanswered dials are not stored
   (`HUB_FACTS_CALLS_KEEP=talked`), and the access log is kept 90 days
   (`HUB_ACCESS_LOG_KEEP_DAYS`). Check which backups the plan includes and keep the dumps of
   [database-restore.md](database-restore.md) current. On a move to a paid plan, set
   `HUB_DB_SIZE_LIMIT_MB` to its limit.
3. **Google Cloud** (for sign-in): an OAuth client of type "Web application" in the company's
   Google Cloud organisation, consent screen "Internal". Authorised redirect URI:
   `https://<project-ref>.supabase.co/auth/v1/callback`. Put its id and secret in `.env.deploy`.
4. **Google Cloud** (for the data): a service account for this workload only, with read access
   to the transcript dataset and permission to run query jobs in the billing project, nothing
   else. Create one JSON key and keep the file in a private folder, outside the repository.
5. **Fly.io**: an organisation with a payment method. Install `flyctl` on your computer and run
   `fly auth login`.
6. **Cloudflare**: an account. Note the account id (dashboard, right-hand column).
7. **Alert channel**: a Google Chat space webhook (or any https webhook that accepts
   `{"text": "..."}`; an email relay that accepts JSON also works with `ALERT_FORMAT = "json"`).

## Part 2. The database (Supabase)

1. In Supabase, Project settings, Database: copy the "Session pooler" connection string into
   `.env.deploy` as `SUPABASE_DB_URL`, with the real database password in place of the
   placeholder, written as it is (not encoded). Note the pooler host as `SUPABASE_POOLER_HOST`.
2. Fill `SUPABASE_URL`, `SUPABASE_ANON_KEY` (Project settings, API), `ALLOWED_DOMAIN`,
   `ADMIN_EMAILS`, `SITE_URL` (the address the app will have, step 4.4), the Google client id
   and secret. Create a personal access token (Account, Access tokens) for
   `SUPABASE_ACCESS_TOKEN`.
3. Check what is applied (prints nothing secret):
   `.venv\Scripts\python tools/deploy/migrate.py --env-file .env.deploy status`
   Every file should say `applied`. If some say `pending`, apply them with the deploy-db
   workflow (Part 3, step 5) rather than from your computer.
4. Provision, and write the worker's connection strings to a second local file:
   `.venv\Scripts\python tools/deploy/provision.py --env-file .env.deploy --worker-env .env.worker`
   It sets the allowed domain and the admin emails, generates the worker role's password, sets
   it on the role and saves it to `.env.deploy`, and writes `HUB_DATABASE_URL`,
   `HUB_DATABASE_SESSION_URL` and `HUB_LOG_SALT` to `.env.worker`. Nothing secret is shown.
5. Sign-in and API settings: `.venv\Scripts\python tools/deploy/auth_config.py --env-file .env.deploy set`
   It prints the settings afterwards. Check: `db_schema` is `api,app`, both hooks enabled,
   email, phone and anonymous sign-in off, Google on, the site URL right.
6. Closed-door checks: `.venv\Scripts\python tools/deploy/verify.py --env-file .env.deploy`
   Every line must say PASS. Trigger functions (Supabase keeps one of its own in `public`) are
   not counted as executable by anon, because they cannot be called directly.
7. Revoke the personal access token (Account, Access tokens) and empty
   `SUPABASE_ACCESS_TOKEN` in `.env.deploy`. Make a new one the next time you need it.

## Part 3. GitHub settings

1. Repository variables (Settings, Secrets and variables, Actions, Variables):
   `SUPABASE_URL`, `SUPABASE_ANON_KEY` (both public), `FLY_APP` (the Fly app name you choose
   in Part 4, e.g. `persona-hub-worker`; it must be unique on Fly),
   `CLOUDFLARE_PAGES_PROJECT` (the Pages project name of Part 5).
2. Environment `production-db`, secrets: `SUPABASE_DB_URL` (as in `.env.deploy`),
   `SUPABASE_PROJECT_REF`.
3. Environment `production-worker`, secret `FLY_API_TOKEN`: after Part 4 step 1, run
   `fly tokens create deploy --app <FLY_APP> --expiry 2160h` and paste the output straight
   into the secret field (it is shown once; do not save it elsewhere).
4. Environments `production-web` and `production-cron`, secrets `CLOUDFLARE_API_TOKEN` and
   `CLOUDFLARE_ACCOUNT_ID`: Cloudflare dashboard, My Profile, API Tokens, "Create custom
   token" with the account permissions "Cloudflare Pages: Edit" and "Workers Scripts: Edit",
   for this account only. One token in both environments is fine; two are tighter.
5. Run the **deploy-db** workflow once with `action = up`. Its rehearsal job runs every
   migration up, down and up on a scratch database; approve the `apply` job; it lists pending
   migrations (none, if step 2.3 said all applied) and runs the closed-door checks.

## Part 4. The worker (Fly)

1. Create the app and its volume (from any folder):
   `fly apps create <FLY_APP>` and
   `fly volumes create hub_data --app <FLY_APP> --region sin --size 1`
   (answer yes to the single-volume warning: there is exactly one machine.)
2. Add the BigQuery key and source names to `.env.worker`, without showing the key. In
   PowerShell, from the repository root:
   ```powershell
   $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes("<path to the key file>"))
   Add-Content .env.worker "HUB_BQ_KEY_JSON_B64=$b64"; Remove-Variable b64
   Add-Content .env.worker "HUB_BQ_PROJECT=<billing project>"
   Add-Content .env.worker "HUB_BQ_TRANSCRIPT_TABLE=<project.dataset.table>"
   ```
3. Give the worker its secrets: `Get-Content .env.worker | fly secrets import --app <FLY_APP> --stage`
   (`fly secrets list --app <FLY_APP>` shows names and dates only.)
4. Run the **deploy-worker** workflow and approve it. It builds the image, runs the selftest
   inside it, pushes it and deploys one machine. The machine starts in **hold** because the
   volume has no private content yet; that is expected.
5. Upload the private content (the real prompt, taxonomy, persona rules, status map, word
   lists, summary terms and source description, from your safe copy):
   `fly ssh sftp shell --app <FLY_APP>`, then for each file `put <local file> /data/private/<file name>`,
   then `exit`. The entrypoint gives the files to the worker's user at the next start.
6. Log the model CLI in: [model-cli-login.md](model-cli-login.md), steps 1 to 5.
7. Before the first scheduled run, in `fly ssh console --app <FLY_APP>`: run the worker's
   start-up check and the data checks and facts backfill that the README's worker section
   lists, each through `hub-run` (it runs them as the worker's user with the worker's
   settings), for example `hub-run python -m hub_worker --check` (prints "settings, private
   content and the database are fine"; its `sources:` line ends with `calls kept: talked`).
   The facts backfill is the biggest write the database will see: each batch is a facts run that
   measures the size at its end and prints nothing about it, so after it check the Ops page's
   "Database size" card (or the last facts `sync_run` row's `db_size`) before going on; if it is
   already over 70%, follow [alerts.md](alerts.md), "Database size", before the first scheduled
   run. Then `exit`.
8. Restart: `fly machine restart <machine id> --app <FLY_APP>` (the machine id is in `fly status`).
9. Check, in `fly ssh console --app <FLY_APP>`: `/usr/local/lib/hub-model/selftest.sh`
   (every line PASS), then `exit`. `fly checks list --app <FLY_APP>` shows `healthz` passing
   during working hours; note whether its output shows the JSON body of `/healthz` (the cron's
   data-age alerts need it: [alerts.md](alerts.md), "Data age"). `fly ips list --app <FLY_APP>` must be empty (no public address); if
   it lists any, release them with `fly ips release <address> --app <FLY_APP>`.

## Part 5. The web app (Cloudflare Pages)

1. Cloudflare dashboard, Workers & Pages, Create, Pages, "Upload assets" (direct upload):
   name it as `CLOUDFLARE_PAGES_PROJECT`, upload any small file to create it, production
   branch `main`.
2. Run the **deploy-web** workflow and approve it. It builds with the public Supabase URL and
   anon key, checks the security headers and deploys.
3. Optional custom domain: the Pages project, Custom domains. Then put that address in
   `SITE_URL` and run `auth_config.py ... set` again (Part 2 step 5, with a new token).
4. Open the site, sign in with a company Google account listed in `ADMIN_EMAILS`. In the
   browser's developer tools, Console: no "Content Security Policy" errors.

## Part 6. The cron (Cloudflare Worker)

1. Run the **deploy-cron** workflow and approve it.
2. Give the Worker its two secrets, from `deploy/cloudflare/cron` (run `npm ci` there once,
   then `npx wrangler login`):
   - `fly tokens create deploy --app <FLY_APP> --expiry 2160h`, copy it, then
     `npx wrangler secret put FLY_API_TOKEN` and paste it at the prompt.
   - `npx wrangler secret put ALERT_WEBHOOK_URL` and paste the webhook URL.
3. Cloudflare dashboard, the Worker `persona-hub-cron`, Settings, Triggers: exactly one cron
   trigger, `25,35 2-17 * * *` (UTC). It uses one of the account's cron triggers (the free plan
   has only a few for all its Workers, so one must be free before step 1). It fires at :25 and
   :35 of each hour from 07:55 to 23:05 IST; the Worker runs its task only at 07:55, at :05 from
   08:05 to 21:05 and at 22:55 IST, and the other runs do nothing (in the Worker's logs they say
   "no task at this time"). On the next :05 (IST) during working hours nothing should arrive
   when all is well.
   To see an alert once, stop the machine (`fly machine stop --app <FLY_APP>`) during working
   hours: within the hour an alert says it was stopped and has been started.

## Part 7. Done

Run [deploy-checklist.md](deploy-checklist.md) "After a deploy" once for all four parts. Keep
`.env.deploy`, `.env.worker` and the key file in a private, backed-up place; delete
`.env.worker` from the repository folder when you are sure the Fly secrets are right.
