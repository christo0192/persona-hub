-- Read performance (load test, docs/loadtest.md). Changes how some reads are computed, never what
-- they return; db/tests/test_read_performance.py runs the old and the new text side by side.
--
--   private.add_working_days   same rule, window and errors; walks the days one calendar lookup
--                              at a time instead of joining a generated series to the whole
--                              calendar (about 0.35 ms a call before, about 0.03 ms after).
--   private.open_promise_due() new: each lead's open, unmarked promises (count and earliest due
--                              date), with the default due date worked out once per distinct day
--                              the promises were made instead of once per promise.
--   api.list_leads, api.home_counts, api.lead_filter_options, api.home_breakdown
--                              read their open-promise CTE from private.open_promise_due(); every
--                              other line is unchanged. Before, each call worked out a due date
--                              for every open promise in the database, whatever the caller's
--                              scope, so even an advisor with one lead paid for all of them.
--   api.recent_calls           for an advisor or a manager with fewer than 2,000 leads, starts
--                              from the caller's leads instead of reading every call newest first.
--
-- No table, index or setting changes. Function rules as before (security definer, owner hub_api,
-- search_path '', no dynamic SQL, execute for authenticated only on api functions; the new
-- private function gets no execute grant).

set role hub_api;

-- The date n working days after p_day (as in 20261202000300): the n-th day after p_day that is a
-- working day, looking at most p_n * 7 + 60 days ahead. A day missing from the calendar counts as
-- a working day when it is Monday to Friday. Same rule, same window and same errors as before;
-- it now walks the days one primary-key lookup at a time instead of joining a generated series
-- to the whole calendar, which cost about a third of a millisecond a call.
create or replace function private.add_working_days(p_day date, p_n integer)
returns date
language plpgsql
stable
set search_path = ''
as $$
declare
  v_day     date;
  v_last    date;
  v_working boolean;
  v_found   integer := 0;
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

  v_day := p_day;
  v_last := p_day + p_n * 7 + 60;
  while v_day < v_last loop
    v_day := v_day + 1;
    -- no calendar row leaves v_working null
    select c.is_working_day into v_working from private.work_calendar c where c.day = v_day;
    if coalesce(v_working, extract(isodow from v_day) < 6) then
      v_found := v_found + 1;
      if v_found = p_n then
        return v_day;
      end if;
    end if;
  end loop;

  raise exception 'calendar_exhausted' using errcode = '22023';
