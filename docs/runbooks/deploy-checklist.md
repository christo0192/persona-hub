# Deploy checklist

Use for every deploy of any part. Tick each line.

## Before

1. The change is merged to `main`; the CI run on `main` is green (all jobs, including
   `worker-image` and the web job's CSP run).
2. It is inside working hours (08:00 to 22:00 IST), not within 10 minutes of a facts sync time
   (`HUB_FACTS_AT` in `deploy/fly/fly.toml`; unset: every full hour), and someone can watch for an
   hour after.
3. Database change? Follow [production-migration.md](production-migration.md) first (dump, then
   deploy-db), before the app or worker that needs it.
4. Model CLI version change (`deploy/worker/codex/` and `CODEX_VERSION` in the Dockerfile)?
   Only after the owner's quality sample passed on the new version (design 7.9).
5. No secret in the diff: `git diff origin/main~1 -- . ':!*.lock' ':!*lock.json'` shows no
   keys, passwords, project refs or real names.

## Deploy (Actions tab, Run workflow on `main`, approve the environment)

| Part | Workflow | Approve environment |
|---|---|---|
| Database | deploy-db (`action = up`) | production-db |
| Worker | deploy-worker | production-worker |
| Web app | deploy-web | production-web |
| Cron | deploy-cron | production-cron |

## After

1. The workflow is green, and its own checks passed (deploy-db: every closed-door check PASS;
   deploy-worker: the selftest; deploy-web: the header check).
2. Worker: `fly status --app <FLY_APP>` shows one machine `started`;
   `fly checks list --app <FLY_APP>` shows `healthz` passing (allow 2 minutes);
   `fly logs --app <FLY_APP>` shows the loops starting and no "refusing to start".
3. Web app: sign in, open Home, Leads and a lead. Browser console: no errors, no "Content
   Security Policy" lines. Response headers of the page include `content-security-policy`.
4. Ops page: syncs running, the model health line healthy (after up to 15 minutes).
5. No alert in the next hour.
6. Monitor (after a cron deploy, or any time no start or alert came): after the next :25 or :35
   past the hour, `.venv\Scripts\python tools/deploy/monitor_schedule.py --env-file .env.deploy show`
   ends with "called and answered 200" (alerts.md, "The monitor's schedule").

## If something is wrong

- Worker: redeploy the previous image: `fly releases --app <FLY_APP> --image` shows the image
  of each release; `fly deploy --config deploy/fly/fly.toml --app <FLY_APP> --image <previous image>`.
- Web app: Cloudflare dashboard, the Pages project, Deployments, the previous one, "Rollback".
- Cron: Cloudflare dashboard, the Worker, Deployments, the previous version, "Rollback".
- Database: [production-migration.md](production-migration.md), "Roll back".
