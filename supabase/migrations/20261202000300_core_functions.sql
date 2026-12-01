-- Core helpers (design 5.2 and 5.6), the sign-in hooks (design 6) and the
-- reference-table policies. Created as hub_api; execute is granted only where stated.

set role hub_api;

-- Who is calling, as resolved from the database on every call.
create type private.access_ctx as (
  user_id   uuid,
  email     text,
  person_id bigint,
  app_role  text,
  pod       text
);

create type private.role_resolution as (
  app_role      text,
  person_id     bigint,
  pod           text,
  resolved_from text
);

-- ---------------------------------------------------------------------------
-- Identity
-- ---------------------------------------------------------------------------

-- The signed-in user's id from the request's JWT claims, read the same way Supabase's
-- auth.uid() reads it, so hub_api needs no privileges on schema auth.
create function private.jwt_uid()
returns uuid
language plpgsql
stable
set search_path = ''
as $$
declare
  v_sub    text := nullif(current_setting('request.jwt.claim.sub', true), '');
  v_claims text;
begin
  if v_sub is null then
    v_claims := nullif(current_setting('request.jwt.claims', true), '');
    if v_claims is not null then
      begin
        v_sub := (v_claims::jsonb) ->> 'sub';
      exception when others then
        return null;
      end;
    end if;
  end if;
  if v_sub is null
     or v_sub !~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' then
    return null;
  end if;
  return v_sub::uuid;
end
$$;

-- Role resolution, in order (design 6): a person marked inactive in HR gets nothing;
-- then the fixed admin list; then the leadership allowlist; then the active HR row
-- (manager when level is L4 or L5 or the HR role is Manager, else PA); else none.
-- An email outside the allowed domain always resolves to none.
create function private.resolve_role(p_email text)
returns private.role_resolution
language plpgsql
stable
set search_path = ''
as $$
declare
  v_email  text := lower(btrim(p_email));
  v_domain jsonb;
  v_person private.person%rowtype;
  v_found  boolean;
