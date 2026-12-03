-- Skill gaps the model assessed, set against the gaps the advisor named (owner decision of
-- 3 December 2026).
--
--   lead_item.source gains 'ai_assessed': a skill gap the lead never named outright, which the
--       model worked out from the lead's own words in the call (prompt v6.1; the worker keeps it
--       only at high confidence and only on one line of the lead's). It is the model's judgement,
--       not the lead's words, so it is its own source: every reader that counts 'stated' items
--       (the persona rule, the lead card's item lists, the lead digest, persona_stat,
--       approach_stat, the objection counts) leaves it out without a change. A second check keeps
--       the value to skill gaps.
--
--   private.gap_agreement(p_lead_id text) returns jsonb: the lead's skill gaps across all of its
--       calls, decided by code here so every reader gets the same answer.
--         lead side:    gaps the lead stated (detail.gap_source self_stated, or no gap_source, on
--                       a 'stated' row) and gaps the model assessed (source ai_assessed)
--         advisor side: gaps the advisor named (detail.gap_source advisor_diagnosed, whatever the
--                       row's source: the earlier import stored them as 'stated')
--         left out:     a self_stated gap whose quote lies in an advisor's turn (source
--                       advisor_turn): neither the lead's words nor an advisor's diagnosis
--       Two gaps match when they carry the same category code; a gap without a code never
--       matches and is listed on its own. When one side has several gaps in a category the
--       newest call wins, then (same call) what the lead said over what the model assessed, then
--       the primary, then the earliest minute, then the item id.
--       Result {agreement, lead_gaps, advisor_gaps, gaps}:
--         agreement  none | ai_only (lead side only) | advisor_only | match (at least one category
--                    on both sides) | does_not_match (both sides have gaps, no category in common)
--         gaps       one entry per category (and one per uncoded gap): {category, status, item,
--                    lead_item}; status match | ai_only | advisor_only. On a match `item` is the
--                    advisor's and `lead_item` the lead side's beside it; otherwise `item` is the
--                    one side's and `lead_item` is null. Each item: {item_id, source (self_stated |
--                    ai_assessed | advisor_diagnosed), call_id, call_started_at, minute, category,
--                    what, quote, is_primary}. Order: matches, then lead side only, then advisor
--                    only; within each by category (uncoded last), newest call first, item id.
--       It reads stored rows only, so the earlier imported analysis (self_stated and
--       advisor_diagnosed only) gets its answer without being imported again. Not executable by
--       public, anon, authenticated or service_role; only api.open_lead (security definer as
--       hub_api) calls it.
--
--   api.open_lead, version 3: as in 20261203000700, plus `skill_gaps` = private.gap_agreement.

set role hub_api;

alter table private.lead_item drop constraint lead_item_source_check;
alter table private.lead_item add constraint lead_item_source_check
  check (source in ('stated', 'confirmed_summary', 'advisor_turn', 'ai_assessed'));
alter table private.lead_item add constraint lead_item_ai_assessed_is_gap
  check (source <> 'ai_assessed' or kind = 'gap');

comment on column private.lead_item.source is
  'Whose words the item rests on: stated (the lead''s own words), confirmed_summary (an advisor''s '
  'summary the lead confirmed), advisor_turn (the quote lies in an advisor''s turn), ai_assessed (a '
  'skill gap the model worked out from one line of the lead''s; its judgement, never counted as '
  'stated). Only stated items feed the persona rule by default.';

create function private.gap_agreement(p_lead_id text)
returns jsonb
language sql
stable
set search_path = ''
as $$
  with g as (
    select i.item_id, i.call_id, i.call_started_at, i.minute, i.category, i.quote, i.what, i.is_primary,
           case
             when i.source = 'ai_assessed' then 'ai_assessed'
             when i.detail ->> 'gap_source' = 'advisor_diagnosed' then 'advisor_diagnosed'
             when i.source = 'stated' and coalesce(i.detail ->> 'gap_source', 'self_stated') = 'self_stated'
               then 'self_stated'
           end as gap_source
      from private.lead_item i
     where i.lead_id = p_lead_id and i.kind = 'gap'
  ),
  sided as (
    select g.*, case when g.gap_source = 'advisor_diagnosed' then 'advisor' else 'lead' end as side
      from g
     where g.gap_source is not null
  ),
  ranked as (
    select s.*,
           row_number() over (
             partition by s.side, coalesce(s.category, '~' || s.item_id)
             order by s.call_started_at desc nulls last, (s.gap_source = 'self_stated') desc,
                      s.is_primary desc, s.minute asc nulls last, s.item_id) as rn
      from sided s
  ),
  shown as (
    select r.side, r.item_id, r.category, r.call_started_at,
           jsonb_build_object(
             'item_id', r.item_id,
             'source', r.gap_source,
             'call_id', r.call_id,
             'call_started_at', r.call_started_at,
             'minute', r.minute,
             'category', r.category,
             'what', r.what,
             'quote', r.quote,
             'is_primary', r.is_primary) as j
      from ranked r
     where r.rn = 1
  ),
  entries as (
    select coalesce(a.category, l.category) as category,
           case
             when a.item_id is not null and l.item_id is not null then 'match'
             when l.item_id is not null then 'ai_only'
             else 'advisor_only'
           end as status,
           coalesce(a.j, l.j) as item,
           case when a.item_id is not null then l.j end as lead_item,
           coalesce(a.call_started_at, l.call_started_at) as at,
           coalesce(a.item_id, l.item_id) as item_id
      from (select * from shown where side = 'lead') as l
      full join (select * from shown where side = 'advisor') as a on a.category = l.category
  )
  select jsonb_build_object(
    'agreement', case
      when not exists (select 1 from sided) then 'none'
      when not exists (select 1 from sided where side = 'advisor') then 'ai_only'
      when not exists (select 1 from sided where side = 'lead') then 'advisor_only'
      when exists (select 1 from entries where status = 'match') then 'match'
      else 'does_not_match'
    end,
    'lead_gaps', (select count(*) from sided where side = 'lead'),
    'advisor_gaps', (select count(*) from sided where side = 'advisor'),
    'gaps', coalesce((
      select jsonb_agg(
               jsonb_build_object('category', e.category, 'status', e.status, 'item', e.item,
                                  'lead_item', e.lead_item)
               order by case e.status when 'match' then 0 when 'ai_only' then 1 else 2 end,
                        e.category nulls last, e.at desc nulls last, e.item_id)
        from entries e), '[]'::jsonb))
$$;

comment on function private.gap_agreement(text) is
  'The lead''s skill gaps across its calls: the lead side (stated or AI-assessed) set against the '
  'advisor''s (advisor_diagnosed), matched by category code. Returns {agreement, lead_gaps, '
  'advisor_gaps, gaps}. Called by api.open_lead only.';

revoke all on function private.gap_agreement(text) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- api.open_lead, version 3: as in 20261203000700, plus `skill_gaps`.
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
    'skill_gaps', private.gap_agreement(v_lead.lead_id))
  into v_out;

  perform private.log_access(v, 'open_lead', v_lead.lead_id, null, 1);

  return v_out;
end
$$;

reset role;
