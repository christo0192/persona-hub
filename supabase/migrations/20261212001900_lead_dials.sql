-- Every dialled call on the lead page: the lead's dials that have no call row, the merged list
-- api.open_lead sends, and one computed Activity entry per IST day with dials.
--
--   private.lead_dial: the lead's dials that have NO row in private.call (dials that did not
--       connect and lasted under HUB_FACTS_CALL_KEEP_MIN_MS), packed ONE row per lead: three
--       parallel arrays, oldest first, element i of each is one dial (time, duration in ms or
--       null when unknown, the HR person id of the advisor who dialled or null when not matched).
--       No call id, no lead name, no text. first_at and last_at are the first and last element
--       (null with empty arrays: the facts run never deletes, worker.prune_dials removes empty
--       rows at night). At most 1000 dials a row (the worker keeps HUB_FACTS_DIALS_MAX_PER_LEAD,
--       default 400). Rows cascade with the lead, so erasing a lead erases its dials. RLS on, no
--       policies, no grant to any API role, like every private table.
--
--   worker.lead_dial: the worker's door (select, insert and update of the listed columns; no
--       delete). The facts run replaces, per lead, the slice of dials inside the time window it
--       just read (worker sync/facts.py); the one-shot loader (python -m hub_worker --load-dials)
--       fills the history once.
--
--   worker.prune_dials(p_keep_days integer) returns jsonb: the nightly retention of the dials,
--       called by the worker's prune_history step with HUB_FACTS_DIALS_KEEP_DAYS (30 to 730;
--       anything else, null included, raises invalid_argument and deletes nothing). Deletes the
--       rows whose newest dial is before the start of the IST day p_keep_days before today (and
--       the empty rows), trims older dials from the rest, and moves the kept-from date of the
--       sync_state row facts / dials forward (never back). Security definer as hub_api,
--       executable by hub_worker only.
--
--   private.lead_dials(p_lead_id text, p_limit integer) returns jsonb: what api.open_lead sends
--       as `dials`: {complete, kept_from, listed, rows}. rows = the lead's stored calls and its
--       kept dials merged, newest first (at the same instant a stored call before a dial; then
--       call_id descending; then the dial's place in its array, latest first), at most p_limit;
--       listed = how many exist. A dial is listed only while the dials are complete (sync_state
--       facts / dials: loaded true and kept_from set) and only from kept_from onwards. While they
--       are not complete, rows hold the stored calls only and complete is false (the page then
--       shows the stored calls as before).
--
--   private.dial_days(p_lead_id text, p_from timestamptz): one computed Activity entry per IST
--       day on which the lead was dialled from p_from: kind attempts_day, source salesforce
--       (the call log is the CRM's), source_id 'dials:YYYY-MM-DD', occurred_at the last instant
--       of that IST day (a stable sort key, so a keyset cursor stays valid while dials arrive),
--       actor_person_id the advisor when only one dialled that day, detail {dialled, connected,
--       first_at, last_at, pa_count, pa_unknown, pa_names (at most 3, by name)}. Never stored.
--
--   private.activity_page, version 2: the same page (50 rows, newest first, the same cursor) of
--       the lead's activity_event rows and its day entries merged, the day entries only while
--       the dials are loaded and from kept_from onwards. A cursor issued before this migration
--       stays valid.
--
--   api.open_lead, version 5: as in 20261207001300, plus `dials` = private.lead_dials(lead, 400).
--       `calls` (the latest 20 stored calls) stays as it was.
--
-- Not executable by public, anon, authenticated or service_role: the two private functions
-- (only api.open_lead and private.activity_page call them, after the scope check) and
-- worker.prune_dials (hub_worker only). No api function is added; scope check, rate limit and
-- access log rows are unchanged.
--
-- Size (production database limit 500 MB): about 147 bytes a lead plus 16 bytes a dial, with
-- fillfactor 90, plus about 31 bytes a lead of primary key: about 30 MB for the measured 74,200
-- leads and 841,504 unstored dials of 183 days.

set role hub_api;

-- ---------------------------------------------------------------------------
-- The dials that have no call row, one packed row per lead
-- ---------------------------------------------------------------------------
create table private.lead_dial (
  lead_id       text primary key references private.lead (lead_id) on delete cascade,
  first_at      timestamptz,
  last_at       timestamptz,
  synced_at     timestamptz not null default now(),
  dialled_at    timestamptz[] not null default '{}',
  -- element null: duration unknown
  duration_ms   integer[]     not null default '{}',
  -- element null: advisor not matched to HR
  pa_person_ids integer[]     not null default '{}',
  constraint lead_dial_shape check (
    array_ndims(dialled_at) is not distinct from (case when cardinality(dialled_at) = 0 then null else 1 end)
    and cardinality(dialled_at) <= 1000
    and cardinality(duration_ms) = cardinality(dialled_at)
    and cardinality(pa_person_ids) = cardinality(dialled_at)
    and array_position(dialled_at, null) is null),
  constraint lead_dial_bounds check (
    (cardinality(dialled_at) = 0) = (first_at is null)
    and (first_at is null) = (last_at is null)
    and (first_at is null or first_at <= last_at))
) with (fillfactor = 90, autovacuum_vacuum_scale_factor = 0.05);

alter table private.lead_dial enable row level security;
revoke all on private.lead_dial from public, anon, authenticated, service_role;

comment on table private.lead_dial is
  'The lead''s dials that have no row in private.call, packed one row per lead: parallel arrays of '
  'time, duration (ms) and advisor person id, oldest first. No call id, no name, no text. Written by '
  'the worker (facts run and --load-dials), pruned by worker.prune_dials.';

-- the worker's door: select, insert and update of these columns, no delete
create view worker.lead_dial as select * from private.lead_dial;
revoke all on worker.lead_dial from public, anon, authenticated, service_role;
grant select on worker.lead_dial to hub_worker;
grant insert (lead_id, first_at, last_at, synced_at, dialled_at, duration_ms, pa_person_ids)
  on worker.lead_dial to hub_worker;
grant update (first_at, last_at, synced_at, dialled_at, duration_ms, pa_person_ids)
  on worker.lead_dial to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.prune_dials: the nightly retention of the dials (see the header)
-- ---------------------------------------------------------------------------
create function worker.prune_dials(p_keep_days integer)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_cut     timestamptz;
  v_deleted bigint;
  v_trimmed bigint;
begin
  if p_keep_days is null or p_keep_days < 30 or p_keep_days > 730 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_keep_days';
  end if;
  -- the start of the IST day p_keep_days before today
  v_cut := (private.today_ist() - p_keep_days)::timestamp at time zone 'Asia/Kolkata';
  delete from private.lead_dial d where d.last_at is null or d.last_at < v_cut;
  get diagnostics v_deleted = row_count;
  update private.lead_dial d
     set dialled_at = k.a, duration_ms = k.m, pa_person_ids = k.p,
         first_at = k.a[1], last_at = k.a[cardinality(k.a)], synced_at = now()
    from (select ld.lead_id,
                 array_agg(u.a order by u.a, u.n) as a,
                 array_agg(u.m order by u.a, u.n) as m,
                 array_agg(u.p order by u.a, u.n) as p
            from private.lead_dial ld
            cross join lateral unnest(ld.dialled_at, ld.duration_ms, ld.pa_person_ids)
                 with ordinality as u (a, m, p, n)
           where ld.first_at < v_cut and u.a >= v_cut
           group by ld.lead_id) as k
   where d.lead_id = k.lead_id;
  get diagnostics v_trimmed = row_count;
  update private.sync_state s
     set detail = jsonb_set(s.detail, '{kept_from}',
                            to_jsonb(greatest(v_cut, (s.detail ->> 'kept_from')::timestamptz))),
         updated_at = now()
   where s.lane = 'facts' and s.source = 'dials' and s.detail ? 'kept_from'
     and (s.detail ->> 'kept_from')::timestamptz < v_cut;
  return jsonb_build_object('lead_dial_deleted', v_deleted, 'lead_dial_trimmed', v_trimmed,
                            'cutoff', v_cut);
end
$$;

comment on function worker.prune_dials(integer) is
  'Nightly retention of private.lead_dial (worker only): deletes rows whose newest dial is before the '
  'start of the IST day p_keep_days (30 to 730) before today, and empty rows; trims older dials from the '
  'rest; moves sync_state facts / dials kept_from forward, never back. Returns the counts and the cutoff.';

revoke all on function worker.prune_dials(integer) from public, anon, authenticated, service_role;
grant execute on function worker.prune_dials(integer) to hub_worker;

-- ---------------------------------------------------------------------------
-- private.lead_dials: the merged list api.open_lead sends (see the header)
-- ---------------------------------------------------------------------------
create function private.lead_dials(p_lead_id text, p_limit integer)
returns jsonb
language sql
stable
set search_path = ''
as $$
  with st as (
    select s.detail -> 'loaded' = 'true'::jsonb as loaded,
           (s.detail ->> 'kept_from')::timestamptz as kept_from
      from private.sync_state s
     where s.lane = 'facts' and s.source = 'dials'
  ),
  r as (
    select 'call'::text as kind, c.call_id, c.call_no, c.started_at, c.duration_ms::bigint as duration_ms,
           c.connected, c.pa_person_id, c.analysis_state, 0 as k, 0::bigint as n
      from private.call c
     where c.lead_id = p_lead_id
    union all
    select 'attempt', null, null, u.a, u.m::bigint, false, u.p::bigint, null, 1, u.n
      from private.lead_dial ld
      cross join st
      cross join lateral unnest(ld.dialled_at, ld.duration_ms, ld.pa_person_ids)
           with ordinality as u (a, m, p, n)
     where ld.lead_id = p_lead_id and st.loaded and st.kept_from is not null and u.a >= st.kept_from
  ),
  top as (
    select * from r order by r.started_at desc, r.k, r.call_id desc nulls last, r.n desc limit p_limit
  )
  select jsonb_build_object(
    'complete',  coalesce((select st.loaded and st.kept_from is not null from st), false),
    'kept_from', (select (st.kept_from at time zone 'Asia/Kolkata')::date from st where st.loaded),
    'listed',    (select count(*) from r),
    'rows', coalesce((
      select jsonb_agg(jsonb_build_object(
               'kind', t.kind, 'call_id', t.call_id, 'call_no', t.call_no,
               'started_at', t.started_at, 'duration_ms', t.duration_ms, 'connected', t.connected,
               'pa_person_id', t.pa_person_id, 'pa_name', pa.name, 'analysis_state', t.analysis_state)
             order by t.started_at desc, t.k, t.call_id desc nulls last, t.n desc)
        from top t left join private.person pa on pa.person_id = t.pa_person_id), '[]'::jsonb))
$$;

comment on function private.lead_dials(text, integer) is
  'The lead''s stored calls and kept dials merged, newest first, as api.open_lead sends them: '
  '{complete, kept_from, listed, rows}. Dials only while sync_state facts / dials is loaded, from '
  'kept_from on. Called by api.open_lead only.';

revoke all on function private.lead_dials(text, integer) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.dial_days: one computed Activity entry per IST day with dials (see the header)
-- ---------------------------------------------------------------------------
create function private.dial_days(p_lead_id text, p_from timestamptz)
returns table (source text, source_id text, occurred_at timestamptz, kind text, actor_person_id bigint,
               detail jsonb)
language sql
stable
set search_path = ''
as $$
  with d as (
    select c.started_at as at, c.connected, c.pa_person_id as pa
      from private.call c
     where c.lead_id = p_lead_id and c.started_at >= p_from
    union all
    select u.a, false, u.p::bigint
      from private.lead_dial ld
      cross join lateral unnest(ld.dialled_at, ld.pa_person_ids) as u (a, p)
     where ld.lead_id = p_lead_id and u.a >= p_from
  ),
  g as (
    select (d.at at time zone 'Asia/Kolkata')::date as day,
           count(*)::int as dialled,
           (count(*) filter (where d.connected))::int as connected,
           min(d.at) as first_at, max(d.at) as last_at,
           array_agg(distinct d.pa) filter (where d.pa is not null) as pas,
           bool_or(d.pa is null) as pa_unknown
      from d group by 1
  )
  select 'salesforce'::text, 'dials:' || to_char(g.day, 'YYYY-MM-DD'),
         ((g.day + 1)::timestamp at time zone 'Asia/Kolkata') - interval '1 microsecond',
         'attempts_day'::text,
         case when cardinality(g.pas) = 1 then g.pas[1] end,
         jsonb_build_object(
           'dialled', g.dialled, 'connected', g.connected,
           'first_at', g.first_at, 'last_at', g.last_at,
           'pa_count', coalesce(cardinality(g.pas), 0), 'pa_unknown', g.pa_unknown,
           'pa_names', coalesce((select jsonb_agg(z.name order by z.name)
                                   from (select p.name from private.person p
                                          where p.person_id = any(g.pas)
                                          order by p.name limit 3) as z), '[]'::jsonb))
    from g
$$;

comment on function private.dial_days(text, timestamptz) is
  'One computed Activity entry per IST day on which the lead was dialled, from p_from: kind '
  'attempts_day, source_id dials:YYYY-MM-DD, occurred_at the last instant of the day. Called by '
  'private.activity_page only.';

revoke all on function private.dial_days(text, timestamptz) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.activity_page, version 2: activity_event rows and the day entries, one keyset
-- ---------------------------------------------------------------------------
create or replace function private.activity_page(p_lead_id text, p_cursor jsonb)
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
  v_from   timestamptz;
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

  -- 20261212001900: day entries only while the dials are loaded, from kept_from on
  select (s.detail ->> 'kept_from')::timestamptz into v_from
    from private.sync_state s
   where s.lane = 'facts' and s.source = 'dials' and s.detail -> 'loaded' = 'true'::jsonb;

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
      (select ev.source, ev.source_id, ev.lead_id, ev.occurred_at, ev.kind, ev.actor_person_id, ev.title,
              ev.detail
         from private.activity_event ev
        where ev.lead_id = p_lead_id
          and (p_cursor is null or (ev.occurred_at, ev.source, ev.source_id) < (v_t, v_s, v_i))
        order by ev.occurred_at desc, ev.source desc, ev.source_id desc
        limit 51)
      union all
      (select dd.source, dd.source_id, p_lead_id, dd.occurred_at, dd.kind, dd.actor_person_id, null::text,
              dd.detail
         from private.dial_days(p_lead_id, v_from) as dd
        where v_from is not null
          and (p_cursor is null or (dd.occurred_at, dd.source, dd.source_id) < (v_t, v_s, v_i))
        order by dd.occurred_at desc, dd.source desc, dd.source_id desc
        limit 51)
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
-- api.open_lead, version 5: as in 20261207001300, plus `dials`.
-- ---------------------------------------------------------------------------
create or replace function api.open_lead(p_lead_id text)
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
               'source', i.source,
               'detail', i.detail)
             order by i.call_started_at nulls last, i.item_id)
      from (
        select * from private.lead_item it
        where it.lead_id = v_lead.lead_id
        order by it.call_started_at nulls last, it.item_id
        limit 500
      ) as i), '[]'::jsonb),
    'exchanges', coalesce((
      select jsonb_agg(jsonb_build_object(
               'exchange_id', x.exchange_id,
               'call_id', x.call_id,
               'call_no', x.call_no,
               'call_started_at', x.started_at,
               'persona_code', x.persona_code,
               'objection_theme', x.objection_theme,
               'lead_quote', x.lead_quote,
               'advisor_reply_summary', x.advisor_reply_summary,
               'advisor_turn', x.advisor_turn,
               'outcome', x.outcome,
               'approach_code', x.approach_code,
               'before_sale', x.before_sale)
             order by x.started_at nulls last, x.exchange_id)
      from (
        select ox.*, c.started_at, c.call_no
        from private.objection_exchange ox
        left join private.call c on c.call_id = ox.call_id
        where ox.lead_id = v_lead.lead_id
        order by c.started_at nulls last, ox.exchange_id
        limit 200
      ) as x), '[]'::jsonb),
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
    'activity', private.activity_page(v_lead.lead_id, null),
    -- 20261206001200: the lead's skill gaps, the lead's side set against the advisor's
    'skill_gaps', private.gap_agreement(v_lead.lead_id),
    -- 20261207001300: why the lead has not enrolled (null for an enrolled lead)
    'not_enrolled', private.not_enrolled_note(v_lead.lead_id),
    -- 20261212001900: the stored calls and the kept dials merged, newest first (at most 400)
    'dials', private.lead_dials(v_lead.lead_id, 400))
  into v_out;

  perform private.log_access(v, 'open_lead', v_lead.lead_id, null, 1);

  return v_out;
end
$$;

reset role;
