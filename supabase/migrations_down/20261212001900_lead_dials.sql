-- Down for 20261212001900_lead_dials: puts back api.open_lead version 4 (20261207001300) and
-- private.activity_page version 1 (20261202000400), texts unchanged, then drops
-- private.dial_days, private.lead_dials, worker.prune_dials, the view worker.lead_dial and the
-- table private.lead_dial with its rows. create or replace keeps owners and grants. It also deletes
-- the worker's sync_state rows facts / dials and facts / dials_load: they describe the rows dropped
-- here, so an up applied again starts with the dials not loaded (the page shows the stored calls
-- only) and a new load (python -m hub_worker --load-dials) is not taken for a finished one.

set role hub_api;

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
    'not_enrolled', private.not_enrolled_note(v_lead.lead_id))
  into v_out;

  perform private.log_access(v, 'open_lead', v_lead.lead_id, null, 1);

  return v_out;
end
$$;

-- the load state of the rows dropped below: never "loaded" after a new up
delete from private.sync_state where lane = 'facts' and source in ('dials', 'dials_load');

drop function private.dial_days(text, timestamptz);
drop function private.lead_dials(text, integer);
drop function worker.prune_dials(integer);
drop view worker.lead_dial;
drop table private.lead_dial;

reset role;
