-- Down for 20261202000100_roles_schemas.sql
-- The pg_trgm extension is left in place: other objects in the project may use it.

drop schema if exists app;
drop schema if exists api;
drop schema if exists private;

-- Removes what is left for hub_api in this database: its default privileges and the
-- grant on schema extensions.
drop owned by hub_api;

-- The role is cluster-wide. It is dropped only when nothing in another database still
-- depends on it.
do $$
begin
  drop role if exists hub_api;
exception when dependent_objects_still_exist then
  raise notice 'hub_api still owns objects in another database; role kept';
end
$$;