begin
  select f.value into v_domain from private.app_flag f where f.name = 'allowed_email_domain';

  if v_email is null
     or v_email !~ '^[^@[:space:]]+@[^@[:space:]]+$'
     or v_domain is null
     or jsonb_typeof(v_domain) is distinct from 'string'
     or split_part(v_email, '@', 2) <> lower(v_domain #>> '{}') then
    return row('none', null, null, 'domain')::private.role_resolution;
  end if;

  select * into v_person from private.person p where p.email = v_email;
  v_found := found;

  if v_found and not v_person.is_active then
    return row('none', v_person.person_id, v_person.pod, 'hr_inactive')::private.role_resolution;
  end if;

  if exists (select 1 from private.admin_email a where a.email = v_email) then
    return row('admin', v_person.person_id, v_person.pod, 'admin_list')::private.role_resolution;
  end if;

  if exists (select 1 from private.leadership_allowlist a where a.email = v_email) then
    return row('leadership', v_person.person_id, v_person.pod, 'leadership_allowlist')::private.role_resolution;
  end if;

  if v_found then
    return row(
      case
        when upper(v_person.level) in ('L4', 'L5') or lower(v_person.role_hr) = 'manager' then 'manager'
        else 'pa'
      end,
      v_person.person_id, v_person.pod, 'hr')::private.role_resolution;
  end if;

  return row('none', null, null, 'not_found')::private.role_resolution;
end
$$;

-- The first statement of every api function. Role and active state come from the
-- database on every call, never from the token. Raises not_authorised when there is
-- no signed-in user, no app_user row, the user is disabled by an admin, inactive in
-- HR, or has no role.
create function private.current_access()
returns private.access_ctx
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_uid  uuid := private.jwt_uid();
  v_user private.app_user%rowtype;
  v_role private.role_resolution;
begin
  if v_uid is null then
    raise exception 'not_authorised' using errcode = '42501';
  end if;

  select * into v_user from private.app_user u where u.user_id = v_uid;
  if not found or v_user.disabled_by_admin then
    raise exception 'not_authorised' using errcode = '42501';
  end if;

  v_role := private.resolve_role(v_user.email);
  if v_role.app_role is null or v_role.app_role = 'none' then
    raise exception 'not_authorised' using errcode = '42501';
  end if;

  return row(v_uid, v_user.email, v_role.person_id, v_role.app_role, v_role.pod)::private.access_ctx;
end
$$;

-- Lead scope (design 5.2). Plain SQL so the planner can inline it into list queries.
-- A lead the facts sync has removed (removed_at set, design 4.5) is out of scope for every
-- role, leadership and admin included, so every api function hides it.
create function private.in_scope(p_lead private.lead, v private.access_ctx)
returns boolean
language sql
stable
as $$
  select coalesce(
    (p_lead).removed_at is null
    and ((v).app_role in ('leadership', 'admin')
         or (p_lead).owner_person_id = (v).person_id
         or (p_lead).manager_person_id = (v).person_id),
    false)
$$;

create function private.require_role(v private.access_ctx, p_roles text[])
returns void
language plpgsql
stable
set search_path = ''
as $$
begin
  if v.app_role is null or not (v.app_role = any (p_roles)) then
    raise exception 'not_authorised' using errcode = '42501';
  end if;
end
$$;

-- Writes are refused while the maintenance flag is on (design 9).
create function private.require_writable()
returns void
language plpgsql
stable
set search_path = ''
as $$
begin
  if exists (select 1 from private.app_flag f where f.name = 'maintenance' and f.value = 'true'::jsonb) then
    raise exception 'maintenance' using errcode = '55000';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- Rate limits and the access log
-- ---------------------------------------------------------------------------

-- Counts this call in the current minute, then sums the last 60 minutes; over the
-- limit raises rate_limited. Runs before any work. An action with no configured limit
-- is refused.
create function private.rate_check(v private.access_ctx, p_action text)
returns void
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_limit  integer;
  v_minute timestamptz := date_trunc('minute', now());
  v_total  bigint;
begin
  select l.per_hour into v_limit from private.rate_limit l where l.action = p_action;
  if v_limit is null then
    raise exception 'rate_limited' using errcode = 'PT429', detail = 'no limit configured';
  end if;

  insert into private.rate_counter as rc (user_id, action, minute, n)
  values (v.user_id, p_action, v_minute, 1)
  on conflict (user_id, action, minute) do update set n = rc.n + 1;

  select coalesce(sum(c.n), 0) into v_total
  from private.rate_counter c
  where c.user_id = v.user_id
    and c.action = p_action
    and c.minute > v_minute - interval '60 minutes';

  if v_total > v_limit then
    raise exception 'rate_limited' using errcode = 'PT429';
  end if;
end
$$;

create function private.log_access(
  v private.access_ctx,
  p_action text,
  p_lead_id text,
  p_filters jsonb,
  p_rows integer)
returns void
language sql
volatile
as $$
  insert into private.access_log (user_id, app_role, action, lead_id, filters, rows_returned)
  values ((v).user_id, (v).app_role, p_action, p_lead_id, p_filters, p_rows)
$$;

-- ---------------------------------------------------------------------------
-- "Today", working days and to-do state (design 5.6), computed at read time in IST
-- ---------------------------------------------------------------------------

-- Current time in IST. private.app_flag 'clock_override' (a timestamp string) replaces
-- the clock; it exists for tests and staging and is never set in production.
create function private.now_ist()
returns timestamp
language plpgsql
stable
set search_path = ''
as $$
declare
  v_override jsonb;
begin
  select f.value into v_override from private.app_flag f where f.name = 'clock_override';
  if v_override is not null and jsonb_typeof(v_override) = 'string' then
    return ((v_override #>> '{}')::timestamptz) at time zone 'Asia/Kolkata';
  end if;
  return now() at time zone 'Asia/Kolkata';
end
$$;

create function private.today_ist()
returns date
language sql
stable
as $$
  select private.now_ist()::date
$$;

-- The date n working days after p_day. A day missing from the calendar counts as a
-- working day when it is Monday to Friday.
create function private.add_working_days(p_day date, p_n integer)
returns date
language plpgsql
stable
set search_path = ''
as $$
declare
  v_result date;
begin
  if p_day is null or p_n is null then
    return null;
  end if;
  if p_n < 0 or p_n > 366 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'working days must be 0 to 366';
  end if;
  if p_n = 0 then
    return p_day;
  end if;

  select g.d::date into v_result
  from generate_series((p_day + 1)::timestamp, (p_day + p_n * 7 + 60)::timestamp, interval '1 day') as g (d)
  left join private.work_calendar c on c.day = g.d::date
  where coalesce(c.is_working_day, extract(isodow from g.d) < 6)
  order by g.d
  offset p_n - 1
  limit 1;

  if v_result is null then
    raise exception 'calendar_exhausted' using errcode = '22023';
  end if;
  return v_result;
end
$$;

-- A promise is due on its stated date, else 2 working days after the day it was made.
create function private.promise_due(p_due_on date, p_made_on date)
returns date
language sql
stable
as $$
  select coalesce(p_due_on, private.add_working_days(p_made_on, 2))
$$;

-- The to-do state of a lead, the rank used by the priority sort, and the reason it is
-- in "Calls to make today" (null when it is not). Mirrors the prototype's rules:
-- promise due date, ready to enrol, first call, follow-up date, going quiet after
-- 3 calendar days without a connected call. p_promise_due is the earliest due date of
-- the lead's open, unmarked promises; p_last_connected is the IST date of the last
-- connected call.
create function private.lead_state(
  p_enrolled       boolean,
  p_bucket         text,
  p_stage          text,
  p_attempts       integer,
  p_last_connected date,
  p_followup       date,
  p_recontact      date,
  p_promise_due    date,
  p_today          date)
returns table (state text, state_rank numeric, todo text)
language sql
immutable
as $$
  select s.state,
         case s.state
           when 'overdue' then 0
           when 'due_today' then 0.5
           when 'ready_to_enrol' then 1
           when 'promise_open' then 2
           when 'first_call' then 2.5
           when 'followup_due' then 3
           when 'going_quiet' then 4
           when 'on_track' then 5
           when 'waiting' then 6
           when 'not_interested' then 8
           when 'enrolled' then 9
           else 10
         end::numeric,
         case
           when p_enrolled or p_stage = 'enrolled' or p_bucket not in ('dcd', 'fu', 'int') then null
           when p_stage = 'later' and p_recontact > p_today then null
           when p_last_connected = p_today then null
           when p_promise_due < p_today then 'overdue_promise'
           when p_promise_due = p_today then 'promise_due_today'
           when p_stage = 'rte' then 'ready_to_enrol'
           when p_attempts = 0 then 'new_no_call'
           when p_followup <= p_today then 'followup_due'
           when p_stage <> 'later' and (p_last_connected is null or p_today - p_last_connected >= 3)
             then 'going_quiet'
           else null
         end
  from (
    select case
             when p_enrolled or p_stage = 'enrolled' then 'enrolled'
             when p_bucket = 'ni' then 'not_interested'
             when p_bucket = 'other' then 'other_status'
             when p_promise_due < p_today then 'overdue'
             when p_promise_due = p_today then 'due_today'
             when p_promise_due is not null then 'promise_open'
             when p_stage = 'rte' then 'ready_to_enrol'
             when p_attempts = 0 then 'first_call'
             when p_stage = 'later' then 'waiting'
             when p_followup <= p_today then 'followup_due'
             when p_last_connected is null or p_today - p_last_connected >= 3 then 'going_quiet'
             else 'on_track'
           end as state
  ) as s
$$;

-- ---------------------------------------------------------------------------
-- Input validation helpers
-- ---------------------------------------------------------------------------

-- Opaque keyset cursor: base64 of a small JSON object, without line breaks.
create function private.encode_cursor(p jsonb)
returns text
language sql
immutable
as $$
  select translate(encode(convert_to(p::text, 'UTF8'), 'base64'), E'\n\r', '')
$$;

-- Decodes a cursor and checks it belongs to p_kind; raises invalid_cursor otherwise.
create function private.decode_cursor(p_cursor text, p_kind text)
returns jsonb
language plpgsql
immutable
set search_path = ''
as $$
declare
  v jsonb;
begin
  if p_cursor is null then
    return null;
  end if;
  if length(p_cursor) > 1024 or p_cursor !~ '^[A-Za-z0-9+/=]+$' then
    raise exception 'invalid_cursor' using errcode = '22023';
  end if;
  begin
    v := convert_from(decode(p_cursor, 'base64'), 'UTF8')::jsonb;
  exception when others then
    raise exception 'invalid_cursor' using errcode = '22023';
  end;
  if jsonb_typeof(v) is distinct from 'object' or (v ->> 'kind') is distinct from p_kind then
    raise exception 'invalid_cursor' using errcode = '22023';
  end if;
  return v;
end
$$;

-- A filter value that must be an array of strings (each at most p_max_len characters,
-- at most 200 items). Missing or JSON null gives null; anything else raises invalid_filter.
create function private.filter_text_array(p_filters jsonb, p_key text, p_max_len integer)
returns text[]
language plpgsql
immutable
set search_path = ''
as $$
declare
  v      jsonb := p_filters -> p_key;
  result text[];
begin
  if v is null or jsonb_typeof(v) = 'null' then
    return null;
  end if;
  if jsonb_typeof(v) is distinct from 'array' or jsonb_array_length(v) > 200 then
    raise exception 'invalid_filter' using errcode = '22023', detail = p_key;
  end if;
  if exists (
    select 1 from jsonb_array_elements(v) as e (x)
    where jsonb_typeof(e.x) is distinct from 'string' or length(e.x #>> '{}') > p_max_len
  ) then
    raise exception 'invalid_filter' using errcode = '22023', detail = p_key;
  end if;
  select coalesce(array_agg(e.x order by e.n), '{}'::text[]) into result
  from jsonb_array_elements_text(v) with ordinality as e (x, n);
  return result;
end
$$;

create function private.filter_boolean(p_filters jsonb, p_key text)
returns boolean
language plpgsql
immutable
set search_path = ''
as $$
declare
  v jsonb := p_filters -> p_key;
begin
  if v is null or jsonb_typeof(v) = 'null' then
    return null;
  end if;
  if jsonb_typeof(v) is distinct from 'boolean' then
    raise exception 'invalid_filter' using errcode = '22023', detail = p_key;
  end if;
  return v::text::boolean;
end
$$;

create function private.filter_bigint(p_filters jsonb, p_key text)
returns bigint
language plpgsql
immutable
set search_path = ''
as $$
declare
  v jsonb := p_filters -> p_key;
begin
  if v is null or jsonb_typeof(v) = 'null' then
    return null;
  end if;
  if jsonb_typeof(v) is distinct from 'number' or (v #>> '{}') !~ '^[0-9]{1,18}$' then
    raise exception 'invalid_filter' using errcode = '22023', detail = p_key;
  end if;
  return (v #>> '{}')::bigint;
end
$$;

create function private.filter_text(p_filters jsonb, p_key text, p_max_len integer)
returns text
language plpgsql
immutable
set search_path = ''
as $$
declare
  v jsonb := p_filters -> p_key;
begin
  if v is null or jsonb_typeof(v) = 'null' then
    return null;
  end if;
  if jsonb_typeof(v) is distinct from 'string' or length(v #>> '{}') > p_max_len then
    raise exception 'invalid_filter' using errcode = '22023', detail = p_key;
  end if;
  return v #>> '{}';
end
$$;

create function private.valid_lead_id(p_lead_id text)
returns text
language plpgsql
immutable
set search_path = ''
as $$
begin
  if p_lead_id is null or p_lead_id !~ '^[A-Za-z0-9_-]{1,64}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'lead_id';
  end if;
  return p_lead_id;
end
$$;

-- ---------------------------------------------------------------------------
-- Sign-in hooks (design 6). Called by Supabase Auth as supabase_auth_admin.
-- ---------------------------------------------------------------------------

-- Google's hosted-domain claim, wherever the auth server put it for this user.
create function private.event_hd_claims(p_user jsonb)
returns text[]
language sql
immutable
as $$
  select coalesce(array_agg(distinct lower(h.hd)) filter (where h.hd is not null), '{}'::text[])
  from (
    select p_user #>> '{user_metadata,custom_claims,hd}' as hd
    union all
    select p_user #>> '{user_metadata,hd}'
    union all
    select p_user #>> '{raw_user_meta_data,custom_claims,hd}'
    union all
    select i.identity #>> '{identity_data,custom_claims,hd}'
    from jsonb_array_elements(
           case when jsonb_typeof(p_user -> 'identities') = 'array' then p_user -> 'identities' else '[]'::jsonb end
         ) as i (identity)
    union all
    select i.identity #>> '{identity_data,hd}'
    from jsonb_array_elements(
           case when jsonb_typeof(p_user -> 'identities') = 'array' then p_user -> 'identities' else '[]'::jsonb end
         ) as i (identity)
  ) as h
$$;

-- Before-user-created hook: refuse anyone outside the allowed email domain, with a
-- different hosted-domain claim, or signing in with a provider not on the list.
-- Returns {} to allow, or an error object to refuse.
create function private.hook_before_user_created(event jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_user       jsonb := event -> 'user';
  v_email      text := lower(btrim(event #>> '{user,email}'));
  v_domain     text;
  v_require_hd boolean;
  v_providers  jsonb;
  v_provider   text := coalesce(event #>> '{user,app_metadata,provider}', '');
  v_hd         text[];
  v_refuse     jsonb := jsonb_build_object(
                  'error', jsonb_build_object('http_code', 403, 'message', 'Sign-in is limited to company accounts.'));
begin
  select f.value #>> '{}' into v_domain
  from private.app_flag f where f.name = 'allowed_email_domain' and jsonb_typeof(f.value) = 'string';
  select coalesce((f.value)::text = 'true', false) into v_require_hd
  from private.app_flag f where f.name = 'require_hd_claim';
  select f.value into v_providers from private.app_flag f where f.name = 'signin_providers';

  if v_domain is null or v_domain = '' then
    return v_refuse;
  end if;
  if v_email is null or v_email !~ '^[^@[:space:]]+@[^@[:space:]]+$'
     or split_part(v_email, '@', 2) <> lower(v_domain) then
    return v_refuse;
  end if;
  -- signin_providers: an array of allowed providers. Only an explicit JSON null turns the
  -- provider check off (for the case where the event turns out not to carry it); a
  -- missing row or any other value refuses.
  if v_providers is null
     or (jsonb_typeof(v_providers) is distinct from 'null'
         and (jsonb_typeof(v_providers) is distinct from 'array' or not (v_providers ? v_provider))) then
    return v_refuse;
  end if;

  v_hd := private.event_hd_claims(v_user);
  if exists (select 1 from unnest(v_hd) as h (d) where h.d <> lower(v_domain)) then
    return v_refuse;
  end if;
  if coalesce(v_require_hd, false) and cardinality(v_hd) = 0 then
    return v_refuse;
  end if;

  return '{}'::jsonb;
end
$$;

-- Custom access token hook: resolve the role, record the user, and add app_role and
-- person_id to the token. The claims are for display only; api functions re-read the
-- role from the database on every call. Never raises, so a lookup problem gives role
-- none rather than a failed sign-in.
--
-- A user id stays bound to the first email recorded for it: if the auth email of an
-- existing user later changes, the stored email keeps deciding the role (the change is
-- logged), so an email change can never pick up another person's access. An admin who
-- wants to rebind deletes the app_user row.
create function private.hook_custom_access_token(event jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_claims    jsonb := coalesce(event -> 'claims', '{}'::jsonb);
  v_uid_text  text := event ->> 'user_id';
  v_uid       uuid;
  v_email     text := lower(btrim(coalesce(event #>> '{claims,email}', '')));
  v_method    text := coalesce(event ->> 'authentication_method', '');
  v_role      private.role_resolution;
  v_disabled  boolean := false;
  v_app_role  text;
  v_stored    text;
  v_changed   boolean := false;
begin
  if jsonb_typeof(v_claims) is distinct from 'object' then
    v_claims := '{}'::jsonb;
  end if;

  if v_uid_text is null
     or v_uid_text !~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
     or v_email !~ '^[^@[:space:]]+@[^@[:space:]]+$' then
    return jsonb_build_object('claims', v_claims || jsonb_build_object('app_role', 'none', 'person_id', null));
  end if;
  v_uid := v_uid_text::uuid;

  begin
    select u.email into v_stored from private.app_user u where u.user_id = v_uid;
    if v_stored is not null and v_stored <> v_email then
      v_changed := true;
      v_email := v_stored;
    end if;

    v_role := private.resolve_role(v_email);

    -- A disabled flag follows the email, so deleting and re-creating the auth user does not clear it.
    select coalesce(bool_or(u.disabled_by_admin), false) into v_disabled
    from private.app_user u where u.email = v_email or u.user_id = v_uid;

    delete from private.app_user u where u.email = v_email and u.user_id <> v_uid;

    insert into private.app_user as u
      (user_id, email, person_id, app_role, pod, resolved_from, resolved_at, is_active,
       disabled_by_admin, disabled_at)
    values
      (v_uid, v_email, v_role.person_id, v_role.app_role, v_role.pod, v_role.resolved_from, now(),
       v_role.app_role <> 'none', v_disabled, case when v_disabled then now() end)
    on conflict (user_id) do update set
      email = excluded.email,
      person_id = excluded.person_id,
      app_role = excluded.app_role,
      pod = excluded.pod,
      resolved_from = excluded.resolved_from,
      resolved_at = excluded.resolved_at,
      is_active = excluded.is_active,
      disabled_by_admin = u.disabled_by_admin or excluded.disabled_by_admin,
      disabled_at = coalesce(u.disabled_at, excluded.disabled_at);

    v_app_role := case when v_disabled then 'none' else v_role.app_role end;

    -- Log real sign-ins (not token refreshes), every sign-in that resolves to no role,
    -- and every token whose email differs from the one bound to the user id.
    if v_method <> 'token_refresh' or v_app_role = 'none' or v_changed then
      insert into private.access_log (user_id, app_role, action, filters, rows_returned)
      values (v_uid, v_app_role, 'signin',
              jsonb_build_object('method', v_method, 'resolved_from', v_role.resolved_from,
                                 'disabled', v_disabled, 'email_changed', v_changed),
              0);
    end if;
  exception when others then
    v_app_role := 'none';
    v_role := row('none', null, null, 'not_found')::private.role_resolution;
  end;

  return jsonb_build_object(
    'claims',
    v_claims || jsonb_build_object('app_role', v_app_role, 'person_id', v_role.person_id));
end
$$;

grant execute on function private.hook_before_user_created(jsonb) to supabase_auth_admin;
grant execute on function private.hook_custom_access_token(jsonb) to supabase_auth_admin;

-- ---------------------------------------------------------------------------
-- Reference tables in schema app: readable by active users with a role (review note N1)
-- ---------------------------------------------------------------------------

-- True when the caller would pass private.current_access(). Used inside the policies
-- below; returns false instead of raising so a query by a user without a role sees no rows.
create function app.can_read_reference()
returns boolean
language plpgsql
stable
security definer
set search_path = ''
as $$
begin
  perform private.current_access();
  return true;
exception when others then
  return false;
end
$$;

grant execute on function app.can_read_reference() to authenticated;

create policy persona_read on app.persona
  for select to authenticated
  using ((select app.can_read_reference()));

create policy persona_stat_read on app.persona_stat
  for select to authenticated
  using ((select app.can_read_reference()));

create policy approach_stat_read on app.approach_stat
  for select to authenticated
  using ((select app.can_read_reference()));

create policy program_fact_read on app.program_fact
  for select to authenticated
  using ((select app.can_read_reference()) and (valid_to is null or valid_to > now()) and valid_from <= now());

create policy playbook_snippet_read on app.playbook_snippet
  for select to authenticated
  using ((select app.can_read_reference()) and active);

reset role;
