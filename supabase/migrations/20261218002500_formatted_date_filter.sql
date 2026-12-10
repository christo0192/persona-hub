-- Formatted date filter: api.list_leads can be cut by a lead's formatted date, and
-- api.lead_filter_options says which months there are and how many leads each holds.
--
-- private.lead.entry_date is the formatted date of the lead's latest funnel cycle (the facts sync
-- keeps one row per lead, the latest cycle). The filter works in calendar months relative to today
-- in India time (private.today_ist(), which honours clock_override), or on a date range:
--
--   entry_month   m0         entry_date on or after the first day of this month (future dates too)
--                 m1         in the month before
--                 m2         in the month before that
--                 m3_older   before the first day of m2
--                 none       no formatted date
--   entry_from    YYYY-MM-DD, a real date from 2000-01-01 to 2100-12-31; entry_date on or after it
--   entry_to      the same; entry_date on or before it. Either end may be left out. Not together
--                 with entry_month.
--
-- A lead without a formatted date is only in none (never in a month or a range).
-- Errors: invalid_filter with detail entry_month, entry_from or entry_to (not a string, not one of
-- the codes, not a real ISO date in range), entry_range (from after to) or entry_both (a month and
-- a range together).
--
-- Month base: the first day of today's IST month. When a date-filtered page has a next page, its
-- cursor also carries the month base ("mb"), and that next page uses it, so "load more" across
-- midnight on the 1st does not move the window under the user. On the way back in it must be a
-- string YYYY-MM-01, a real date, at most two months from today's month base, else invalid_cursor;
-- a forged month base cannot open a window other than one the options list can show. A cursor
-- without "mb" uses today's. Without a date filter the cursor is exactly as before and an "mb" in
-- it is not read: results, cursors and the access-log row are byte for byte the previous ones.
--
-- api.lead_filter_options gains entry_months (all five codes in order, with the dates each covers,
-- both inclusive, null for an open end, and the leads in the caller's scope, like every other
-- count there: not narrowed by the other filters) and entry_dates (the earliest and latest
-- formatted date in scope). They come from a fourth grouping set in the same single pass over the
-- leads; every other key is as before.
--
-- New private helpers (owned by hub_api, search_path '', execute for nobody else), shared by both
-- functions so the rules cannot drift:
--   private.iso_date_filter(text, text)     one ISO date filter value, or invalid_filter (stable: it raises)
--   private.entry_filter(jsonb)             the three keys checked together (stable: it raises)
--   private.entry_window(text, date, date, date)
--                                           the half-open window [lo, hi) of checked values, and
--                                           whether only leads without a date are wanted (immutable:
--                                           pure arithmetic, never raises)
--   private.cursor_month_base(jsonb, date)  the month base a cursor carries, checked (stable: it raises)
--
-- No table, index or grant change. Both api functions keep their arguments, checks, errors, rate
-- checks, access logging (list_leads logs its filters as given; lead_filter_options is not
-- logged), owner, security definer and search_path ''; create or replace keeps their grants. No
-- index on entry_date: every call is one pass over the caller's scope (the scope indexes start an
-- advisor's or a manager's), and the new conditions are constant comparisons on that pass.

set role hub_api;

-- ---------------------------------------------------------------------------
-- private.iso_date_filter: a date filter value (already read as text by private.filter_text)
-- ---------------------------------------------------------------------------
-- null stays null; otherwise exactly YYYY-MM-DD, a real calendar date, from 2000-01-01 to
-- 2100-12-31, else invalid_filter with detail p_key.
create function private.iso_date_filter(p_value text, p_key text)
returns date
language plpgsql
stable
set search_path = ''
as $$
declare
  v date;
begin
  if p_value is null then
    return null;
  end if;
  if p_value !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' then
    raise exception 'invalid_filter' using errcode = '22023', detail = p_key;
  end if;
  begin
    v := make_date(substr(p_value, 1, 4)::integer, substr(p_value, 6, 2)::integer, substr(p_value, 9, 2)::integer);
  exception when others then
    raise exception 'invalid_filter' using errcode = '22023', detail = p_key;
  end;
  if v < date '2000-01-01' or v > date '2100-12-31' then
    raise exception 'invalid_filter' using errcode = '22023', detail = p_key;
  end if;
  return v;
end
$$;

