-- Down for 20261225003200_lead_load: drops the load functions, the erasure trigger and the request
-- table (its rows go with them), the two rate-limit actions and their counters, the flag
-- lead_load_roles and the worker's status row; puts back private.retention_scan of
-- 20261224003100 (no keep reason `loaded`: leads already loaded are ordinary stored leads from
-- then on), the earlier rate-limit check and api.admin_access_log's action list. The access-log
-- check goes back to the earlier actions NOT VALID, so audit rows of lead_load already written stay.

set role hub_api;

-- private.retention_scan as in 20261224003100
create or replace function private.retention_scan(
  p_ids text[], p_at date, p_months integer, p_quiet integer, p_grace integer, p_keep_enrolled boolean)
returns table (lead_id text, entry_date date, analysed boolean, analysed_at timestamptz, keep_reason text)
language sql
stable
set search_path = ''
as $$
  with ids as (
    select distinct u.id as lead_id from unnest(p_ids) as u (id) where u.id is not null
  ),
  last_call as (
    select c.lead_id, max(c.started_at) as at
      from private.call c join ids on ids.lead_id = c.lead_id
     group by c.lead_id
  ),
  jobs as (
    select distinct j.lead_id
      from private.analysis_job j join ids on ids.lead_id = j.lead_id
     where j.state in ('queued', 'delayed', 'running')
        or j.created_at >= now() - make_interval(days => p_quiet)
  ),
  open_seen as (
    select distinct t.hubspot_id as lead_id
      from private.transcript_seen t join ids on ids.lead_id = t.hubspot_id
     where t.state in ('pending_lead', 'waiting_qualification')
  ),
  entered as (
              select x.lead_id from private.chat_request x   join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.call_list_done x join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.promise_mark x   join ids on ids.lead_id = x.lead_id
  ),
  audits as (
    select distinct a.lead_id
      from private.quality_audit a join ids on ids.lead_id = a.lead_id
     where a.audited_at >= now() - interval '90 days'
  ),
  restoring as (
    select r.lead_id
      from private.lead_retired r join ids on ids.lead_id = r.lead_id
     where r.restore_state in ('pending', 'failed')
  ),
  analysed as (
              select x.lead_id from private.lead_insight x       join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.call_analysis x      join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.lead_item x          join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.lead_persona x       join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.promise x            join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.objection_exchange x join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.advisor_factor x     join ids on ids.lead_id = x.lead_id
  )
  select l.lead_id,
         l.entry_date,
         an.lead_id is not null,
         li.analysed_at,
         case
           when rs.lead_id is not null then 'restore'
           when l.entry_date is null then 'null_entry'
           when private.lead_is_working(l.entry_date, d.last_day, p_at, p_months, p_quiet) then 'working'
           when private.lead_is_working(l.entry_date, d.last_day, p_at - p_grace, p_months, p_quiet) then 'grace'
           when p_keep_enrolled and (l.enrolled or l.stage = 'enrolled') then 'enrolled'
           when u.lead_id is not null then 'user'
           when j.lead_id is not null then 'job'
           when t.lead_id is not null then 'open_transcript'
           when a.lead_id is not null then 'audit'
         end
    from ids
    join private.lead l on l.lead_id = ids.lead_id
    left join last_call lc on lc.lead_id = l.lead_id
    left join entered u on u.lead_id = l.lead_id
    left join jobs j on j.lead_id = l.lead_id
    left join open_seen t on t.lead_id = l.lead_id
    left join audits a on a.lead_id = l.lead_id
    left join restoring rs on rs.lead_id = l.lead_id
    left join analysed an on an.lead_id = l.lead_id
    left join private.lead_insight li on li.lead_id = l.lead_id
    cross join lateral (
      select greatest((l.last_attempt_at at time zone 'Asia/Kolkata')::date,
                      (lc.at at time zone 'Asia/Kolkata')::date,
                      l.sale_date) as last_day) d
$$;

drop function if exists api.lead_load_status();
drop function if exists api.lead_load_ask(text, uuid);
drop function if exists api.lead_load_poll(bigint);

drop function if exists worker.lead_load_claim(text, integer, integer, integer);
drop function if exists worker.lead_load_scope(text, text, bigint, bigint);
drop function if exists worker.lead_load_extend(text, text, integer);
drop function if exists worker.lead_load_decline(text, text, text);
drop function if exists worker.lead_load_mark_loaded(text, text);
drop function if exists worker.lead_load_finish(text, text, text, text);
drop function if exists worker.lead_load_fail(text, text, text, boolean, boolean);
drop function if exists worker.lead_load_reclaim(integer);
drop function if exists worker.lead_load_counts();
drop function if exists worker.prune_lead_load(integer);