end
$$;
-- Each lead's open, unmarked promises: how many, and the earliest due date (the stated date, else
-- 2 working days after the day the promise was made). The default date is worked out once per
-- distinct day instead of once per promise; the values are the same.
create function private.open_promise_due()
returns table (lead_id text, due date, n bigint)
language sql
stable
as $$
  with open_p as (
    select p.lead_id, p.due_on, p.made_on
    from private.promise p
    where p.state = 'open'
      and not exists (
        select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
  ),
  default_due as (
    select d.made_on, private.add_working_days(d.made_on, 2) as due
    from (select distinct o.made_on from open_p o where o.due_on is null) as d
  )
  select o.lead_id, min(coalesce(o.due_on, dd.due)), count(*)
  from open_p o
  left join default_due dd on o.due_on is null and dd.made_on = o.made_on
  group by o.lead_id
$$;

-- ---------------------------------------------------------------------------
-- list_leads, home_counts, lead_filter_options and home_breakdown: as in 20261202000400 and
-- 20261203000700, with the open-promise CTE read from private.open_promise_due().
-- ---------------------------------------------------------------------------

create or replace function api.list_leads(
  p_filters jsonb default '{}'::jsonb,
  p_sort text default 'priority',
  p_cursor text default null,
  p_size integer default 50)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v          private.access_ctx;
  v_filters  jsonb;
  v_unknown  text[];
  v_buckets  text[];
  v_statuses text[];
  v_stages   text[];
  v_todo     text;
  v_personas text[];
  v_enrolled boolean;
  v_prior    boolean;
  v_pa       bigint;
  v_pod      text;
  v_sort     text;
  v_size     integer;
  v_cursor   jsonb;
  v_ck       numeric;
  v_cid      text;
  v_today    date;
  v_rows     jsonb;
  v_count    integer;
  v_total    bigint;
  v_last     jsonb;
  v_more     boolean;
  v_next     text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'list');

  -- Filters: typed variables, unknown keys and bad values raise.
  v_filters := coalesce(p_filters, '{}'::jsonb);
  if jsonb_typeof(v_filters) is distinct from 'object' then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'filters must be an object';
  end if;
  select array_agg(k.key order by k.key) into v_unknown
  from jsonb_object_keys(v_filters) as k (key)
  where k.key <> all (array['buckets', 'statuses', 'stages', 'todo', 'personas',
                            'enrolled', 'prior_customer', 'pa', 'pod']);
  if v_unknown is not null then
    raise exception 'invalid_filter' using errcode = '22023',
      detail = left('unknown key: ' || array_to_string(v_unknown, ', '), 200);
  end if;

  v_buckets := private.filter_text_array(v_filters, 'buckets', 10);
  if exists (select 1 from unnest(v_buckets) as b (x) where b.x not in ('dcd', 'fu', 'int', 'ni', 'other')) then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'buckets';
  end if;
  v_statuses := private.filter_text_array(v_filters, 'statuses', 200);
  v_stages := private.filter_text_array(v_filters, 'stages', 20);
  if exists (
    select 1 from unnest(v_stages) as s (x)
    where s.x not in ('overdue', 'due_today', 'ready_to_enrol', 'promise_open', 'first_call', 'followup_due',
                      'going_quiet', 'on_track', 'waiting', 'not_interested', 'enrolled', 'other_status')
  ) then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'stages';
  end if;
  v_todo := private.filter_text(v_filters, 'todo', 20);
  if v_todo is not null and v_todo not in ('today', 'promise') then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'todo';
  end if;
  v_personas := private.filter_text_array(v_filters, 'personas', 5);
  if exists (select 1 from unnest(v_personas) as p (x) where p.x !~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$') then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'personas';
  end if;
  v_enrolled := private.filter_boolean(v_filters, 'enrolled');
  v_prior := private.filter_boolean(v_filters, 'prior_customer');
  v_pa := private.filter_bigint(v_filters, 'pa');
  v_pod := private.filter_text(v_filters, 'pod', 100);

  v_sort := coalesce(p_sort, 'priority');
  if v_sort not in ('priority', 'last_call', 'entry_date', 'lead_id') then
    raise exception 'invalid_sort' using errcode = '22023';
  end if;

  if p_size is not null and p_size < 1 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'size';
  end if;
  v_size := least(coalesce(p_size, 50), 100);

  v_cursor := private.decode_cursor(p_cursor, 'list:' || v_sort);
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 'k') is distinct from 'number' or jsonb_typeof(v_cursor -> 'id') is distinct from 'string' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    v_ck := (v_cursor ->> 'k')::numeric;
    v_cid := v_cursor ->> 'id';
    if v_cid !~ '^[A-Za-z0-9_-]{1,64}$' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
  end if;

  v_today := private.today_ist();

  with open_promise as (
    select op.lead_id, op.due, op.n from private.open_promise_due() as op
  ),
  scoped as (
    select
      l.lead_id, l.sf_record_id, l.owner_person_id, l.pod, l.lead_status, l.status_bucket, l.stage,
      l.entry_date, l.sale_date, l.enrolled, l.prior_customer, l.n_attempts, l.n_connected,
      l.first_attempt_at, l.last_attempt_at, l.last_connected_at, l.followup_on,
      l.role_domain, l.experience_band, l.city, l.channel, l.course,
      lp.persona_code, lp.persona_suggested,
      op.due as promise_due, coalesce(op.n, 0) as open_promises,
      s.state, s.state_rank, s.todo,
      case v_sort
        when 'priority' then s.state_rank
        when 'last_call' then -coalesce(extract(epoch from l.last_attempt_at), 0)
        when 'entry_date' then -coalesce((l.entry_date - date '1970-01-01')::numeric, 0)
        else 0::numeric
      end as sort_key
    from private.lead l
    left join private.lead_persona lp on lp.lead_id = l.lead_id
    left join open_promise op on op.lead_id = l.lead_id
    cross join lateral private.lead_state(
      l.enrolled, l.status_bucket, l.stage, l.n_attempts,
      (l.last_connected_at at time zone 'Asia/Kolkata')::date,
      l.followup_on, l.recontact_on, op.due, v_today) as s
    where private.in_scope(l, v)
      and (v_buckets is null or l.status_bucket = any (v_buckets))
      and (v_statuses is null or l.lead_status = any (v_statuses))
      and (v_stages is null or s.state = any (v_stages))
      and (v_todo is null
           or (v_todo = 'today' and s.todo is not null)
           or (v_todo = 'promise' and s.state in ('overdue', 'due_today')))
      and (v_personas is null or lp.persona_code = any (v_personas))
      and (v_enrolled is null or (l.enrolled or l.stage = 'enrolled') = v_enrolled)
      and (v_prior is null or l.prior_customer = v_prior)
      and (v_pa is null or l.owner_person_id = v_pa)
      and (v_pod is null or l.pod = v_pod)
  ),
  counted as (
    select sc.*, count(*) over () as total from scoped sc
  ),
  page as (
    select c.*
    from counted c
    where v_cursor is null or (c.sort_key, c.lead_id) > (v_ck, v_cid)
    order by c.sort_key, c.lead_id
    limit v_size + 1
  )
  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= v_size), '[]'::jsonb),
    count(*) filter (where x.rn <= v_size),
    coalesce(max(x.total), 0),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= v_size))[1],
    coalesce(bool_or(x.rn > v_size), false)
  into v_rows, v_count, v_total, v_last, v_more
  from (
    select
      row_number() over (order by pg.sort_key, pg.lead_id) as rn,
      pg.total,
      jsonb_build_object('kind', 'list:' || v_sort, 'k', pg.sort_key, 'id', pg.lead_id) as k,
      jsonb_build_object(
        'lead_id', pg.lead_id,
        'persona_code', pg.persona_code,
        'persona_suggested', pg.persona_suggested,
        'enrolled', pg.enrolled or pg.stage = 'enrolled',
        'prior_customer', pg.prior_customer,
        'lead_status', pg.lead_status,
        'status_bucket', pg.status_bucket,
        'stage', pg.stage,
        'calls', pg.n_attempts,
        'connected_calls', pg.n_connected,
        'role_domain', pg.role_domain,
        'experience_band', pg.experience_band,
        'city', pg.city,
        'owner_person_id', pg.owner_person_id,
        'owner_name', o.name,
        'entry_date', pg.entry_date,
        'sale_date', pg.sale_date,
        'first_call_at', pg.first_attempt_at,
        'last_call_at', pg.last_attempt_at,
        'last_connected_at', pg.last_connected_at,
        'channel', pg.channel,
        'course', pg.course,
        'pod', pg.pod,
        'objection_count', ob.n,
        'objection_themes', to_jsonb(ob.themes),
        -- Promises count only on leads that can still be worked (as the to-do rules).
        'open_promises', case when pg.state in ('overdue', 'due_today', 'promise_open')
                              then pg.open_promises else 0 end,
        'promise_due', case when pg.state in ('overdue', 'due_today', 'promise_open')
                            then pg.promise_due end,
        'promise_state', case pg.state
                           when 'overdue' then 'overdue'
                           when 'due_today' then 'due_today'
                           when 'promise_open' then 'open'
                         end,
        'followup_on', pg.followup_on,
        'todo_state', pg.state,
        'todo_reason', pg.todo) as j
    from page pg
    left join private.person o on o.person_id = pg.owner_person_id
    left join lateral (
      select count(*) as n,
             coalesce(array_agg(distinct i.category order by i.category) filter (where i.category is not null),
                      '{}'::text[]) as themes
      from private.lead_item i
      -- the lead's own objections only (an item quoted from an advisor's turn is not one)
      where i.lead_id = pg.lead_id and i.kind = 'objection' and i.source <> 'advisor_turn'
    ) as ob on true
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(
    v, 'list', null,
    jsonb_build_object('filters', v_filters, 'sort', v_sort, 'size', v_size, 'page', p_cursor is not null),
    v_count);

  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next, 'total', v_total, 'today', v_today);
