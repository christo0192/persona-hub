-- Admin functions, first subset (design 5.2): leadership allowlist, disable and enable a
-- user, unmatched owners, owner aliases, work calendar. Same rules as every api function.
-- Role admin for all of them; the allowlist is also open to leadership.
-- Every call is written to private.access_log with action 'admin'.

set role hub_api;

create function api.admin_list_leadership()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v     private.access_ctx;
  v_out jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);

  select coalesce(jsonb_agg(jsonb_build_object(
           'email', a.email, 'added_by', a.added_by, 'added_at', a.added_at, 'note', a.note)
         order by a.email), '[]'::jsonb)
  into v_out
  from private.leadership_allowlist a;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_list_leadership'), jsonb_array_length(v_out));
  return v_out;
end
$$;

create function api.admin_add_leadership(p_email text, p_note text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_email  text;
  v_domain text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);
  perform private.require_writable();

  v_email := lower(btrim(p_email));
  select f.value #>> '{}' into v_domain
  from private.app_flag f where f.name = 'allowed_email_domain' and jsonb_typeof(f.value) = 'string';
  if v_email is null or v_email !~ '^[^@[:space:]]+@[^@[:space:]]+$' or length(v_email) > 254
     or v_domain is null or split_part(v_email, '@', 2) <> lower(v_domain) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'email';
  end if;
  if p_note is not null and length(p_note) > 500 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'note';
  end if;

  insert into private.leadership_allowlist (email, added_by, added_at, note)
  values (v_email, v.email, now(), p_note)
  on conflict (email) do update set note = coalesce(excluded.note, private.leadership_allowlist.note);

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_add_leadership', 'email', v_email), 1);
  return jsonb_build_object('ok', true, 'email', v_email);
end
$$;

create function api.admin_remove_leadership(p_email text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_email text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);
  perform private.require_writable();

  v_email := lower(btrim(p_email));
  if v_email is null or length(v_email) > 254 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'email';
  end if;

  delete from private.leadership_allowlist a where a.email = v_email;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_remove_leadership', 'email', v_email), 1);
  return jsonb_build_object('ok', true, 'email', v_email);
end
$$;

-- Disable (or enable again) a signed-in user. Takes effect on that user's next call.
-- An admin cannot change their own access.
create function api.admin_set_user_disabled(p_email text, p_disabled boolean)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_email text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);
  perform private.require_writable();

  v_email := lower(btrim(p_email));
  if v_email is null or length(v_email) > 254 or p_disabled is null then
    raise exception 'invalid_argument' using errcode = '22023';
  end if;
  if v_email = v.email then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'cannot change your own access';
  end if;

  update private.app_user u
  set disabled_by_admin = p_disabled,
      disabled_at = case when p_disabled then coalesce(u.disabled_at, now()) end,
      disabled_by = case when p_disabled then v.user_id end
  where u.email = v_email;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_set_user_disabled', 'email', v_email, 'disabled', p_disabled), 1);
  return jsonb_build_object('ok', true, 'email', v_email, 'disabled', p_disabled);
end
$$;

-- Lead owners that match nobody in HR (their leads are leadership and admin only), and
-- owners in HR with no manager (their leads are seen by the owner and leadership).
create function api.admin_unmatched_owners()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_out   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);

  select jsonb_build_object(
    'unmatched', coalesce((
      select jsonb_agg(jsonb_build_object('owner_name_raw', u.owner_name_raw, 'leads', u.n)
                       order by u.n desc, u.owner_name_raw)
      from (
        select l.owner_name_raw, count(*) as n
        from private.lead l
        where l.owner_person_id is null
          and l.removed_at is null  -- a removed lead is out of the app (private.in_scope)
        group by l.owner_name_raw
        order by count(*) desc, l.owner_name_raw
        limit 500
      ) as u), '[]'::jsonb),
    'no_manager', coalesce((
      select jsonb_agg(jsonb_build_object('person_id', m.person_id, 'name', m.name, 'email', m.email, 'leads', m.n)
                       order by m.n desc, m.name)
      from (
        select p.person_id, p.name, p.email, count(*) as n
        from private.lead l
        join private.person p on p.person_id = l.owner_person_id
        where l.manager_person_id is null
          and l.removed_at is null
        group by p.person_id, p.name, p.email
        order by count(*) desc, p.name
        limit 500
      ) as m), '[]'::jsonb))
  into v_out;

  perform private.log_access(v, 'admin', null, jsonb_build_object('fn', 'admin_unmatched_owners'),
    jsonb_array_length(v_out -> 'unmatched') + jsonb_array_length(v_out -> 'no_manager'));
  return v_out;
end
$$;

-- Map an owner name (or Salesforce owner id) to a person. The leads move at the next
-- facts sync, which recomputes owner_person_id from the aliases.
create function api.admin_add_owner_alias(p_alias text, p_person_id bigint)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_alias text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);
  perform private.require_writable();

  v_alias := btrim(p_alias);
  if v_alias is null or length(v_alias) < 1 or length(v_alias) > 200 or p_person_id is null then
    raise exception 'invalid_argument' using errcode = '22023';
  end if;
  if not exists (select 1 from private.person p where p.person_id = p_person_id) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  insert into private.owner_alias as a (alias, person_id, source, updated_at)
  values (v_alias, p_person_id, 'manual', now())
  on conflict (alias) do update
    set person_id = excluded.person_id, source = 'manual', updated_at = excluded.updated_at;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_add_owner_alias', 'alias', v_alias, 'person_id', p_person_id), 1);
  return jsonb_build_object('ok', true, 'alias', v_alias, 'person_id', p_person_id);
end
$$;

-- Mark a day as a working day or not (holidays, working Saturdays).
create function api.admin_set_work_day(p_day date, p_is_working boolean, p_note text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v private.access_ctx;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);
  perform private.require_writable();

  if p_day is null or p_is_working is null or p_day < date '2020-01-01' or p_day > date '2040-12-31' then
    raise exception 'invalid_argument' using errcode = '22023';
  end if;
  if p_note is not null and length(p_note) > 200 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'note';
  end if;

  insert into private.work_calendar as c (day, is_working_day, note)
  values (p_day, p_is_working, p_note)
  on conflict (day) do update set is_working_day = excluded.is_working_day, note = excluded.note;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_set_work_day', 'day', p_day, 'is_working', p_is_working), 1);
  return jsonb_build_object('ok', true, 'day', p_day, 'is_working', p_is_working);
end
$$;

revoke execute on all functions in schema api from public, anon, service_role;
grant execute on all functions in schema api to authenticated;

reset role;
