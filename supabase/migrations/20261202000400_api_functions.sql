-- The api functions (design 5.2): the only door to lead data.
--
-- Rules every function here follows (checked by db/tests/test_catalog.py):
--   security definer, owner hub_api, set search_path = '', every name schema-qualified;
--   first statement v := private.current_access(); rate limit before any work;
--   lead scope through private.in_scope; no dynamic SQL; execute for authenticated only.
--
-- Errors: not_authorised (42501), rate_limited (PT429), not_found (P0002),
-- invalid_filter / invalid_sort / invalid_cursor / invalid_argument (22023),
-- invalid_state and maintenance (55000).

set role hub_api;

-- One page of a lead's activity timeline, newest first. Scope is checked by the caller.
create function private.activity_page(p_lead_id text, p_cursor jsonb)
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_t      timestamptz;
  v_s      text;
  v_i      text;
  v_rows   jsonb;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  if p_cursor is not null then
    if (p_cursor ->> 'lead') is distinct from p_lead_id
       or jsonb_typeof(p_cursor -> 't') is distinct from 'string'
       or jsonb_typeof(p_cursor -> 's') is distinct from 'string'
       or jsonb_typeof(p_cursor -> 'i') is distinct from 'string' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    begin
      v_t := (p_cursor ->> 't')::timestamptz;
    exception when others then
      raise exception 'invalid_cursor' using errcode = '22023';
    end;
    v_s := p_cursor ->> 's';
    v_i := p_cursor ->> 'i';
  end if;

  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= 50), '[]'::jsonb),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= 50))[1],
    coalesce(bool_or(x.rn > 50), false)
  into v_rows, v_last, v_more
  from (
    select
      row_number() over (order by e.occurred_at desc, e.source desc, e.source_id desc) as rn,
      jsonb_build_object('kind', 'activity', 'lead', e.lead_id, 't', e.occurred_at, 's', e.source, 'i', e.source_id) as k,
      jsonb_build_object(
        'source', e.source,
        'source_id', e.source_id,
        'occurred_at', e.occurred_at,
        'kind', e.kind,
        'actor_person_id', e.actor_person_id,
        'actor_name', a.name,
        'title', e.title,
        'detail', e.detail) as j
    from (
      select ev.*
      from private.activity_event ev
      where ev.lead_id = p_lead_id
        and (p_cursor is null or (ev.occurred_at, ev.source, ev.source_id) < (v_t, v_s, v_i))
      order by ev.occurred_at desc, ev.source desc, ev.source_id desc
      limit 51
    ) as e
    left join private.person a on a.person_id = e.actor_person_id
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;
  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

-- ---------------------------------------------------------------------------
-- api.list_leads
-- ---------------------------------------------------------------------------
-- p_filters keys (all optional; any other key raises invalid_filter):
--   buckets        text[]  of dcd, fu, int, ni, other   ("Lead status" groups)
--   statuses       text[]  exact lead status values      ("Lead status" leaves)
--   stages         text[]  to-do states (see private.lead_state)   ("Stage")
--   todo           text    today | promise
--   personas       text[]  P01..P99, PROV, NCP, LOG, NMP, INSUF
--   enrolled       boolean
--   prior_customer boolean
--   pa             number  owner person_id
--   pod            text
-- p_sort: priority (default) | last_call | entry_date | lead_id. Each order is
-- (sort key, lead_id) with its own keyset cursor. p_size: 1 to 100, default 50.
create function api.list_leads(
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
    select p.lead_id, min(private.promise_due(p.due_on, p.made_on)) as due, count(*) as n
    from private.promise p
    where p.state = 'open'
      and not exists (
        select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
    group by p.lead_id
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

-- ---------------------------------------------------------------------------
-- api.search_leads: lead id (partial) or words in the analysed quotes and summaries
-- ---------------------------------------------------------------------------
create function api.search_leads(p_q text, p_cursor text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_q      text;
  v_esc    text;
  v_like   text;
  v_prefix text;
  v_tsq    tsquery;
  v_cursor jsonb;
  v_ck     numeric;
  v_cid    text;
  v_rows   jsonb;
  v_count  integer;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'search');

  v_q := btrim(p_q);
  if v_q is null or length(v_q) < 2 or length(v_q) > 100 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'q must be 2 to 100 characters';
  end if;

  v_cursor := private.decode_cursor(p_cursor, 'search');
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 'k') is distinct from 'number' or jsonb_typeof(v_cursor -> 'id') is distinct from 'string'
       or (v_cursor ->> 'id') !~ '^[A-Za-z0-9_-]{1,64}$' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    v_ck := (v_cursor ->> 'k')::numeric;
    v_cid := v_cursor ->> 'id';
  end if;

  v_esc := replace(replace(replace(v_q, '\', '\\'), '%', '\%'), '_', '\_');
  v_like := '%' || v_esc || '%';
  v_prefix := v_esc || '%';
  v_tsq := websearch_to_tsquery('simple'::regconfig, v_q);

  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= 50), '[]'::jsonb),
    count(*) filter (where x.rn <= 50),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= 50))[1],
    coalesce(bool_or(x.rn > 50), false)
  into v_rows, v_count, v_last, v_more
  from (
    select
      row_number() over (order by h.match_rank, h.lead_id) as rn,
      jsonb_build_object('kind', 'search', 'k', h.match_rank, 'id', h.lead_id) as k,
      jsonb_build_object(
        'lead_id', h.lead_id,
        'persona_code', lp.persona_code,
        'lead_status', h.lead_status,
        'status_bucket', h.status_bucket,
        'owner_name', o.name,
        'matched', case when h.match_rank < 2 then 'lead_id' else 'text' end,
        'snippet', left(coalesce(
          (select ts_headline('simple'::regconfig, i.quote, v_tsq,
                              'MaxFragments=1, MaxWords=18, MinWords=6, StartSel=[[, StopSel=]]')
           from private.lead_item i
           where i.lead_id = h.lead_id and i.quote is not null
             and to_tsvector('simple'::regconfig, i.quote) @@ v_tsq
           order by i.call_started_at nulls last, i.item_id
           limit 1),
          case when h.match_rank = 2 and li.card ->> 'summary' is not null
               then ts_headline('simple'::regconfig, li.card ->> 'summary', v_tsq,
                                'MaxFragments=1, MaxWords=18, MinWords=6, StartSel=[[, StopSel=]]')
          end), 300)) as j
    from (
      select m.*
      from (
        select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
               case when l.lead_id ilike v_prefix then 0
                    when l.lead_id ilike v_like then 1
                    else 2 end::numeric as match_rank
        from private.lead l
        left join private.lead_insight lt on lt.lead_id = l.lead_id
        where private.in_scope(l, v)
          and (l.lead_id ilike v_like or (numnode(v_tsq) > 0 and lt.search_tsv @@ v_tsq))
      ) as m
      where v_cursor is null or (m.match_rank, m.lead_id) > (v_ck, v_cid)
      order by m.match_rank, m.lead_id
      limit 51
    ) as h
    left join private.lead_persona lp on lp.lead_id = h.lead_id
    left join private.lead_insight li on li.lead_id = h.lead_id
    left join private.person o on o.person_id = h.owner_person_id
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(v, 'search', null,
    jsonb_build_object('q', v_q, 'page', p_cursor is not null), v_count);

  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

-- ---------------------------------------------------------------------------
-- api.home_counts
-- ---------------------------------------------------------------------------
create function api.home_counts()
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
    select p.lead_id, min(private.promise_due(p.due_on, p.made_on)) as due
    from private.promise p
    where p.state = 'open'
      and not exists (
        select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
    group by p.lead_id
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

-- ---------------------------------------------------------------------------
-- api.open_lead
-- ---------------------------------------------------------------------------
create function api.open_lead(p_lead_id text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v           private.access_ctx;
  v_lead      private.lead%rowtype;
  v_today     date;
  v_due       date;
  v_state     record;
  v_out       jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'open');
  perform private.valid_lead_id(p_lead_id);

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  v_today := private.today_ist();

  select min(private.promise_due(p.due_on, p.made_on)) into v_due
  from private.promise p
  where p.lead_id = v_lead.lead_id and p.state = 'open'
    and not exists (
      select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key);

  select * into v_state
  from private.lead_state(
    v_lead.enrolled, v_lead.status_bucket, v_lead.stage, v_lead.n_attempts,
    (v_lead.last_connected_at at time zone 'Asia/Kolkata')::date,
    v_lead.followup_on, v_lead.recontact_on, v_due, v_today);

  select jsonb_build_object(
    'today', v_today,
    'lead', jsonb_build_object(
      'lead_id', v_lead.lead_id,
      'sf_record_id', v_lead.sf_record_id,
      'owner_person_id', v_lead.owner_person_id,
      'owner_name', (select o.name from private.person o where o.person_id = v_lead.owner_person_id),
      'owner_name_raw', v_lead.owner_name_raw,
      'manager_person_id', v_lead.manager_person_id,
      'manager_name', (select m.name from private.person m where m.person_id = v_lead.manager_person_id),
      'pod', v_lead.pod,
      'lead_status', v_lead.lead_status,
      'status_bucket', v_lead.status_bucket,
      'stage', v_lead.stage,
      'entry_date', v_lead.entry_date,
      'sale_date', v_lead.sale_date,
      'enrolled', v_lead.enrolled or v_lead.stage = 'enrolled',
      'prior_customer', v_lead.prior_customer,
      'l10x', v_lead.l10x,
      'calls', v_lead.n_attempts,
      'connected_calls', v_lead.n_connected,
      'first_call_at', v_lead.first_attempt_at,
      'last_call_at', v_lead.last_attempt_at,
      'last_connected_at', v_lead.last_connected_at,
      'followup_on', v_lead.followup_on,
      'recontact_on', v_lead.recontact_on,
      'role_domain', v_lead.role_domain,
      'experience_band', v_lead.experience_band,
      'city', v_lead.city,
      'channel', v_lead.channel,
      'course', v_lead.course,
      'missing_since', v_lead.missing_since,
      'synced_at', v_lead.synced_at),
    'state', jsonb_build_object(
      'todo_state', v_state.state,
      'todo_reason', v_state.todo,
      'promise_due', case when v_state.state in ('overdue', 'due_today', 'promise_open') then v_due end),
    'persona', (
      select jsonb_build_object(
        'persona_code', lp.persona_code,
        'persona_suggested', lp.persona_suggested,
        'placement', lp.placement,
        'qualified_at', lp.qualified_at,
        'method', lp.method,
        'rules_version', lp.rules_version,
        'changed_at', lp.changed_at)
      from private.lead_persona lp where lp.lead_id = v_lead.lead_id),
    'insight', (
      select jsonb_build_object(
        'card', li.card,
        'placement', li.placement,
        'prompt_version', li.prompt_version,
        'taxonomy_version', li.taxonomy_version,
        'rules_version', li.rules_version,
        'source_calls', to_jsonb(li.source_calls),
        'analysed_through', li.analysed_through,
        'analysed_at', li.analysed_at,
        'calls_since_analysis', (
          select count(*) from private.call c
          where c.lead_id = v_lead.lead_id
            and (li.analysed_through is null or c.started_at > li.analysed_through)))
      from private.lead_insight li where li.lead_id = v_lead.lead_id),
    'items', coalesce((
      select jsonb_agg(jsonb_build_object(
               'item_id', i.item_id,
               'call_id', i.call_id,
               'call_started_at', i.call_started_at,
               'kind', i.kind,
               'category', i.category,
               'quote', i.quote,
               'minute', i.minute,
               'is_primary', i.is_primary,
               'method', i.method,
               'provisional', i.provisional,
               'what', i.what,
               'source', i.source)
             order by i.call_started_at nulls last, i.item_id)
      from (
        select * from private.lead_item it
        where it.lead_id = v_lead.lead_id
        order by it.call_started_at nulls last, it.item_id
        limit 500
      ) as i), '[]'::jsonb),
    'promises', coalesce((
      select jsonb_agg(jsonb_build_object(
               'promise_key', p.promise_key,
               'made_by', p.made_by,
               'what', p.what,
               'quote', p.quote,
               'call_id', p.call_id,
               'call_no', p.call_no,
               'minute', p.minute,
               'made_on', p.made_on,
               'due', private.promise_due(p.due_on, p.made_on),
               'due_source', p.due_source,
               'state', p.state,
               'resolved_by_call_id', p.resolved_by_call_id,
               'mark', pm.mark,
               'marked_at', pm.marked_at)
             order by p.made_on desc, p.promise_key)
      from (
        select * from private.promise pp
        where pp.lead_id = v_lead.lead_id
        order by pp.made_on desc, pp.promise_key
        limit 200
      ) as p
      left join private.promise_mark pm on pm.lead_id = p.lead_id and pm.promise_key = p.promise_key), '[]'::jsonb),
    'calls', coalesce((
      select jsonb_agg(jsonb_build_object(
               'call_id', c.call_id,
               'call_id_kind', c.call_id_kind,
               'call_no', c.call_no,
               'started_at', c.started_at,
               'duration_ms', c.duration_ms,
               'connected', c.connected,
               'connected_3min', c.connected_3min,
               'pa_person_id', c.pa_person_id,
               'pa_name', pa.name,
               'analysis_state', c.analysis_state,
               'state_changed_at', c.state_changed_at)
             order by c.started_at desc, c.call_id desc)
      from (
        select * from private.call cc
        where cc.lead_id = v_lead.lead_id
        order by cc.started_at desc, cc.call_id desc
        limit 20
      ) as c
      left join private.person pa on pa.person_id = c.pa_person_id), '[]'::jsonb),
    'activity', private.activity_page(v_lead.lead_id, null))
  into v_out;

  perform private.log_access(v, 'open_lead', v_lead.lead_id, null, 1);

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.lead_activity: the next 50 timeline events after a cursor
-- ---------------------------------------------------------------------------
create function api.lead_activity(p_lead_id text, p_cursor text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v      private.access_ctx;
  v_lead private.lead%rowtype;
  v_page jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'open');
  perform private.valid_lead_id(p_lead_id);

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  v_page := private.activity_page(v_lead.lead_id, private.decode_cursor(p_cursor, 'activity'));

  perform private.log_access(v, 'lead_activity', v_lead.lead_id,
    jsonb_build_object('page', p_cursor is not null), jsonb_array_length(v_page -> 'rows'));

  return v_page;
end
$$;

-- ---------------------------------------------------------------------------
-- api.recent_calls: calls on leads in the caller's scope, newest first
-- ---------------------------------------------------------------------------
create function api.recent_calls(p_cursor text default null)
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

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

-- ---------------------------------------------------------------------------
-- api.call_card: one call and its latest analysis
-- ---------------------------------------------------------------------------
create function api.call_card(p_call_id text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v      private.access_ctx;
  v_call private.call%rowtype;
  v_lead private.lead%rowtype;
  v_out  jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'open');

  if p_call_id is null or p_call_id !~ '^[A-Za-z0-9_-]{1,64}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'call_id';
  end if;

  select * into v_call from private.call c where c.call_id = p_call_id;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;
  select * into v_lead from private.lead l where l.lead_id = v_call.lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  select jsonb_build_object(
    'call', jsonb_build_object(
      'call_id', v_call.call_id,
      'call_id_kind', v_call.call_id_kind,
      'lead_id', v_call.lead_id,
      'sf_record_id', v_lead.sf_record_id,
      'call_no', v_call.call_no,
      'started_at', v_call.started_at,
      'duration_ms', v_call.duration_ms,
      'connected', v_call.connected,
      'connected_3min', v_call.connected_3min,
      'pa_person_id', v_call.pa_person_id,
      'pa_name', (select pa.name from private.person pa where pa.person_id = v_call.pa_person_id),
      'analysis_state', v_call.analysis_state,
      'state_changed_at', v_call.state_changed_at),
    'job', (
      select jsonb_build_object('state', j.state, 'next_attempt_at', j.next_attempt_at, 'created_at', j.created_at)
      from private.analysis_job j
      where j.call_id = v_call.call_id
      order by j.created_at desc
      limit 1),
    'analysis', (
      select jsonb_build_object(
        'version', ca.version,
        'card', ca.card,
        'persona_before', ca.persona_before,
        'persona_after', ca.persona_after,
        'prompt_version', ca.prompt_version,
        'rules_version', ca.rules_version,
        'transcript_source', ca.transcript_source,
        'timings', ca.timings,
        'checks', ca.checks,
        'created_at', ca.created_at)
      from private.call_analysis ca
      where ca.call_id = v_call.call_id
      order by ca.version desc
      limit 1))
  into v_out;

  perform private.log_access(v, 'call_card', v_lead.lead_id,
    jsonb_build_object('call_id', v_call.call_id), 1);

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.mark_promise: the lead's owner or the owner's manager marks an open promise
-- ---------------------------------------------------------------------------
create function api.mark_promise(p_lead_id text, p_promise_key text, p_mark text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_lead  private.lead%rowtype;
  v_state text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'mark');
  perform private.require_writable();
  perform private.valid_lead_id(p_lead_id);

  if p_promise_key is null or p_promise_key !~ '^[A-Za-z0-9_.:-]{1,80}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'promise_key';
  end if;
  if p_mark is null or p_mark not in ('sent', 'not_needed') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'mark';
  end if;

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;
  if not coalesce(v_lead.owner_person_id = v.person_id or v_lead.manager_person_id = v.person_id, false) then
    raise exception 'not_authorised' using errcode = '42501';
  end if;

  select p.state into v_state
  from private.promise p
  where p.lead_id = v_lead.lead_id and p.promise_key = p_promise_key;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;
  if v_state <> 'open' then
    raise exception 'invalid_state' using errcode = '55000';
  end if;

  insert into private.promise_mark as pm (lead_id, promise_key, marked_by, marked_at, mark)
  values (v_lead.lead_id, p_promise_key, v.user_id, now(), p_mark)
  on conflict (lead_id, promise_key) do update
    set mark = excluded.mark, marked_by = excluded.marked_by, marked_at = excluded.marked_at;

  perform private.log_access(v, 'mark_promise', v_lead.lead_id,
    jsonb_build_object('promise_key', p_promise_key, 'mark', p_mark), 1);

  return jsonb_build_object('ok', true, 'lead_id', v_lead.lead_id, 'promise_key', p_promise_key, 'mark', p_mark);
end
$$;

-- ---------------------------------------------------------------------------
-- api.data_freshness: data age for the page header (design 4.8)
-- ---------------------------------------------------------------------------
create function api.data_freshness()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v             private.access_ctx;
  v_facts_ok    timestamptz;
  v_facts_last  record;
  v_analysed    timestamptz;
  v_waiting     bigint;
  v_delayed     bigint;
  v_maintenance boolean;
  v_age         numeric;
begin
  v := private.current_access();
  perform private.rate_check(v, 'fresh');

  select max(r.finished_at) into v_facts_ok
  from private.sync_run r where r.lane = 'facts' and r.status = 'ok';

  select r.status, r.started_at, r.finished_at into v_facts_last
  from private.sync_run r where r.lane = 'facts'
  order by r.started_at desc
  limit 1;

  select max(j.finished_at) into v_analysed from private.analysis_job j where j.state = 'done';
  select count(*) filter (where j.state in ('queued', 'running')),
         count(*) filter (where j.state = 'delayed')
  into v_waiting, v_delayed
  from private.analysis_job j
  where j.state in ('queued', 'running', 'delayed');

  select coalesce(bool_or(f.value = 'true'::jsonb), false) into v_maintenance
  from private.app_flag f where f.name = 'maintenance';

  v_age := round(extract(epoch from (now() - v_facts_ok)) / 60);

  return jsonb_build_object(
    'server_time', now(),
    'today', private.today_ist(),
    'facts_as_of', v_facts_ok,
    'facts_age_minutes', v_age,
    'facts_level', case
                     when v_facts_ok is null or v_age > 360 then 'red'
                     when v_age > 120 then 'amber'
                     else 'fresh'
                   end,
    'facts_last_run_status', v_facts_last.status,
    'analysed_through', v_analysed,
    'analysis_waiting', v_waiting,
    'analysis_delayed', v_delayed,
    'maintenance', v_maintenance);
end
$$;

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

revoke all on all functions in schema private from public, anon, authenticated, service_role;
grant execute on function private.hook_before_user_created(jsonb) to supabase_auth_admin;
grant execute on function private.hook_custom_access_token(jsonb) to supabase_auth_admin;

revoke execute on all functions in schema api from public, anon, service_role;
grant execute on all functions in schema api to authenticated;

reset role;