revoke all on function private.iso_date_filter(text, text) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.entry_filter: the formatted-date keys of a filters object, checked together
-- ---------------------------------------------------------------------------
-- entry_month is null or one of m0, m1, m2, m3_older, none; entry_from and entry_to are null or
-- dates (private.iso_date_filter), from on or before to; a month never comes with a range.
create function private.entry_filter(
  p_filters       jsonb,
  out entry_month text,
  out entry_from  date,
  out entry_to    date)
language plpgsql
stable
set search_path = ''
as $$
declare
  v_from text;
  v_to   text;
begin
  entry_month := private.filter_text(p_filters, 'entry_month', 10);
  v_from := private.filter_text(p_filters, 'entry_from', 10);
  v_to := private.filter_text(p_filters, 'entry_to', 10);
  if entry_month is not null and (v_from is not null or v_to is not null) then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'entry_both';
  end if;
  if entry_month is not null and entry_month not in ('m0', 'm1', 'm2', 'm3_older', 'none') then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'entry_month';
  end if;
  entry_from := private.iso_date_filter(v_from, 'entry_from');
  entry_to := private.iso_date_filter(v_to, 'entry_to');
  if entry_from > entry_to then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'entry_range';
  end if;
end
$$;

revoke all on function private.entry_filter(jsonb) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.entry_window: the window of checked formatted-date filter values
-- ---------------------------------------------------------------------------
-- Takes what private.entry_filter returned and the month base (the first day of an IST month).
-- Returns the half-open window [lo, hi) on entry_date (a null end is open) and none_only (only
-- leads without a date). All null and false: no date filter. Calendar months: on 31 March, m1
-- is all of February; in January, m1 is December of the year before.
create function private.entry_window(
  p_month         text,
  p_from          date,
  p_to            date,
  p_month_base    date,
  out lo          date,
  out hi          date,
  out none_only   boolean)
language sql
immutable
set search_path = ''
as $$
  select case p_month
           when 'm0' then p_month_base
           when 'm1' then (p_month_base - interval '1 month')::date
           when 'm2' then (p_month_base - interval '2 months')::date
           when 'm3_older' then null
           when 'none' then null
           else p_from
         end,
         case p_month
           when 'm0' then null
           when 'm1' then p_month_base
           when 'm2' then (p_month_base - interval '1 month')::date
           when 'm3_older' then (p_month_base - interval '2 months')::date
           when 'none' then null
           else p_to + 1
         end,
         p_month is not distinct from 'none'
$$;

revoke all on function private.entry_window(text, date, date, date) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.cursor_month_base: the month base a list cursor carries
-- ---------------------------------------------------------------------------
-- A JSON string YYYY-MM-01 that is a real date at most two months before or after p_month_base
-- (today's), else invalid_cursor.
create function private.cursor_month_base(p_value jsonb, p_month_base date)
returns date
language plpgsql
stable
set search_path = ''
as $$
declare
  v_text text;
  v      date;
begin
  if jsonb_typeof(p_value) is distinct from 'string' then
    raise exception 'invalid_cursor' using errcode = '22023';
  end if;
  v_text := p_value #>> '{}';
  if v_text !~ '^[0-9]{4}-[0-9]{2}-01$' then
    raise exception 'invalid_cursor' using errcode = '22023';
  end if;
  begin
    v := make_date(substr(v_text, 1, 4)::integer, substr(v_text, 6, 2)::integer, 1);
  exception when others then
    raise exception 'invalid_cursor' using errcode = '22023';
  end;
  if v < (p_month_base - interval '2 months')::date or v > (p_month_base + interval '2 months')::date then
    raise exception 'invalid_cursor' using errcode = '22023';
  end if;
  return v;
end
$$;

revoke all on function private.cursor_month_base(jsonb, date) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- api.list_leads: as in 20261204000900, with the formatted-date keys entry_month, entry_from and
-- entry_to, and the month base in the cursor of a date-filtered list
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
  v_em       text;
  v_from     date;
  v_to       date;
  v_dated    boolean;
  v_mb       date;
  v_lo       date;
  v_hi       date;
  v_none     boolean;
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
                            'enrolled', 'prior_customer', 'pa', 'pod',
                            'entry_month', 'entry_from', 'entry_to']);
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
  -- formatted date: a month code or a date range (or neither)
  select f.entry_month, f.entry_from, f.entry_to into v_em, v_from, v_to
  from private.entry_filter(v_filters) as f;
  v_dated := v_em is not null or v_from is not null or v_to is not null;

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

  -- The month base of the buckets: today's IST month, or the one a date-filtered page put into
  -- its cursor, so later pages of one list keep the first page's window. Without a date filter
  -- the window is empty and an mb in the cursor is not read.
  v_mb := date_trunc('month', v_today)::date;
  if v_dated and v_cursor ? 'mb' then
    v_mb := private.cursor_month_base(v_cursor -> 'mb', v_mb);
  end if;
  select w.lo, w.hi, w.none_only into v_lo, v_hi, v_none
  from private.entry_window(v_em, v_from, v_to, v_mb) as w;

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
      and (not v_none or l.entry_date is null)
      and (v_lo is null or l.entry_date >= v_lo)
      and (v_hi is null or l.entry_date < v_hi)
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
    if v_dated then
      v_last := v_last || jsonb_build_object('mb', v_mb);
    end if;
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(
    v, 'list', null,
    jsonb_build_object('filters', v_filters, 'sort', v_sort, 'size', v_size, 'page', p_cursor is not null),
    v_count);

  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next, 'total', v_total, 'today', v_today);
