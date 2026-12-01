-- TEST ONLY. Never apply this to a Supabase project.
--
-- Emulates the parts of a Supabase database the migrations rely on, so the migrations
-- can be tested against a plain Postgres 17:
--   roles anon, authenticated, service_role, authenticator, supabase_auth_admin;
--   schema auth with auth.uid(), auth.role(), auth.jwt() reading request.jwt.claims the
--   way Supabase does, and a minimal auth.users;
--   schema extensions;
--   hub_test_migrator, a non-superuser with CREATEROLE standing in for Supabase's
--   postgres role, so permission mistakes in the migrations show up in tests.
--
-- Roles are cluster-wide, so every statement here is safe to run more than once.
-- Run as a superuser, once per test database.

do $$
begin
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'anon') then
    create role anon nologin noinherit;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'authenticated') then
    create role authenticated nologin noinherit;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    create role service_role nologin noinherit bypassrls;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'authenticator') then
    create role authenticator login noinherit;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'supabase_auth_admin') then
    create role supabase_auth_admin login noinherit createrole;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'hub_test_migrator') then
    create role hub_test_migrator nologin createrole inherit;
  end if;
end
$$;

grant anon, authenticated, service_role to authenticator;

-- schema extensions, as on Supabase
create schema if not exists extensions;
grant usage on schema extensions to public;
grant usage, create on schema extensions to hub_test_migrator;

-- schema auth, as on Supabase (only what the tests need)
create schema if not exists auth authorization supabase_auth_admin;
grant usage on schema auth to anon, authenticated, service_role;

create table if not exists auth.users (
  id                 uuid primary key,
  email              text,
  raw_app_meta_data  jsonb not null default '{}'::jsonb,
  raw_user_meta_data jsonb not null default '{}'::jsonb,
  created_at         timestamptz not null default now()
);
alter table auth.users owner to supabase_auth_admin;

create or replace function auth.uid()
returns uuid
language sql
stable
as $$
  select coalesce(
    nullif(current_setting('request.jwt.claim.sub', true), ''),
    (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub')
  )::uuid
$$;

create or replace function auth.role()
returns text
language sql
stable
as $$
  select coalesce(
    nullif(current_setting('request.jwt.claim.role', true), ''),
    (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'role')
  )::text
$$;

create or replace function auth.jwt()
returns jsonb
language sql
stable
as $$
  select coalesce(
    nullif(current_setting('request.jwt.claim', true), ''),
    nullif(current_setting('request.jwt.claims', true), '')
  )::jsonb
$$;

alter function auth.uid() owner to supabase_auth_admin;
alter function auth.role() owner to supabase_auth_admin;
alter function auth.jwt() owner to supabase_auth_admin;
grant execute on function auth.uid(), auth.role(), auth.jwt() to anon, authenticated, service_role;

-- The harness also runs, per database:
--   grant create on database <test database> to hub_test_migrator;
-- so the migrator may create schemas and trusted extensions there, as Supabase's
-- postgres role can.
