# Persona Hub

Backend for a role-based sales dashboard: a Postgres (Supabase) schema where
database functions are the only door to lead data, and a worker that syncs facts
and analyses call transcripts.

Status: early build. Nothing here is deployed.

## Layout

- `supabase/migrations/` database schema, roles and access functions
- `db/` database tests
- `worker/` the worker process (Python)

## Rules for this repository

- No lead data, transcripts, quotes, people's names or exports. Tests use synthetic data only.
- No secrets. Keys and source table names come from the environment or untracked config files.