end
$$;

-- ---------------------------------------------------------------------------
-- api.lead_filter_options: as in 20261215002200, with entry_months and entry_dates
-- ---------------------------------------------------------------------------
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
  v_mb    date;
  v_b1    date;
  v_b2    date;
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
  -- the first days of this IST month, of M-1 and of M-2 (the bucket bounds list_leads uses)
  v_mb := date_trunc('month', v_today)::date;
  select w.lo into v_b1 from private.entry_window('m1', null, null, v_mb) as w;
  select w.lo into v_b2 from private.entry_window('m2', null, null, v_mb) as w;

  with open_promise as (
    select op.lead_id, op.due from private.open_promise_due() as op
  ),
  s as (
    select l.status_bucket, l.lead_status, l.owner_person_id, l.pod, lp.persona_code, st.state, st.todo,
           (l.enrolled or l.stage = 'enrolled') as is_enrolled, l.prior_customer, l.entry_date,
           case when l.entry_date is null then 'none'
                when l.entry_date >= v_mb then 'm0'
                when l.entry_date >= v_b1 then 'm1'
                when l.entry_date >= v_b2 then 'm2'
                else 'm3_older'
           end as entry_bucket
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
  -- each set, so the 'state' groups alone add up to every lead in scope, and so do the 'entry'
  -- groups (the formatted-date buckets).
  g as (
    select case when grouping(s.lead_status) = 0 then 'status'
                when grouping(s.state) = 0 then 'state'
                when grouping(s.entry_bucket) = 0 then 'entry'
                else 'owner'
           end as gset,
           s.status_bucket, s.lead_status, s.persona_code, s.state, s.todo, s.is_enrolled, s.prior_customer,
           s.pod, s.owner_person_id, s.entry_bucket, count(*) as n,
           min(s.entry_date) as entry_min, max(s.entry_date) as entry_max
    from s
    group by grouping sets ((s.status_bucket, s.lead_status),
                            (s.persona_code, s.state, s.todo, s.is_enrolled, s.prior_customer),
                            (s.pod, s.owner_person_id),
                            (s.entry_bucket))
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
      join private.person pe on pe.person_id = o.owner_person_id), '[]'::jsonb) end,
    -- the formatted-date buckets, always all five in order, with the dates each covers (both
    -- inclusive, null = open) and the leads in scope
    'entry_months', (
      select jsonb_agg(jsonb_build_object(
               'code', e.code,
               'from', e.d_from,
               'to', e.d_to,
               'leads', (select coalesce(sum(g.n), 0)::bigint from g
                         where g.gset = 'entry' and g.entry_bucket = e.code))
             order by e.ord)
      from (values ('m0', 1, v_mb, null::date), ('m1', 2, v_b1, v_mb - 1), ('m2', 3, v_b2, v_b1 - 1),
                   ('m3_older', 4, null::date, v_b2 - 1), ('none', 5, null::date, null::date))
           as e (code, ord, d_from, d_to)),
    'entry_dates', jsonb_build_object(
      'min', (select min(g.entry_min) from g where g.gset = 'entry'),
      'max', (select max(g.entry_max) from g where g.gset = 'entry')))
  into v_out;

  return v_out;
end
$$;

reset role;
