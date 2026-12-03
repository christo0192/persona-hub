-- Why a lead has not enrolled, assessed by the model with evidence (owner decision of
-- 3 December 2026, prompt v6.2).
--
--   private.advisor_factor: what the ADVISOR said or failed to do on one call that made enrolling
--       less likely, as the model found it and code checked it (a verbatim quote whose speaker
--       agrees with quote_speaker: 'advisor', the advisor's own line; 'lead', the lead's line that
--       got no answer). A table of its own, not a lead_item kind: no reader of lead items (the
--       persona rule, the lead card, persona_stat, approach_stat, the objection exchanges and the
--       proven replies, list_leads, search_leads, call_card, persona_page, exports) can ever count
--       an advisor factor as something the lead said, because none of them reads this table.
--       Written by the worker only (worker.advisor_factor); a re-read call's factors are replaced
--       as its items are. Rows cascade with the lead.
--
--   private.lead_insight.not_enrolled jsonb: the note on why the lead has not enrolled, from the
--       newest read that produced one (as the lead story): {side (lead | advisor | both |
--       unclear), lead_reason (an objection code, 'none' or null), advisor_reason (an advisor
--       factor code, 'none' or null), reasoning, confidence (high | medium | low), as_of_call_id,
--       as_of_call_at, written_at, model, prompt_version, stale}. The worker grounds both reasons
--       in stored rows by code before writing, refuses a note whose named reason has no row
--       behind it (no reasoning without its evidence) and sets the side from the reasons. A
--       column of the lead's existing row rather than a table: one note per lead, rewritten with
--       the row every analysis already rewrites, and kept out of lead_insight.card so search_tsv
--       never indexes it and insight.card stays exactly as it was. worker.lead_insight (a select * view) is
--       recreated with the column at its end; its grants stay.
--
--   app.taxonomy_label.kind gains 'advisor_factor' (labels of the ADV codes, loaded by the
--       reference import from the taxonomy's advisor_factors dimension).
--
--   private.not_enrolled_note(p_lead_id text) returns jsonb: what api.open_lead shows, assembled
--       here so every reader gets the same answer. Null for an enrolled lead (nothing is shown
--       about why a buyer "has not enrolled"). Otherwise {state, assessment, advisor_factors}:
--         state           'lost' when the lead's bucket is Not interested (status_bucket ni),
--                         'open' otherwise
--         assessment      null until a read wrote a note; else {side, lead_reason, advisor_reason,
--                         reasoning, confidence, stale, call_id, call_no, call_started_at,
--                         written_at, model, evidence}. A reason is {code, label} or null; code
--                         'none' (a reason that fits no category) has label null. evidence =
--                         {lead, advisor}, assembled by code from stored rows, newest call first,
--                         at most 5 each: lead = the lead's stated objection items in the lead
--                         reason's category ('none': uncoded ones) {item_id, call_id, call_no,
--                         call_started_at, minute, speaker 'lead', what, quote, outcome (of the
--                         advisor's reply, when stored)}; advisor = the lead's advisor factors in
--                         the advisor reason's category {factor_id, call_id, call_no,
--                         call_started_at, minute, speaker (advisor | lead), what, quote}.
--         advisor_factors every advisor factor of the lead, newest call first, at most 60:
--                         {factor_id, call_id, call_no, call_started_at, minute, category, label,
--                         what, quote, quote_speaker, is_primary}
--       Not executable by public, anon, authenticated or service_role; only api.open_lead
--       (security definer as hub_api) calls it, so it shows exactly the leads the caller may open.
--
--   api.open_lead, version 4: as in 20261206001200, plus `not_enrolled` = private.not_enrolled_note.
--
-- Size (production database limit 500 MB): an advisor_factor row is about 330 bytes of heap
-- (tuple header, ids, a 200-character label, a quote of up to 600 characters, usually under 200)
-- plus about 90 bytes in its two indexes; a note is about 700 bytes inline in the lead's row
-- (reasoning at most 500 characters). With at most 3 factors a call, mostly none, see the build
-- report for the per-lead estimate.

set role hub_api;

-- ---------------------------------------------------------------------------
-- Advisor factors
-- ---------------------------------------------------------------------------
create table private.advisor_factor (
  factor_id       text primary key check (factor_id ~ '^[A-Za-z0-9_.:-]{1,120}$'),
  lead_id         text not null references private.lead (lead_id) on delete cascade,
  call_id         text not null check (call_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  call_started_at timestamptz not null,
  -- an ADV code of the taxonomy's advisor_factors dimension; null when the read could not code it
  category        text check (category ~ '^ADV_[A-Z0-9_]{1,27}$'),
  -- one line on what the advisor said or did not do (masked, from the read)
  what            text not null check (length(what) between 1 and 1000),
  -- the verbatim masked quote; whose line it is: quote_speaker
  quote           text not null check (length(quote) between 1 and 4000),
  quote_speaker   text not null check (quote_speaker in ('advisor', 'lead')),
  minute          numeric(6, 1) check (minute >= 0),
  is_primary      boolean not null default false
);
create index advisor_factor_lead_id_idx on private.advisor_factor (lead_id);
alter table private.advisor_factor enable row level security;
revoke all on private.advisor_factor from public, anon, authenticated, service_role;

comment on table private.advisor_factor is
  'What the advisor said or failed to do on a call that made enrolling less likely (prompt v6.2). '
  'Never a lead item: nothing that counts what the lead said reads this table.';

create view worker.advisor_factor as select * from private.advisor_factor;
revoke all on worker.advisor_factor from public, anon, authenticated, service_role;
grant select, insert, update, delete on worker.advisor_factor to hub_worker;

-- ---------------------------------------------------------------------------
-- The note on the lead's row
-- ---------------------------------------------------------------------------
alter table private.lead_insight add column not_enrolled jsonb
  constraint lead_insight_not_enrolled_shape check (
    not_enrolled is null or (
      jsonb_typeof(not_enrolled) = 'object'
      and (not_enrolled ->> 'side') in ('lead', 'advisor', 'both', 'unclear')
      and coalesce(not_enrolled ->> 'lead_reason', 'none') ~ '^([A-Z][A-Z0-9_]{1,31}|none)$'
      and coalesce(not_enrolled ->> 'advisor_reason', 'none') ~ '^(ADV_[A-Z0-9_]{1,27}|none)$'
      and octet_length(not_enrolled::text) <= 4000));

comment on column private.lead_insight.not_enrolled is
  'Why the lead has not enrolled, from the newest read that produced a note (prompt v6.2): side, '
  'grounded reason codes, reasoning, confidence, the call and time it was written, stale. Not part '
  'of the card, so never searched.';

-- select * view: recreated so the new column is at its end; create or replace keeps the grants
create or replace view worker.lead_insight as select * from private.lead_insight;

-- ---------------------------------------------------------------------------
-- Labels of the advisor-factor codes
-- ---------------------------------------------------------------------------
alter table app.taxonomy_label drop constraint taxonomy_label_kind_check;
alter table app.taxonomy_label add constraint taxonomy_label_kind_check check (kind in
  ('pain', 'motivation', 'gap', 'outcome', 'objection', 'question', 'approach', 'other', 'advisor_factor'));

-- ---------------------------------------------------------------------------
-- private.not_enrolled_note: what the lead page shows (see the header)
-- ---------------------------------------------------------------------------
create function private.not_enrolled_note(p_lead_id text)
returns jsonb
language sql
stable
set search_path = ''
as $$
  select case
    when l.enrolled or l.stage = 'enrolled' then null
    else jsonb_build_object(
      'state', case when l.status_bucket = 'ni' then 'lost' else 'open' end,
      'assessment', (
        select jsonb_build_object(
                 'side', n.note ->> 'side',
                 'lead_reason', case when n.lead_reason is null then null else jsonb_build_object(
                   'code', n.lead_reason,
                   'label', (select t.label from app.taxonomy_label t where t.code = n.lead_reason)) end,
                 'advisor_reason', case when n.advisor_reason is null then null else jsonb_build_object(
                   'code', n.advisor_reason,
                   'label', (select t.label from app.taxonomy_label t where t.code = n.advisor_reason)) end,
                 'reasoning', n.note ->> 'reasoning',
                 'confidence', n.note ->> 'confidence',
                 'stale', coalesce(n.note -> 'stale' = 'true'::jsonb, false),
                 'call_id', n.note ->> 'as_of_call_id',
                 'call_no', (select c.call_no from private.call c where c.call_id = n.note ->> 'as_of_call_id'),
                 'call_started_at', n.note -> 'as_of_call_at',
                 'written_at', n.note -> 'written_at',
                 'model', n.note -> 'model',
                 'evidence', jsonb_build_object(
                   'lead', coalesce((
                     select jsonb_agg(e.j order by e.at desc nulls last, e.minute nulls last, e.id)
                       from (
                         select i.call_started_at as at, i.minute, i.item_id as id,
                                jsonb_build_object(
                                  'item_id', i.item_id,
                                  'call_id', i.call_id,
                                  'call_no', c.call_no,
                                  'call_started_at', i.call_started_at,
                                  'minute', i.minute,
                                  'speaker', 'lead',
                                  'what', i.what,
                                  'quote', i.quote,
                                  'outcome', coalesce(i.detail ->> 'outcome', x.outcome)) as j
                           from private.lead_item i
                           left join private.call c on c.call_id = i.call_id
                           left join private.objection_exchange x on x.exchange_id = i.item_id
                          where i.lead_id = l.lead_id and i.kind = 'objection' and i.source = 'stated'
                            and n.lead_reason is not null
                            and i.category is not distinct from nullif(n.lead_reason, 'none')
                          order by i.call_started_at desc nulls last, i.minute nulls last, i.item_id
                          limit 5) as e), '[]'::jsonb),
                   'advisor', coalesce((
                     select jsonb_agg(e.j order by e.at desc, e.minute nulls last, e.id)
                       from (
                         select f.call_started_at as at, f.minute, f.factor_id as id,
                                jsonb_build_object(
                                  'factor_id', f.factor_id,
                                  'call_id', f.call_id,
                                  'call_no', c.call_no,
                                  'call_started_at', f.call_started_at,
                                  'minute', f.minute,
                                  'speaker', f.quote_speaker,
                                  'what', f.what,
                                  'quote', f.quote) as j
                           from private.advisor_factor f
                           left join private.call c on c.call_id = f.call_id
                          where f.lead_id = l.lead_id
                            and n.advisor_reason is not null
                            and f.category is not distinct from nullif(n.advisor_reason, 'none')
                          order by f.call_started_at desc, f.minute nulls last, f.factor_id
                          limit 5) as e), '[]'::jsonb)))
          from (
            select li.not_enrolled as note,
                   li.not_enrolled ->> 'lead_reason' as lead_reason,
                   li.not_enrolled ->> 'advisor_reason' as advisor_reason
              from private.lead_insight li
             where li.lead_id = l.lead_id and li.not_enrolled is not null
          ) as n),
      'advisor_factors', coalesce((
        select jsonb_agg(z.j order by z.at desc, z.minute nulls last, z.id)
          from (
            select f.call_started_at as at, f.minute, f.factor_id as id,
                   jsonb_build_object(
                     'factor_id', f.factor_id,
                     'call_id', f.call_id,
                     'call_no', c.call_no,
                     'call_started_at', f.call_started_at,
                     'minute', f.minute,
                     'category', f.category,
                     'label', t.label,
                     'what', f.what,
                     'quote', f.quote,
                     'quote_speaker', f.quote_speaker,
                     'is_primary', f.is_primary) as j
              from private.advisor_factor f
              left join private.call c on c.call_id = f.call_id
              left join app.taxonomy_label t on t.code = f.category
             where f.lead_id = l.lead_id
             order by f.call_started_at desc, f.minute nulls last, f.factor_id
             limit 60) as z), '[]'::jsonb))
  end
  from private.lead l
  where l.lead_id = p_lead_id
$$;

comment on function private.not_enrolled_note(text) is
  'Why the lead has not enrolled, as api.open_lead shows it: null for an enrolled lead, else '
  '{state, assessment, advisor_factors} with evidence assembled from stored rows. Called by '
  'api.open_lead only.';

revoke all on function private.not_enrolled_note(text) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- api.open_lead, version 4: as in 20261206001200, plus `not_enrolled`.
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
    'not_enrolled', private.not_enrolled_note(v_lead.lead_id))
  into v_out;

  perform private.log_access(v, 'open_lead', v_lead.lead_id, null, 1);

  return v_out;
end
$$;

reset role;