end
$$;

create or replace function api.home_counts()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_today date;
  v_out   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'home');

  v_today := private.today_ist();

  with open_promise as (
    select op.lead_id, op.due from private.open_promise_due() as op
  ),
  s as (
    select l.status_bucket, l.stage, l.enrolled, l.prior_customer, l.n_attempts, l.n_connected,
           st.state, st.todo
    from private.lead l
    left join open_promise op on op.lead_id = l.lead_id
    cross join lateral private.lead_state(
      l.enrolled, l.status_bucket, l.stage, l.n_attempts,
      (l.last_connected_at at time zone 'Asia/Kolkata')::date,
      l.followup_on, l.recontact_on, op.due, v_today) as st
    where private.in_scope(l, v)
  )
  select jsonb_build_object(
    'today', v_today,
    'in_scope', count(*),
    'my_leads', count(*) filter (where s.status_bucket in ('dcd', 'fu', 'int', 'ni')),
    'by_bucket', jsonb_build_object(
      'dcd', count(*) filter (where s.status_bucket = 'dcd'),
      'fu', count(*) filter (where s.status_bucket = 'fu'),
      'int', count(*) filter (where s.status_bucket = 'int'),
      'ni', count(*) filter (where s.status_bucket = 'ni'),
      'other', count(*) filter (where s.status_bucket = 'other')),
    'open', count(*) filter (
      where s.status_bucket in ('dcd', 'fu', 'int') and not (s.enrolled or s.stage = 'enrolled')),
    'calls_today', count(*) filter (where s.todo is not null),
    'promises_due', count(*) filter (where s.state in ('overdue', 'due_today')),
    'promises_overdue', count(*) filter (where s.state = 'overdue'),
    'ready_to_enrol', count(*) filter (
      where s.stage = 'rte' and s.status_bucket in ('dcd', 'fu', 'int') and not s.enrolled),
    'going_quiet', count(*) filter (where s.state = 'going_quiet'),
    'enrolled', count(*) filter (where s.enrolled or s.stage = 'enrolled'),
    'prior_customers', count(*) filter (where s.prior_customer),
    'calls', coalesce(sum(s.n_attempts), 0),
    'connected_calls', coalesce(sum(s.n_connected), 0))
  into v_out
  from s;

  return v_out;