drop trigger if exists lead_load_erased on private.erasure_suppression;
drop function if exists private.lead_load_erase();
drop function if exists private.lead_load_answer(private.lead_load_request, private.access_ctx);
drop function if exists private.lead_load_analysis(text, text);
drop function if exists private.lead_load_status(private.access_ctx);
drop function if exists private.lead_load_clock();
drop function if exists private.lead_load_id(text);

drop table if exists private.lead_load_request;

delete from private.app_flag where name = 'lead_load_roles';
-- the worker's status row would otherwise stay on the Ops page as a stale entry
delete from private.sync_state where lane = 'facts' and source = 'lead_load';

delete from private.rate_counter where action in ('lead_load', 'lead_load_poll');
delete from private.rate_limit where action in ('lead_load', 'lead_load_poll');
alter table private.rate_limit drop constraint rate_limit_action_check;
alter table private.rate_limit add constraint rate_limit_action_check check (action in
  ('list', 'search', 'home', 'open', 'calls', 'mark', 'fresh', 'admin', 'me', 'options', 'persona',
   'chat', 'chat_poll', 'chat_read', 'export'));

alter table private.access_log drop constraint access_log_action_check;
alter table private.access_log add constraint access_log_action_check check (action in
  ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise', 'export', 'signin',
   'admin', 'chat_ask', 'chat_answer', 'chat_read', 'chat_clear')) not valid;

-- api.admin_access_log as in 20261213002000
create or replace function api.admin_access_log(
  p_email text default null,
  p_from date default null,
  p_to date default null,
  p_action text default null,
  p_cursor text default null,
  p_size integer default 50)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_email  text;
  v_from   timestamptz;
  v_to     timestamptz;
  v_size   integer;
  v_cursor jsonb;
  v_t      timestamptz;
  v_i      bigint;
  v_rows   jsonb;
  v_count  integer;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);

  v_email := lower(btrim(p_email));
  if p_email is not null and (v_email = '' or length(v_email) > 254) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'email';
  end if;
  if (p_from is not null and (p_from < date '2020-01-01' or p_from > date '2040-12-31'))
     or (p_to is not null and (p_to < date '2020-01-01' or p_to > date '2040-12-31'))
     or (p_from is not null and p_to is not null and p_from > p_to) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'dates';
  end if;
  if p_action is not null and p_action not in
     ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise', 'export', 'signin', 'admin',
      'chat_ask', 'chat_answer', 'chat_read', 'chat_clear') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'action';
  end if;
  if p_size is not null and p_size < 1 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'size';
  end if;
  v_size := least(coalesce(p_size, 50), 100);

  v_cursor := private.decode_cursor(p_cursor, 'access_log');
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 't') is distinct from 'string' or jsonb_typeof(v_cursor -> 'i') is distinct from 'number'
       or (v_cursor ->> 'i') !~ '^[0-9]{1,18}$' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    begin
      v_t := (v_cursor ->> 't')::timestamptz;
    exception when others then
      raise exception 'invalid_cursor' using errcode = '22023';
    end;
    v_i := (v_cursor ->> 'i')::bigint;
  end if;

  v_from := p_from::timestamp at time zone 'Asia/Kolkata';
  v_to := (p_to + 1)::timestamp at time zone 'Asia/Kolkata';

  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= v_size), '[]'::jsonb),
    count(*) filter (where x.rn <= v_size),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= v_size))[1],
    coalesce(bool_or(x.rn > v_size), false)
  into v_rows, v_count, v_last, v_more
  from (
    select
      row_number() over (order by a.at desc, a.id desc) as rn,
      jsonb_build_object('kind', 'access_log', 't', a.at, 'i', a.id) as k,
      jsonb_build_object(
        'id', a.id,
        'at', a.at,
        'user_id', a.user_id,
        'email', u.email,
        'name', pe.name,
        'app_role', a.app_role,
        'action', a.action,
        'lead_id', a.lead_id,
        'filters', a.filters,
        'rows_returned', a.rows_returned) as j
    from (
      select al.*
      from private.access_log al
      where (p_email is null
             or al.user_id in (select au.user_id from private.app_user au where au.email = v_email))
        and (v_from is null or al.at >= v_from)
        and (v_to is null or al.at < v_to)
        and (p_action is null or al.action = p_action)
        and (v_cursor is null or (al.at, al.id) < (v_t, v_i))
      order by al.at desc, al.id desc
      limit v_size + 1
    ) as a
    left join private.app_user u on u.user_id = a.user_id
    left join private.person pe on pe.person_id = u.person_id
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_access_log', 'email', v_email, 'from', p_from, 'to', p_to,
                       'action', p_action, 'page', p_cursor is not null), v_count);
  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

reset role;
