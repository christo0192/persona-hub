-- Roles, schemas and default privileges.
--
-- private : every table about a lead, people, logs, counters and flags. Not exposed by the API.
-- api     : the only door to lead data. Security-definer functions owned by hub_api.
-- app     : reference tables with no lead-level text, readable by active signed-in users.
--
-- hub_api is NOLOGIN, not a superuser, and owns everything created below. The role that
-- runs migrations is granted membership so it can create objects as hub_api.

create extension if not exists pg_trgm with schema extensions;

do $$
begin
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'hub_api') then
    create role hub_api nologin nosuperuser nocreatedb nocreaterole noinherit noreplication nobypassrls;
  end if;
  -- A pre-existing hub_api must have exactly these powers; refuse to continue otherwise.
  if exists (
    select 1 from pg_catalog.pg_roles r
    where r.rolname = 'hub_api'
      and (r.rolsuper or r.rolcanlogin or r.rolcreatedb or r.rolcreaterole
           or r.rolreplication or r.rolbypassrls)
  ) then
    raise exception 'role hub_api exists with more powers than NOLOGIN; fix it before migrating';
  end if;
end
$$;

grant hub_api to current_user;

-- Trigram operator classes live in schema extensions.
grant usage on schema extensions to hub_api;

create schema private authorization hub_api;
create schema api authorization hub_api;
create schema app authorization hub_api;

revoke all on schema private from public, anon, authenticated, service_role;
revoke all on schema api from public, anon, authenticated, service_role;
revoke all on schema app from public, anon, authenticated, service_role;

-- Signed-in users may call api functions and read app reference tables (through RLS).
grant usage on schema api to authenticated;
grant usage on schema app to authenticated;

-- Supabase Auth calls the two sign-in hooks in schema private as supabase_auth_admin.
grant usage on schema private to supabase_auth_admin;

-- New functions created by hub_api start with no execute for anyone (Postgres would
-- otherwise grant execute to public); every grant below and in later files is explicit.
-- Tables and sequences carry no default grants for hub_api, so they start private too.
alter default privileges for role hub_api revoke execute on functions from public;