end
$$;

create or replace function api.lead_filter_options(p_pod text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_today date;
  v_out   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'options');

  if p_pod is not null and v.app_role not in ('leadership', 'admin') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'pod';
  end if;
  if p_pod is not null and (length(p_pod) < 1 or length(p_pod) > 100) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'pod';
  end if;

  v_today := private.today_ist();

  with open_promise as (
    select op.lead_id, op.due from private.open_promise_due() as op
  ),
  s as (
    select l.lead_id, l.status_bucket, l.lead_status, l.owner_person_id, l.pod, l.enrolled, l.stage,
           l.prior_customer, lp.persona_code, st.state, st.todo
    from private.lead l
    left join private.lead_persona lp on lp.lead_id = l.lead_id
    left join open_promise op on op.lead_id = l.lead_id
    cross join lateral private.lead_state(
      l.enrolled, l.status_bucket, l.stage, l.n_attempts,
      (l.last_connected_at at time zone 'Asia/Kolkata')::date,
      l.followup_on, l.recontact_on, op.due, v_today) as st
    where private.in_scope(l, v)
  ),
  by_status as (
    select s.status_bucket, s.lead_status, count(*) as n
    from s where s.lead_status is not null
    group by s.status_bucket, s.lead_status
  ),
  by_state as (
    select s.state, count(*) as n from s group by s.state
  ),
  by_persona as (
    select s.persona_code, count(*) as n from s where s.persona_code is not null group by s.persona_code
  ),
  codes as (
    select c.code, ap.name, case when c.code ~ '^P[0-9]{2}$' then 1 else 2 end as ord
    from (
      select p.pid as code from app.persona p
      union
      select bp.persona_code from by_persona bp
      union
      select g.code from (values ('PROV'), ('NCP'), ('LOG'), ('NMP'), ('INSUF')) as g (code)
    ) as c
    left join app.persona ap on ap.pid = c.code
  ),
  by_owner as (
    select s.owner_person_id, count(*) as n
    from s
    where s.owner_person_id is not null and (p_pod is null or s.pod = p_pod)
    group by s.owner_person_id
  ),
  by_pod as (
    select s.pod, count(*) as n from s where s.pod is not null group by s.pod
  )
  select jsonb_build_object(
    'today', v_today,
    'total', (select count(*) from s),
    'default_buckets', jsonb_build_array('dcd', 'fu', 'int', 'ni'),
    'buckets', (
      select jsonb_agg(jsonb_build_object(
               'bucket', b.bucket,
               'leads', (select count(*) from s where s.status_bucket = b.bucket),
               'statuses', coalesce((
                 select jsonb_agg(jsonb_build_object('status', x.lead_status, 'leads', x.n)
                                  order by x.n desc, x.lead_status)
                 from (
                   select bs.lead_status, bs.n from by_status bs
                   where bs.status_bucket = b.bucket
                   order by bs.n desc, bs.lead_status
                   limit 200
                 ) as x), '[]'::jsonb))
             order by b.ord)
      from (values ('dcd', 1), ('fu', 2), ('int', 3), ('ni', 4), ('other', 5)) as b (bucket, ord)),
    'stages', (
      select jsonb_agg(jsonb_build_object(
               'stage', t.stage,
               'leads', coalesce((select bs.n from by_state bs where bs.state = t.stage), 0))
             order by t.ord)
      from (values ('overdue', 1), ('due_today', 2), ('promise_open', 3), ('ready_to_enrol', 4),
                   ('first_call', 5), ('followup_due', 6), ('going_quiet', 7), ('waiting', 8),
                   ('on_track', 9), ('enrolled', 10), ('not_interested', 11), ('other_status', 12))
           as t (stage, ord)),
    'todo', jsonb_build_array(
      jsonb_build_object('todo', 'today', 'leads', (select count(*) from s where s.todo is not null)),
      jsonb_build_object('todo', 'promise', 'leads',
                         (select count(*) from s where s.state in ('overdue', 'due_today')))),
    'personas', (
      select jsonb_agg(jsonb_build_object(
               'code', c.code,
               'name', c.name,
               'kind', case when c.ord = 1 then 'persona' else 'group' end,
               'leads', coalesce((select bp.n from by_persona bp where bp.persona_code = c.code), 0))
             order by c.ord, c.code)
      from codes c),
    'enrolled', jsonb_build_object(
      'yes', (select count(*) from s where s.enrolled or s.stage = 'enrolled'),
      'no', (select count(*) from s where not (s.enrolled or s.stage = 'enrolled'))),
    'prior_customer', jsonb_build_object(
      'yes', (select count(*) from s where s.prior_customer),
      'no', (select count(*) from s where not s.prior_customer)),
    'people_filters', case v.app_role when 'pa' then 'none' when 'manager' then 'pa' else 'pod_and_pa' end,
    'pod', p_pod,
    'pods', case when v.app_role in ('leadership', 'admin') then coalesce((
      select jsonb_agg(jsonb_build_object('pod', bp.pod, 'leads', bp.n) order by bp.pod)
      from by_pod bp), '[]'::jsonb) end,
    'pas', case when v.app_role <> 'pa' then coalesce((
      select jsonb_agg(jsonb_build_object('person_id', o.owner_person_id, 'name', pe.name, 'pod', pe.pod,
                                          'leads', o.n)
                       order by pe.name, o.owner_person_id)
      from by_owner o
      join private.person pe on pe.person_id = o.owner_person_id), '[]'::jsonb) end)
  into v_out;

  return v_out;
