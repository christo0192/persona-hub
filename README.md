# Persona Hub

Backend for a role-based sales dashboard: a Postgres (Supabase) schema where
database functions are the only door to lead data, and a worker that syncs facts
and analyses call transcripts.

Status: early build. Nothing here is deployed.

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
| `worker/` | The worker process (Python), separate package |
| `.github/workflows/ci.yml` | CI: `db` and `worker` jobs |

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

## Synthetic seed (dev environment)

```powershell
.venv\Scripts\python db/seed/seed.py --database-url <url> --leads 2000 [--domain example.test] [--set-domain]
```

Writes invented people (12 managers, 60 advisors, 3 leadership accounts on the allowlist,
1 admin), about 2,000 leads with lead ids starting `SYN-`, calls, analyses, items, promises,
activity and objection exchanges. Every name says "Synthetic" and every quote is an invented
sentence. It refuses to run on a database that holds any lead not starting with `SYN-`, and
a re-run replaces the previous synthetic rows. Run it with the migration role (a member of
`hub_api`).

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

### Setting up a Supabase project (operator notes)

- API settings: exposed schemas `api` and `app` only; extra search path `extensions`.
- Auth hooks: before-user-created `private.hook_before_user_created`, custom access token
  `private.hook_custom_access_token` (both Postgres functions, as in `config.toml`).
- Rows to set after the first migration (with direct database access):
  `private.app_flag` `allowed_email_domain` (every sign-in is refused while it is null),
  the admin emails in `private.admin_email`, and optionally `require_hd_claim`.
- The worker writes `private` tables through a connection whose role is a member of
  `hub_api` (the migration role is).

## What is built and what is not

Built: all tables of design section 5.1 with keys, check constraints and indexes; roles,
schemas, grants, default privileges and RLS of 5.2; `current_access`, `in_scope`, rate
limits, the access log; the IST date and working-day rules of 5.6; the two sign-in hooks
and role resolution of section 6; the api functions listed above; the tests, the seed, CI.

Not built yet:

- Admin functions for program facts, playbook snippets and the Ops page (`api.admin_*`),
  and a read of `access_log` for the Admin page.
- Export (`access_log` accepts the action `export`; there is no export function).
- Nightly housekeeping in the database (pruning `rate_counter`, `access_log` after 90 days,
  `lead_insight_history` after 30 days); the worker is expected to run it.
- The alert at 200 lead opens an hour (the data is in `access_log`; the check runs outside).
- `card_feedback` and the other Phase 2 tables.
- A database role for the worker with narrower rights than `hub_api`.
- Load test of `list_leads` and `home_counts` at full volume.
