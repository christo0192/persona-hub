-- Down for 20261218002500_formatted_date_filter.sql: puts back the text of api.list_leads from
-- 20261204000900_read_performance.sql and of api.lead_filter_options from
-- 20261215002200_pod_teams.sql, unchanged, then drops the four private helpers only those texts
-- used. create or replace keeps both functions' owner and grants. No table or index changes.
-- Roll the web back first: a web that sends entry_month, entry_from or entry_to gets
-- invalid_filter from the previous list_leads.

set role hub_api;

-- api.list_leads as in 20261204000900_read_performance.sql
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

-- api.lead_filter_options as in 20261215002200_pod_teams.sql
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
    select l.status_bucket, l.lead_status, l.owner_person_id, l.pod, lp.persona_code, st.state, st.todo,
           (l.enrolled or l.stage = 'enrolled') as is_enrolled, l.prior_customer
    from private.lead l
    left join private.lead_persona lp on lp.lead_id = l.lead_id
    left join open_promise op on op.lead_id = l.lead_id
    cross join lateral private.lead_state(
      l.enrolled, l.status_bucket, l.stage, l.n_attempts,
      (l.last_connected_at at time zone 'Asia/Kolkata')::date,
      l.followup_on, l.recontact_on, op.due, v_today) as st
    where private.in_scope(l, v)
  ),
  -- The one pass over the leads in scope: a row per group of each grouping set, tagged with its
  -- set (each set has a column no other set groups by). Every lead is in exactly one group of
  -- each set, so the 'state' groups alone add up to every lead in scope.
  g as (
    select case when grouping(s.lead_status) = 0 then 'status'
                when grouping(s.state) = 0 then 'state'
                else 'owner'
           end as gset,
           s.status_bucket, s.lead_status, s.persona_code, s.state, s.todo, s.is_enrolled, s.prior_customer,
           s.pod, s.owner_person_id, count(*) as n
    from s
    group by grouping sets ((s.status_bucket, s.lead_status),
                            (s.persona_code, s.state, s.todo, s.is_enrolled, s.prior_customer),
                            (s.pod, s.owner_person_id))
  ),
  by_status as (
    select g.status_bucket, g.lead_status, g.n
    from g where g.gset = 'status' and g.lead_status is not null
  ),
  by_state as (
    select g.state, sum(g.n)::bigint as n from g where g.gset = 'state' group by g.state
  ),
  by_persona as (
    select g.persona_code, sum(g.n)::bigint as n
    from g where g.gset = 'state' and g.persona_code is not null
    group by g.persona_code
  ),
  codes as (
    select c.code, ap.name, case when c.code ~ '^P[0-9]{2}$' then 1 else 2 end as ord
    from (
      select p.pid as code from app.persona p
      union
      select bp.persona_code from by_persona bp
      union
      select gc.code from (values ('PROV'), ('NCP'), ('LOG'), ('NMP'), ('INSUF')) as gc (code)
    ) as c
    left join app.persona ap on ap.pid = c.code
  ),
  by_owner as (
    select g.owner_person_id, sum(g.n)::bigint as n
    from g
    where g.gset = 'owner' and g.owner_person_id is not null and (p_pod is null or g.pod = p_pod)
    group by g.owner_person_id
  ),
  by_pod as (
    select g.pod, sum(g.n)::bigint as n from g where g.gset = 'owner' and g.pod is not null group by g.pod
  )
  select jsonb_build_object(
    'today', v_today,
    'total', (select coalesce(sum(g.n), 0)::bigint from g where g.gset = 'state'),
    'default_buckets', jsonb_build_array('dcd', 'fu', 'int', 'ni'),
    'buckets', (
      select jsonb_agg(jsonb_build_object(
               'bucket', b.bucket,
               'leads', (select coalesce(sum(g.n), 0)::bigint from g
                         where g.gset = 'status' and g.status_bucket = b.bucket),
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
      jsonb_build_object('todo', 'today', 'leads',
                         (select coalesce(sum(g.n), 0)::bigint from g
                          where g.gset = 'state' and g.todo is not null)),
      jsonb_build_object('todo', 'promise', 'leads',
                         (select coalesce(sum(g.n), 0)::bigint from g
                          where g.gset = 'state' and g.state in ('overdue', 'due_today')))),
    'personas', (
      select jsonb_agg(jsonb_build_object(
               'code', c.code,
               'name', c.name,
               'kind', case when c.ord = 1 then 'persona' else 'group' end,
               'leads', coalesce((select bp.n from by_persona bp where bp.persona_code = c.code), 0))
             order by c.ord, c.code)
      from codes c),
    'enrolled', jsonb_build_object(
      'yes', (select coalesce(sum(g.n), 0)::bigint from g where g.gset = 'state' and g.is_enrolled),
      'no', (select coalesce(sum(g.n), 0)::bigint from g where g.gset = 'state' and not g.is_enrolled)),
    'prior_customer', jsonb_build_object(
      'yes', (select coalesce(sum(g.n), 0)::bigint from g where g.gset = 'state' and g.prior_customer),
      'no', (select coalesce(sum(g.n), 0)::bigint from g where g.gset = 'state' and not g.prior_customer)),
    'people_filters', case v.app_role when 'pa' then 'none' when 'manager' then 'pa' else 'pod_and_pa' end,
    'pod', p_pod,
    'pods', case when v.app_role in ('leadership', 'admin') then coalesce((
      select jsonb_agg(jsonb_build_object('pod', bp.pod, 'leads', bp.n) order by bp.pod)
      from by_pod bp), '[]'::jsonb) end,
    'pas', case when v.app_role <> 'pa' then coalesce((
      select jsonb_agg(jsonb_build_object('person_id', o.owner_person_id, 'name', pe.name, 'pod', coalesce(pe.team_pod, pe.pod),
                                          'leads', o.n)
                       order by pe.name, o.owner_person_id)
      from by_owner o
      join private.person pe on pe.person_id = o.owner_person_id), '[]'::jsonb) end)
  into v_out;

  return v_out;
end
$$;

drop function private.cursor_month_base(jsonb, date);
drop function private.entry_window(text, date, date, date);
drop function private.entry_filter(jsonb);
drop function private.iso_date_filter(text, text);

reset role;