end
$$;

create or replace function api.home_breakdown()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_today date;
  v_month date;
  v_out   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'home');

  v_today := private.today_ist();
  v_month := date_trunc('month', v_today)::date;

  with open_promise as (
    select op.lead_id, op.due from private.open_promise_due() as op
  ),
  s as (
    select l.lead_id, l.status_bucket, l.lead_status, l.owner_person_id, l.pod, l.n_attempts,
           lp.persona_code,
           l.status_bucket in ('dcd', 'fu', 'int', 'ni') as is_my,
           st.todo is not null as is_today,
           st.state in ('overdue', 'due_today') as is_due,
           st.state = 'going_quiet' as is_quiet,
           (l.stage = 'rte' and l.status_bucket in ('dcd', 'fu', 'int') and not l.enrolled) as is_rte,
           (l.enrolled or l.stage = 'enrolled') as is_enrolled,
           ((l.enrolled or l.stage = 'enrolled') and l.sale_date >= v_month and l.sale_date <= v_today)
             as is_enrolled_month
    from private.lead l
    left join private.lead_persona lp on lp.lead_id = l.lead_id
    left join open_promise op on op.lead_id = l.lead_id
    cross join lateral private.lead_state(
      l.enrolled, l.status_bucket, l.stage, l.n_attempts,
      (l.last_connected_at at time zone 'Asia/Kolkata')::date,
      l.followup_on, l.recontact_on, op.due, v_today) as st
    where private.in_scope(l, v)
  )
  select jsonb_build_object(
    'today', v_today,
    'month_start', v_month,
    'persona_mix', coalesce((
      select jsonb_agg(jsonb_build_object('code', x.persona_code, 'leads', x.n)
                       order by x.n desc, x.persona_code nulls last)
      from (select s.persona_code, count(*) as n from s group by s.persona_code) as x), '[]'::jsonb),
    'top_objections', coalesce((
      select jsonb_agg(jsonb_build_object('theme', x.category, 'leads', x.n) order by x.n desc, x.category)
      from (
        select i.category, count(distinct i.lead_id) as n
        from private.lead_item i
        join s on s.lead_id = i.lead_id
        where i.kind = 'objection' and i.source <> 'advisor_turn' and i.category is not null
        group by i.category
        order by count(distinct i.lead_id) desc, i.category
        limit 10
      ) as x), '[]'::jsonb),
    'by_status', coalesce((
      select jsonb_agg(jsonb_build_object('bucket', x.status_bucket, 'status', x.lead_status, 'leads', x.n)
                       order by x.n desc, x.status_bucket, x.lead_status nulls last)
      from (
        select s.status_bucket, s.lead_status, count(*) as n
        from s
        group by s.status_bucket, s.lead_status
        order by count(*) desc, s.status_bucket, s.lead_status nulls last
        limit 200
      ) as x), '[]'::jsonb),
    'by_owner', case when v.app_role <> 'pa' then coalesce((
      select jsonb_agg(jsonb_build_object(
               'person_id', x.owner_person_id, 'name', pe.name, 'pod', pe.pod,
               'leads', x.leads, 'my_leads', x.my_leads, 'calls_today', x.calls_today,
               'promises_due', x.promises_due, 'going_quiet', x.going_quiet,
               'ready_to_enrol', x.ready_to_enrol, 'enrolled', x.enrolled,
               'enrolled_this_month', x.enrolled_month, 'calls', x.calls)
             order by x.leads desc, pe.name nulls last, x.owner_person_id nulls last)
      from (
        select s.owner_person_id, count(*) as leads,
               count(*) filter (where s.is_my) as my_leads,
               count(*) filter (where s.is_today) as calls_today,
               count(*) filter (where s.is_due) as promises_due,
               count(*) filter (where s.is_quiet) as going_quiet,
               count(*) filter (where s.is_rte) as ready_to_enrol,
               count(*) filter (where s.is_enrolled) as enrolled,
               count(*) filter (where s.is_enrolled_month) as enrolled_month,
               coalesce(sum(s.n_attempts), 0) as calls
        from s
        group by s.owner_person_id
        order by count(*) desc, s.owner_person_id nulls last
        limit 500
      ) as x
      left join private.person pe on pe.person_id = x.owner_person_id), '[]'::jsonb) end,
    'by_pod', case when v.app_role in ('leadership', 'admin') then coalesce((
      select jsonb_agg(jsonb_build_object(
               'pod', x.pod, 'owners', x.owners,
               'leads', x.leads, 'my_leads', x.my_leads, 'calls_today', x.calls_today,
               'promises_due', x.promises_due, 'going_quiet', x.going_quiet,
               'ready_to_enrol', x.ready_to_enrol, 'enrolled', x.enrolled,
               'enrolled_this_month', x.enrolled_month, 'calls', x.calls)
             order by x.leads desc, x.pod nulls last)
      from (
        select s.pod, count(distinct s.owner_person_id) as owners, count(*) as leads,
               count(*) filter (where s.is_my) as my_leads,
               count(*) filter (where s.is_today) as calls_today,
               count(*) filter (where s.is_due) as promises_due,
               count(*) filter (where s.is_quiet) as going_quiet,
               count(*) filter (where s.is_rte) as ready_to_enrol,
               count(*) filter (where s.is_enrolled) as enrolled,
               count(*) filter (where s.is_enrolled_month) as enrolled_month,
               coalesce(sum(s.n_attempts), 0) as calls
        from s
        group by s.pod
        order by count(*) desc, s.pod nulls last
        limit 200
      ) as x), '[]'::jsonb) end)
  into v_out;

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.recent_calls, version 2: the same rows in the same order as in 20261202000400.
-- ---------------------------------------------------------------------------
-- The original reads every call newest first and keeps those on leads in scope. For leadership
-- and admin almost every call is in scope, so it stops after about 51 calls; for an advisor or a
-- manager with few leads it reads most of the table before it finds 51. Now, when the caller is
-- not leadership or admin and has fewer than 2,000 leads, it starts from the caller's leads
-- instead: each lead's newest 51 calls (through call_lead_started_idx), then the newest 51 of
-- those. The order (started_at desc, call_id desc) is total because call_id is the key, so the
-- newest 51 of the leads' newest 51 are exactly the newest 51 overall. The extra owner/manager
-- test only repeats what private.in_scope already requires for these roles.
create or replace function api.recent_calls(p_cursor text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_cursor jsonb;
  v_t      timestamptz;
  v_i      text;
  v_small  boolean;
  v_rows   jsonb;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'calls');

  v_cursor := private.decode_cursor(p_cursor, 'calls');
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 't') is distinct from 'string' or jsonb_typeof(v_cursor -> 'i') is distinct from 'string'
       or (v_cursor ->> 'i') !~ '^[A-Za-z0-9_-]{1,64}$' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    begin
      v_t := (v_cursor ->> 't')::timestamptz;
    exception when others then
      raise exception 'invalid_cursor' using errcode = '22023';
    end;
    v_i := v_cursor ->> 'i';
  end if;

  v_small := false;
  if v.app_role not in ('leadership', 'admin') then
    select count(*) < 2000 into v_small
    from (
      select 1 from private.lead l
      where l.owner_person_id = v.person_id or l.manager_person_id = v.person_id
      limit 2000
    ) as s;
  end if;

  if v_small then
    select
      coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= 50), '[]'::jsonb),
      (array_agg(x.k order by x.rn desc) filter (where x.rn <= 50))[1],
      coalesce(bool_or(x.rn > 50), false)
    into v_rows, v_last, v_more
    from (
      select
        row_number() over (order by c.started_at desc, c.call_id desc) as rn,
        jsonb_build_object('kind', 'calls', 't', c.started_at, 'i', c.call_id) as k,
        jsonb_build_object(
          'call_id', c.call_id,
          'lead_id', c.lead_id,
          'call_no', c.call_no,
          'started_at', c.started_at,
          'duration_ms', c.duration_ms,
          'connected', c.connected,
          'pa_person_id', c.pa_person_id,
          'pa_name', pa.name,
          'analysis_state', c.analysis_state,
          'state_changed_at', c.state_changed_at,
          'delayed', exists (
            select 1 from private.analysis_job j
            where j.call_id = c.call_id and j.state = 'delayed'),
          'summary', (
            select ca.card ->> 'summary' from private.call_analysis ca
            where ca.call_id = c.call_id order by ca.version desc limit 1)) as j
      from (
        select cc.*
        from private.lead l
        cross join lateral (
          select c2.*
          from private.call c2
          where c2.lead_id = l.lead_id
            and (v_cursor is null or (c2.started_at, c2.call_id) < (v_t, v_i))
          order by c2.started_at desc, c2.call_id desc
          limit 51
        ) as cc
        where private.in_scope(l, v)
          and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
        order by cc.started_at desc, cc.call_id desc
        limit 51
      ) as c
      left join private.person pa on pa.person_id = c.pa_person_id
    ) as x;
  else
    select
      coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= 50), '[]'::jsonb),
      (array_agg(x.k order by x.rn desc) filter (where x.rn <= 50))[1],
      coalesce(bool_or(x.rn > 50), false)
    into v_rows, v_last, v_more
    from (
      select
        row_number() over (order by c.started_at desc, c.call_id desc) as rn,
        jsonb_build_object('kind', 'calls', 't', c.started_at, 'i', c.call_id) as k,
        jsonb_build_object(
          'call_id', c.call_id,
          'lead_id', c.lead_id,
          'call_no', c.call_no,
          'started_at', c.started_at,
          'duration_ms', c.duration_ms,
          'connected', c.connected,
          'pa_person_id', c.pa_person_id,
          'pa_name', pa.name,
          'analysis_state', c.analysis_state,
          'state_changed_at', c.state_changed_at,
          'delayed', exists (
            select 1 from private.analysis_job j
            where j.call_id = c.call_id and j.state = 'delayed'),
          'summary', (
            select ca.card ->> 'summary' from private.call_analysis ca
            where ca.call_id = c.call_id order by ca.version desc limit 1)) as j
      from (
        select cc.*
        from private.call cc
        join private.lead l on l.lead_id = cc.lead_id
        where private.in_scope(l, v)
          and (v_cursor is null or (cc.started_at, cc.call_id) < (v_t, v_i))
        order by cc.started_at desc, cc.call_id desc
        limit 51
      ) as c
      left join private.person pa on pa.person_id = c.pa_person_id
    ) as x;
  end if;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

revoke execute on all functions in schema api from public, anon, service_role;
grant execute on all functions in schema api to authenticated;

reset role;
